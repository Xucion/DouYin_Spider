"""按私信视频的播放资料下载原视频文件。"""

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from builder.header import HeaderBuilder, HeaderType
from builder.params import Params
from utils import http_client as requests
from utils.dy_util import generate_a_bogus


VIDEO_MESSAGE_TYPE = 30
_VIDEO_LIMIT = 1024 * 1024 * 1024
_VIDEO_CDN = re.compile(r"[a-z0-9-]+\.douyinvod\.com\Z")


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
    params = Params()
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
    # original_encrypted_url 的签名地址下载后就是可播放 MP4，不再使用封面或预览地址。
    candidates = []
    resource = info.get("original_encrypted_url")
    if isinstance(resource, dict):
        candidates.extend((resource.get("main_url"), resource.get("backup_url")))
    return [url for url in candidates if isinstance(url, str) and url]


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
        return bytes(data)
    finally:
        response.close()


def _save(path, data):
    with NamedTemporaryFile(dir=path.parent) as temporary:
        temporary.write(data)
        temporary.flush()
        os.link(temporary.name, path)


def _export_video(message, auth, directory, stem):
    existing = directory / f"{stem}_original.mp4"
    if existing.is_file():
        return "existing"
    video = _video_content(message)
    last_error = None
    for url in _resolve_video_urls(auth, video):
        try:
            data = _download(url)
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                _save(existing, data)
            except FileExistsError:
                if not existing.is_file():
                    raise
                return "existing"
            message["local_video_url"] = existing.as_uri()
            return "saved"
        except (OSError, ValueError) as exc:
            last_error = exc
    raise ValueError(str(last_error or "视频下载失败"))


def export_private_videos(messages, auth, directory, *, counts=None):
    """通过 tkey 获取播放地址并保存私信原视频。"""
    directory = Path(directory).absolute()
    if counts is None:
        counts = {}
    for message in messages:
        if not isinstance(message, dict) or message.get("message_type") != VIDEO_MESSAGE_TYPE:
            continue
        stem = _video_id(message)
        try:
            status = _export_video(message, auth, directory, stem)
        except (ValueError, OSError) as exc:
            message["local_video_url"] = None
            reason = str(exc) if type(exc) is ValueError else type(exc).__name__
            print(f"视频 {stem}_original 未保存（{reason}）", file=sys.stderr)
            status = "failed"
        counts[status] = counts.get(status, 0) + 1
    return counts
