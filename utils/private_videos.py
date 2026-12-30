"""按私信视频的播放资料下载原视频文件。"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp
from urllib.parse import urlsplit

import websocket

from builder.header import HeaderBuilder, HeaderType
from builder.params import Params
from utils import http_client as requests
from utils.dy_util import generate_a_bogus
from utils.private_video_decrypt import decrypt_video


VIDEO_MESSAGE_TYPE = 30
_VIDEO_LIMIT = 1024 * 1024 * 1024
# CDP 会同时保留 Base64、JSON 和浏览器内的多份副本。
_WORKER_LIMIT = 64 * 1024 * 1024
_VIDEO_CDN = re.compile(r"[a-z0-9-]+\.douyinvod\.com\Z")
_KNOWN_VIDEO_WORKER_URLS = (
    # 当前网页端的入口。动态查找优先，入口变更后仍可从页面运行时获取新地址。
    "https://lf3-social.iesdouyin.com/obj/douyin-social-cdn/pcim/"
    "static/js/async/1188.a0ba276e.js",
)


def _validated_video(data):
    """文件头也可能来自密文，至少要能解出视频和可选音轨的首帧。"""
    import av

    if len(data) < 12 or data[4:8] != b"ftyp":
        raise ValueError("视频解密结果无法识别")
    with av.open(BytesIO(data), format="mp4", options={"err_detect": "explode"}) as container:
        if not container.streams.video:
            raise ValueError("MP4 缺少视频轨道")
        tracks = container.streams.video[:1] + container.streams.audio[:1]
        pending = {track.index for track in tracks}
        for packet in container.demux(*tracks):
            if packet.stream.index not in pending:
                continue
            for frame in packet.decode():
                if frame.is_corrupt:
                    raise ValueError("视频或音频首帧损坏")
                pending.remove(packet.stream.index)
                if not pending:
                    return data
                break
    raise ValueError("视频或音频首帧无法解码")


class _CDPConnection:
    """极小的 Chrome DevTools Protocol 客户端，只处理请求响应。"""

    def __init__(self, url):
        self._socket = websocket.create_connection(url, timeout=120)
        self._next_id = 0

    def call(self, method, params=None):
        self._next_id += 1
        request_id = self._next_id
        self._socket.send(json.dumps({
            "id": request_id,
            "method": method,
            "params": params or {},
        }))
        while True:
            result = json.loads(self._socket.recv())
            if result.get("id") == request_id:
                if "error" in result:
                    raise RuntimeError("Chrome DevTools 请求失败")
                return result.get("result") or {}

    def close(self):
        self._socket.close()


def _chrome_executable():
    candidates = (
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    )
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError("视频兜底解密需要已安装 Google Chrome 或 Chromium")


class _ChromeVideoDecryptor:
    """调用抖音网页端 decryptVideo Worker 作为解密兜底。"""

    _TIMEOUT = 45

    def __init__(self, auth):
        self._profile = Path(mkdtemp(prefix="douyin-video-"))
        self._process = None
        self._cdp = None
        self._worker_urls = []
        try:
            self._start(auth)
        except Exception:
            self.close()
            raise

    def _start(self, auth):
        self._process = subprocess.Popen(
            [
                _chrome_executable(),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--remote-debugging-port=0",
                f"--user-data-dir={self._profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        port_file = self._profile / "DevToolsActivePort"
        deadline = time.monotonic() + self._TIMEOUT
        while time.monotonic() < deadline:
            try:
                lines = port_file.read_text(encoding="utf-8").splitlines()
                port = int(lines[0])
                break
            except (FileNotFoundError, IndexError, ValueError):
                time.sleep(0.1)
        else:
            raise RuntimeError("Chrome 未启动 DevTools 调试端口")

        pages_url = f"http://127.0.0.1:{port}/json/list"
        while time.monotonic() < deadline:
            try:
                pages = json.load(urllib.request.urlopen(pages_url, timeout=2))
                page = next(item for item in pages if item.get("type") == "page")
                break
            except (OSError, StopIteration, ValueError):
                time.sleep(0.1)
        else:
            raise RuntimeError("Chrome 页面未就绪")

        self._cdp = _CDPConnection(page["webSocketDebuggerUrl"])
        self._cdp.call("Network.enable")
        for name, value in (auth.cookie or {}).items():
            try:
                self._cdp.call("Network.setCookie", {
                    "name": str(name),
                    "value": str(value),
                    "url": "https://www.douyin.com/",
                })
            except RuntimeError:
                continue
        self._cdp.call("Page.navigate", {"url": "https://www.douyin.com/chat?isPopup=1"})
        lookup_started = time.monotonic()
        while time.monotonic() < deadline:
            self._worker_urls = self._find_worker_urls()
            if self._worker_urls or time.monotonic() - lookup_started >= 5:
                break
            time.sleep(0.25)
        self._worker_urls = list(dict.fromkeys([*self._worker_urls, *_KNOWN_VIDEO_WORKER_URLS]))

    def _evaluate(self, expression):
        result = self._cdp.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        })
        if result.get("exceptionDetails"):
            raise RuntimeError("Chrome 网页脚本执行失败")
        return (result.get("result") or {}).get("value")

    def _find_worker_urls(self):
        expression = r"""(async () => {
  const urls = new Set(performance.getEntriesByType('resource')
    .map(entry => entry.name)
    .filter(url => url.includes('/pcim/') && /\.js(?:\?|$)/.test(url)));
  for (const runtimeKey of Object.keys(window).filter(k => k.startsWith('@pc-im/im:'))) {
    try {
      let load;
      window[runtimeKey].push([[], {}, value => { load = value; }]);
      if (load?.p && load?.u) {
        for (const id of ['1188']) {
          try { urls.add(new URL(load.p + load.u(id), load.b || location.href).href); } catch (_) {}
        }
      }
    } catch (_) {}
  }
  const sources = await Promise.all([...urls].map(async url => {
    try { return [url, await (await fetch(url, {signal: AbortSignal.timeout(3000)})).text()]; }
    catch (_) { return [url, '']; }
  }));
  const result = [];
  for (const [url, source] of sources) {
    if (source.includes('decryptVideo') && source.includes('importScripts')) result.push(url);
    let position = 0;
    while ((position = source.indexOf('decryptVideo', position)) >= 0) {
      const context = source.slice(Math.max(0, position - 1200), position + 300);
      for (const match of context.matchAll(/u\(["'](\d+)["']\)/g)) {
        for (const runtimeKey of Object.keys(window).filter(k => k.startsWith('@pc-im/im:'))) {
          try {
            let load;
            window[runtimeKey].push([[], {}, value => { load = value; }]);
            if (load?.p && load?.u) result.push(new URL(load.p + load.u(match[1]), load.b || location.href).href);
          } catch (_) {}
        }
      }
      position += 12;
    }
  }
  return [...new Set(result)];
})()"""
        value = self._evaluate(expression)
        return [url for url in (value or []) if re.fullmatch(
            r"https://lf\d*-social\.iesdouyin\.com/obj/douyin-social-cdn/pcim/static/js/async/[\w.-]+\.js", url
        )]

    def decrypt(self, skey, encrypted):
        payload = {
            "skey": skey,
            "encrypted": base64.b64encode(encrypted).decode("ascii"),
            "worker_urls": self._worker_urls,
        }
        expression = r"""(async ({skey, encrypted, worker_urls}) => {
  const encoded = atob(encrypted);
  const bytes = new Uint8Array(encoded.length);
  for (let i = 0; i < bytes.length; i++) bytes[i] = encoded.charCodeAt(i);
  for (const workerSource of worker_urls) {
    const workerURL = URL.createObjectURL(new Blob([
      'importScripts(' + JSON.stringify(workerSource) + ');'
    ], {type: 'text/javascript'}));
    let worker;
    let sequence = 0;
    const call = payload => new Promise((resolve, reject) => {
      const id = 'private-video-' + (++sequence);
      const fail = () => {
        clearTimeout(timer);
        reject(new Error('worker_failed'));
      };
      const timer = setTimeout(fail, payload.type === 'context' ? 10000 : 30000);
      worker.onerror = worker.onmessageerror = fail;
      const listener = event => {
        const result = event.data;
        if (!result?.____CORS_WORKER____ || result.id !== id) return;
        worker.removeEventListener('message', listener);
        worker.onerror = worker.onmessageerror = null;
        clearTimeout(timer);
        if (result.status === 'success') resolve(result.body);
        else reject(new Error(result.error || 'decrypt_failed'));
      };
      worker.addEventListener('message', listener);
      worker.postMessage({...payload, id, ____CORS_WORKER____: true});
    });
    try {
      worker = new Worker(workerURL);
      await call({type: 'context'});
      const output = await call({
        type: 'request',
        handler: 'decryptVideo',
        arguments: [skey, bytes.buffer],
      });
      const blob = output instanceof Blob ? output : new Blob([output]);
      const decoded = new Uint8Array(await blob.arrayBuffer());
      if (decoded.length < 12 || decoded[4] !== 0x66 || decoded[5] !== 0x74 ||
          decoded[6] !== 0x79 || decoded[7] !== 0x70) {
        throw new Error('decrypt_invalid_output');
      }
      let binary = '';
      for (let i = 0; i < decoded.length; i += 32768) {
        binary += String.fromCharCode(...decoded.subarray(i, i + 32768));
      }
      return btoa(binary);
    } catch (error) {
      if (workerSource === worker_urls[worker_urls.length - 1]) throw error;
    } finally {
      worker?.terminate();
      URL.revokeObjectURL(workerURL);
    }
  }
  throw new Error('decrypt_failed');
})(PAYLOAD)""".replace("PAYLOAD", json.dumps(payload, separators=(",", ":")))
        value = self._evaluate(expression)
        if not isinstance(value, str):
            raise ValueError("网页视频解密结果无效")
        try:
            return base64.b64decode(value, validate=True)
        except (TypeError, ValueError) as exc:
            raise ValueError("网页视频解密结果无效") from exc

    def close(self):
        if self._cdp is not None:
            try:
                self._cdp.close()
            except Exception:
                pass
            self._cdp = None
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
            self._process = None
        shutil.rmtree(self._profile, ignore_errors=True)


class _FallbackVideoDecryptor:
    """优先使用 Python，失败后才启动网页端 Worker。"""

    def __init__(self, auth):
        self._auth = auth
        self._chrome = None

    def decrypt(self, skey, encrypted):
        try:
            return _validated_video(decrypt_video(encrypted, skey))
        except ImportError as exc:
            raise ValueError("视频校验需要安装 PyAV（av）") from exc
        except Exception:
            # 离开异常处理块，释放 Python 解密和校验时的临时数据。
            pass
        if len(encrypted) > _WORKER_LIMIT:
            raise ValueError("本地视频解密或校验失败，超过网页兜底的 64 MiB 限制")
        try:
            if self._chrome is None:
                self._chrome = _ChromeVideoDecryptor(self._auth)
            return _validated_video(self._chrome.decrypt(skey, encrypted))
        except Exception as exc:
            self.close()
            raise ValueError(f"视频解密或校验失败（网页兜底 {type(exc).__name__}）") from exc

    def close(self):
        if self._chrome is not None:
            self._chrome.close()
            self._chrome = None


def video_directory(history_path):
    path = Path(history_path)
    return path.with_name(f"{path.stem}__videos")


def _video_id(message):
    for key, prefix in (("server_message_id", ""), ("index_in_conversation", "index_")):
        value = str(message.get(key) or "")
        if re.fullmatch(r"[1-9][0-9]{0,24}", value):
            return prefix + value
    raw = json.dumps(message.get("content"), sort_keys=True, ensure_ascii=False, default=str)
    return "content_" + hashlib.sha256(raw.encode()).hexdigest()[:24]


def _video_content(message):
    content = message.get("content")
    video = content.get("video") if isinstance(content, dict) else None
    if not isinstance(video, dict) or not isinstance(video.get("tkey"), str) or not video["tkey"]:
        raise ValueError("缺少视频资源标识")
    return video


def _resolve_video_urls(auth, video):
    """用 tkey 换取抖音签名播放地址。返回主地址和备用地址。"""
    body = {
        "req_infos": [{"item_id": 0, "tos_key": video["tkey"], "type": 2}],
        "with_caption": True,
    }
    body_text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    referer = "https://www.douyin.com/chat?isPopup=1"
    # 每次请求使用独立参数，避免带入上一次的签名。
    params = Params({})
    params.with_platform(round_trip_time="0", auth=auth, url=referer)
    params.add_param("app_name", "douyin_web")
    params.add_param("msToken", getattr(auth, "msToken", ""))
    params.add_param("a_bogus", generate_a_bogus(params.toString(), body_text, host="www.douyin.com"))
    url = "https://www.douyin.com/aweme/v1/web/maya/story/batch_play_info/v1/?" + params.toString()
    headers = HeaderBuilder().build(HeaderType.POST)
    headers.set_referer(referer)
    response = None
    try:
        response = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data=body_text,
            timeout=30,
        )
        if response.status_code != 200:
            raise ValueError("视频播放资料请求失败")
        try:
            payload = response.json()
        except (TypeError, ValueError) as exc:
            raise ValueError("视频播放资料响应无效") from exc
    finally:
        if response is not None:
            response.close()
    if not isinstance(payload, dict):
        raise ValueError("视频播放资料响应无效")
    if payload.get("err_no") not in (None, 0):
        raise ValueError("视频播放资料不可用")
    play_infos = ((payload.get("data") or {}).get("play_infos") or [])
    info = play_infos[0] if play_infos and isinstance(play_infos[0], dict) else None
    if not info:
        raise ValueError("视频播放资料缺失")
    # 只处理加密原视频，不使用封面或预览地址。
    candidates = []
    resource = info.get("original_encrypted_url")
    if isinstance(resource, dict):
        resource_skey = resource.get("skey") or video.get("skey")
        candidates.extend(
            (url, resource_skey)
            for url in (resource.get("main_url"), resource.get("backup_url"))
            if isinstance(url, str) and url
        )
    return candidates


def _download(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not _VIDEO_CDN.fullmatch(parsed.netloc):
        raise ValueError("非视频 CDN 地址")
    response = requests.get(
        url,
        headers={"User-Agent": HeaderBuilder.ua, "Referer": "https://www.douyin.com/"},
        stream=True,
        allow_redirects=False,
        timeout=30,
    )
    try:
        if response.status_code != 200:
            raise ValueError("视频请求失败")
        length = response.headers.get("content-length")
        if length and int(length) > _VIDEO_LIMIT:
            raise ValueError("视频大小异常")
        data = bytearray()
        for chunk in response.iter_content(256 * 1024):
            if len(data) + len(chunk) > _VIDEO_LIMIT:
                raise ValueError("视频大小异常")
            data.extend(chunk)
        if len(data) < 12 or data[4:8] != b"ftyp":
            raise ValueError("视频格式无法识别")
        return data
    finally:
        response.close()


def _save(path, data):
    with NamedTemporaryFile(dir=path.parent) as temporary:
        temporary.write(data)
        temporary.flush()
        os.link(temporary.name, path)


def _export_video(message, auth, directory, stem, decryptor):
    existing = directory / f"{stem}_original.mp4"
    if existing.is_file():
        return "existing"
    video = _video_content(message)

    candidates = _resolve_video_urls(auth, video)
    for attempt, (url, resource_skey) in enumerate(candidates, start=1):
        try:
            encrypted = _download(url)
            if video.get("md5"):
                digest = hashlib.md5(encrypted, usedforsecurity=False).hexdigest()
                if digest.lower() != str(video["md5"]).lower():
                    raise ValueError("视频原始文件校验失败")
            decoded = decryptor.decrypt(resource_skey, encrypted)
            if len(decoded) < 12 or decoded[4:8] != b"ftyp":
                raise ValueError("视频解密结果无法识别")
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                _save(existing, decoded)
            except FileExistsError:
                if not existing.is_file():
                    raise
                return "existing"
            message["local_video_url"] = existing.relative_to(directory.parent).as_posix()
            return "saved"
        except (OSError, ValueError):
            if attempt == len(candidates):
                raise
            # 在尝试备用地址前释放上一次下载的缓冲区。
            encrypted = decoded = None
    raise ValueError("缺少原视频下载地址")


def export_private_videos(messages, auth, directory, *, counts=None, decryptor=None):
    """通过 tkey 获取播放地址并保存私信原视频。"""
    directory = Path(directory).absolute()
    if counts is None:
        counts = {}
    owns_decryptor = decryptor is None
    if owns_decryptor:
        decryptor = _FallbackVideoDecryptor(auth)
    try:
        for message in messages:
            if not isinstance(message, dict) or message.get("message_type") != VIDEO_MESSAGE_TYPE:
                continue
            stem = _video_id(message)
            try:
                status = _export_video(message, auth, directory, stem, decryptor)
            except (ValueError, OSError, RuntimeError) as exc:
                message["local_video_url"] = None
                # 异常正文可能包含签名下载地址。
                print(type(exc).__name__, file=sys.stderr)
                status = "failed"
            counts[status] = counts.get(status, 0) + 1
    finally:
        if owns_decryptor:
            decryptor.close()
    return counts
