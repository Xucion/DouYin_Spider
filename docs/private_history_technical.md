# 抖音私信历史与媒体导出技术文档

## 1. 文档目的

本文说明本项目如何从抖音网页端获取私信历史，如何抓取和解析网页请求与响应，如何沿着代码和网络调用链追踪功能实现，并解释图片与视频的下载、解密、格式校验和增量导出逻辑。

文档面向需要维护、调试或扩展该连接器的开发者。示例均使用脱敏后的地址、字段和参数。不要把 Cookie、签名参数、私信正文、媒体地址或密钥提交到代码仓库，也不要在日志中输出完整凭据。

## 2. 总体架构

```text
private_history.py
  ├─ 读取参数、登录态和会话选择
  └─ DouyinAPI.export_private_history()
       ├─ get_private_history()
       │    ├─ 构造 protobuf 请求体
       │    ├─ POST https://imapi.douyin.com/v1/message/get_by_conversation
       │    ├─ 解析 protobuf 响应包
       │    └─ parse_chat_message()
       ├─ 历史消息清理、补充类型名称和作品链接
       ├─ 消息去重、排序和 --days 筛选
       ├─ --images → export_private_images()
       │    ├─ 下载 douyinpic.com 原图密文
       │    ├─ AES-GCM 解密
       │    └─ 保存 __images/ 文件并写 local_image_url
       ├─ --videos → export_private_videos()
       │    ├─ tkey 换取播放资料
       │    ├─ 下载 douyinvod.com 原视频密文
       │    ├─ Python 解密并用 PyAV 校验首帧
       │    ├─ 失败且文件不超过 64 MiB 时调用网页 Worker 并再次校验
       │    └─ 保存 __videos/ 文件并写 local_video_url
       └─ 原子写入累计 JSON 和最近 N 天 JSON
```

当前媒体下载只处理直接发送的图片消息类型 27 和视频消息类型 30。分享卡片中的封面、预览图和 `poster` 不作为原始媒体下载。

## 3. 如何抓取网页请求包

### 3.1 使用 Chrome DevTools

最适合分析网页端请求的是浏览器开发者工具，因为 HTTPS 已经在浏览器内完成解密，不需要对网络做被动解密。

1. 打开抖音网页并完成登录。
2. 打开开发者工具的 Network 面板。
3. 勾选 Preserve log，必要时勾选 Disable cache。
4. 分别使用 Fetch/XHR、WS、Other 过滤器。
5. 打开私信页面，进入目标会话，滚动加载历史，发送或接收一条测试消息，点击图片或视频。
6. 重点记录以下内容。
   - 请求 URL、方法、状态码和 Initiator。
   - Request Headers 和 Response Headers。
   - Query String Parameters、Request Payload、Response 内容。
   - 请求发生前后触发的脚本和异步 chunk。
   - WebSocket 的连接地址、帧方向和帧内容。
7. 右键请求选择 Copy as cURL，或导出 HAR 文件。

对 protobuf 请求，Preview 面板通常无法直接显示结构。应使用 Save all as HAR、Copy response，或在 CDP 中调用 `Network.getResponseBody` 保存原始字节。不要用文本编辑器改写二进制响应后再解析，因为这会破坏长度和 varint 边界。

### 3.2 使用 Chrome DevTools Protocol

可以通过 CDP 监听 Network 事件。下例只记录 URL 的路径部分，省略查询参数和片段，也不输出请求头或正文。

```python
import json
import urllib.request
from urllib.parse import urlsplit

import websocket

pages = json.load(urllib.request.urlopen("http://127.0.0.1:9222/json/list"))
page = next(item for item in pages if item.get("type") == "page")
ws = websocket.create_connection(page["webSocketDebuggerUrl"])
next_id = 0


def call(method, params=None):
    global next_id
    next_id += 1
    ws.send(json.dumps({"id": next_id, "method": method, "params": params or {}}))
    while True:
        event = json.loads(ws.recv())
        if event.get("id") == next_id:
            return event

call("Network.enable", {"maxTotalBufferSize": 100 * 1024 * 1024})
call("Page.enable")
call("Page.navigate", {"url": "https://www.douyin.com/chat?isPopup=1"})

while True:
    event = json.loads(ws.recv())
    method = event.get("method")
    params = event.get("params", {})
    if method == "Network.requestWillBeSent":
        request = params.get("request", {})
        url = request.get("url", "")
        if "imapi.douyin.com" in url or "batch_play_info" in url:
            print({
                "request_id": params.get("requestId"),
                "method": request.get("method"),
                "path": urlsplit(url).path,
                "post_data_length": len(request.get("postData", "")),
                "initiator": params.get("initiator", {}).get("type"),
            })
    elif method == "Network.responseReceived":
        response = params.get("response", {})
        url = response.get("url", "")
        if "imapi.douyin.com" in url or "batch_play_info" in url:
            print({
                "request_id": params.get("requestId"),
                "status": response.get("status"),
                "mime_type": response.get("mimeType"),
                "path": urlsplit(url).path,
            })
    elif method == "Network.loadingFinished":
        # 只有确认是目标 requestId 后才调用 getResponseBody。
        pass
```

实际抓包时应同时监听 `Network.requestWillBeSentExtraInfo` 和 `Network.responseReceivedExtraInfo`。部分浏览器自动补上的 Cookie、Client Hints、HTTP/2 相关信息不会完整出现在普通 `requestWillBeSent` 中。项目中的 `HeaderBuilder` 和 `http_client` 正是根据这些额外信息对齐请求头和传输指纹的。

### 3.3 抓取 Worker 和异步脚本

网页视频解密不一定以普通 Fetch/XHR 的形式出现，可能由异步 JavaScript chunk 和 Web Worker 完成。排查步骤如下。

1. 在 Network 中过滤 `JS`，保存私信页面加载的异步 chunk。
2. 对保存的脚本搜索 `decryptVideo`、`____CORS_WORKER____`、`new Worker`、`importScripts` 和 `skey`。
3. 查看脚本末尾的 webpack runtime，确认公共路径、chunk 编号和文件名映射。
4. 观察 Worker 消息协议。当前入口接受 `context` 和 `request` 两种消息，`request.handler` 为 `decryptVideo`。
5. 使用最小输入调用 Worker，只验证上下文初始化和错误类型，不要把真实私信媒体上传到第三方调试服务。

网页脚本会更新，Worker URL、chunk 哈希和 webpack runtime 可能变化。因此代码中同时保留动态查找和当前入口候选，动态入口优先用于适配网页更新。

## 4. 如何解析请求和响应

### 4.1 私信历史请求

历史消息使用 protobuf，而不是 JSON REST。入口位于 `DouyinAPI.get_private_history()`。

请求地址为：

```text
POST https://imapi.douyin.com/v1/message/get_by_conversation
Content-Type: application/x-protobuf
Accept: application/x-protobuf
```

请求体由两层组成。

1. 会话查询体。
   - 字段 1，`conversation_id`，字符串。
   - 字段 2，`conversation_type`，整数。
   - 字段 3，`conversation_short_id`，整数。
   - 字段 4，固定查询标志 1。
   - 字段 5，游标 `cursor`。
   - 字段 6，每页数量 `count`。
2. 通用 IM envelope。
   - 字段 1，命令号 301。
   - 字段 2，请求序号。
   - 字段 3，协议版本。
   - 字段 5，入口类型。
   - 字段 6，inbox 类型。
   - 字段 8，嵌套的命令和查询体。
   - 字段 15，多组键值形式的客户端环境信息。
   - 字段 21 和 22，客户端和 SDK 标识。

`utils/im_wire.py` 实现了最小 protobuf 编解码器。它只处理当前接口需要的 wire type。

- wire type 0，varint，常用于整数。
- wire type 1，固定 64 位。
- wire type 2，长度限定字节串，常用于字符串、嵌套消息和二进制数据。
- wire type 5，固定 32 位。

解析器返回 `字段号 -> 值` 的字典。重复字段会保留为列表，嵌套消息通过 `nested()` 再次调用 `parse_proto()`。

### 4.2 私信历史响应

`parse_im_response()` 先解析外层 envelope。

1. 字段 3 是接口错误码。
2. 字段 4 是接口错误信息。
3. 字段 6 是响应 body。
4. body 内的字段 301 是本次命令的响应体。
5. 响应体字段 1 是消息列表。
6. 响应体字段 2 是下一页游标。

每个原始消息交给 `parse_chat_message()`，字段映射如下。

| protobuf 字段 | JSON 字段 | 说明 |
| --- | --- | --- |
| 1 | `conversation_id` | 会话 ID |
| 2 | `conversation_type` | 会话类型 |
| 3 | `server_message_id` | 服务端消息 ID |
| 4 | `index_in_conversation` | 会话内序号 |
| 5 | `conversation_short_id` | 会话短 ID |
| 6 | `message_type` | 消息类型整数 |
| 7 | `sender_uid` | 发送者 UID |
| 8 | `content_raw` / `content` | JSON 字符串及其解析结果 |
| 10 | `timestamp_ms` | 毫秒时间戳 |
| 14 | `sender_sec_uid` | 发送者 SEC UID |

`content` 是字段 8 的 JSON 解析结果。解析失败时保留原始字符串，避免因为单条未知消息导致整页丢失。历史导出阶段在已有 `content` 时移除 `content_raw`，实时消息和单页查询仍保留原始字段。

### 4.3 消息类型名称

`message_type_name` 不是从消息正文猜测出来的，而是把 protobuf 字段 6 解析出的整数交给 `DouyinAPI._HISTORY_TYPE_NAMES` 查表得到。当前映射如下。

| `message_type` | `message_type_name` |
| ---: | --- |
| 5 | 大表情 |
| 6 | 文件 |
| 7 | 文本 |
| 8 | 视频分享 |
| 17 | 语音 |
| 21 | 直播间分享 |
| 25 | 用户主页分享 |
| 26 | 网页分享 |
| 27 | 图片 |
| 30 | 视频 |
| 77 | 图文分享 |
| 105 | 评论分享 |
| 109 | 加密语音 |
| 110 | 动态卡片 |
| 168 | 文章分享 |
| 50001 | 已读通知 |

遇到尚未登记的整数时，导出仍保留原始 `message_type`，`message_type_name` 写为 `null`，不会因为未知类型丢弃消息。

### 4.4 视频播放资料请求

视频消息的 `content.video.tkey` 不能直接作为下载地址。`_resolve_video_urls()` 使用它调用播放资料接口。

```text
POST https://www.douyin.com/aweme/v1/web/maya/story/batch_play_info/v1/
Content-Type: application/json; charset=UTF-8
```

请求 JSON 的核心结构如下。

```json
{
  "req_infos": [
    {"item_id": 0, "tos_key": "<tkey>", "type": 2}
  ],
  "with_caption": true
}
```

查询参数使用项目的 `Params` 构造。常见参数包括 `app_name`、`msToken`、网页平台参数、`webid`、`uifid`、`verifyFp`、`fp` 和 `a_bogus`。`a_bogus` 必须针对最终 query 和请求 body 计算，不能先签名后重新编码 query。

响应中的 `data.play_infos[0].original_encrypted_url` 是目标资源。代码只接受其中的 `main_url` 和 `backup_url`，并优先使用资源对象附带的 `skey`，没有时回退到消息中的 `content.video.skey`。

## 5. 如何沿着代码与网络调用链追踪

### 5.1 从命令行入口开始

```text
private_history.py:main
  -> build_parser / load_env
  -> DouyinAPI.export_private_history
  -> DouyinAPI.get_private_history
  -> utils.im_wire.parse_im_response
  -> utils.im_wire.parse_chat_message
  -> _history_message
  -> _private_message_key
  -> _format_history_message
  -> export_private_images / export_private_videos
  -> _write_private_history
```

推荐的代码追踪方法如下。

1. 从用户可执行命令开始搜索。
   ```bash
   rg -n "export_private_history|download_images|download_videos|message_type" .
   ```
2. 找到网络出口。
   ```bash
   rg -n "requests\.(get|post)|websocket|Network\." dy_apis utils
   ```
3. 对每个请求记录四元组。
   - 调用函数。
   - 请求 URL 和 HTTP 方法。
   - 输入参数或 protobuf 字段。
   - 响应进入哪个解析函数。
4. 用日志或断点验证真实运行顺序。日志中只记录 URL 路径、状态码、长度、哈希和字段名，不记录完整 Cookie 和正文。
5. 将浏览器 Network 的 Initiator 与 Python 调用点对照。网页脚本的 Initiator 可以告诉你哪个 chunk 触发了接口或 Worker。
6. 为每一个推导出的规则增加一个最小单元测试。测试应使用脱敏的固定字节和模拟响应。

### 5.2 网络调用链表

| 阶段 | 浏览器或 Python 行为 | 主要输入 | 主要输出 |
| --- | --- | --- | --- |
| 会话列表 | 获取会话列表并选择目标会话 | 登录态 | `conversation_id`、短 ID、类型 |
| 历史查询 | protobuf POST | 会话 ID、游标、数量 | protobuf 响应 |
| 消息解析 | 解析 envelope 和消息字段 | 二进制响应 | 统一消息字典 |
| 历史清理 | 移除预览字段和旧正文副本 | `content`、消息类型 | 可长期保存的消息 |
| 播放资料 | JSON POST | `tkey`、签名参数 | `original_encrypted_url`、`skey` |
| 媒体下载 | HTTPS GET | 签名 CDN 地址 | 加密原文件字节 |
| 媒体解密 | Python 或网页 Worker | 密钥、加密文件 | 普通图片或 MP4 |
| 文件落盘 | 临时文件后发布 | 解密字节 | 本地文件和 `file://` URL |

## 6. 如何从抓包推导算法

算法推导不能只凭一个请求或一段压缩代码。应采用输入、输出和中间状态三方对照的方法。

### 6.1 识别不变量

先记录多次请求中始终不变的字段，例如命令号、消息类型、MP4 box 类型、AES-GCM nonce 长度。再记录随输入变化的字段，例如 `conversation_id`、`tkey`、`skey`、请求游标和样本 IV。

### 6.2 做控制变量实验

每次只改变一个因素。

- 同一条消息改变 `count`，确认分页字段。
- 同一张图片换备用原图 URL，确认两者指向相同密文。
- 同一视频比较 `main_url` 和 `backup_url`，确认密文摘要一致。
- 修改视频密钥、IV 或一个样本字节，确认解密结果是否失败。
- 对 MP4 只重写 `stsd`，再逐步加入 `senc` 和样本解密，定位可播放所需的最小改动。

### 6.3 对照浏览器和本地实现

对每一项规则保存以下证据。

1. 浏览器请求或 Worker 的输入结构。
2. 浏览器输出的文件头、长度和摘要。
3. Python 实现的输出文件头、长度和摘要。
4. `ffprobe` 或媒体解析器对容器、视频编码和音频编码的识别结果。

只有输出字节、容器结构和播放器识别都一致时，才把推导结果视为可用算法。

## 7. 图片下载、解密和格式处理

### 7.1 输入数据

图片消息类型是 27，原图通常位于：

```text
message.content.resource_url
```

关键字段如下。

- `origin_url_list`，原图密文地址列表。
- `skey`，64 个十六进制字符，对应 32 字节 AES 密钥。
- `md5`，下载密文的 MD5。
- `data_size`，解密后原文件大小。
- `inline_pic`，内嵌预览内容，当前不作为原图下载来源。
- `large_url_list`、`medium_url_list`、`thumb_url_list`，当前历史 JSON 清理时删除，不参与原图下载。

### 7.2 下载校验

`private_images._download()` 只接受 HTTPS 且主机名匹配 `*.douyinpic.com` 的地址。

- 不跟随重定向。
- 单文件上限 64 MiB。
- 以流方式读取并限制累计长度。
- HTTP 状态码必须是 200。

下载后先用 `resource_url.md5` 校验密文。校验失败会尝试 `origin_url_list` 中的下一个地址。

### 7.3 AES-GCM 解密

当前图片密文格式可表示为：

```text
12 字节 nonce | AES-GCM ciphertext | 16 字节 authentication tag
```

解密步骤如下。

1. 将 64 位十六进制 `skey` 转成 32 字节密钥。
2. 取 `data[:12]` 作为 GCM nonce。
3. 取 `data[12:]` 作为密文和认证标签。
4. 调用 AES-GCM 解密并验证认证标签。
5. 用 `data_size` 校验明文长度。
6. 根据文件头识别扩展名。

支持的文件头包括 JPEG、PNG、GIF、WebP、HEIC 和 AVIF。代码只改扩展名，不重编码图片，因此原始图像质量和元数据保持不变。

### 7.4 保存和增量规则

文件名由消息 ID 派生，例如 `<server_message_id>_original.jpg`。缺少服务端 ID 时使用会话内序号或内容哈希。

保存使用临时文件和硬链接发布，避免进程中断留下看似完整的半文件。目标目录为历史 JSON 旁的 `__images/`，目录权限为 0700。

- 已存在同 ID 的任意受支持扩展名时跳过下载。
- 只有下载、认证、格式检查和写入全部成功后才写入 `local_image_url`。
- 失败时写入 `local_image_url: null`，并继续处理其他消息。

## 8. 视频下载、解密和格式处理

### 8.1 输入数据和播放资料

类型 30 的视频消息在历史导出去重前统一清理。程序仅移除新旧消息中 `content` 直属的 `inline_sign` 和整个 `poster` 对象，保留 `inline_pic` 和完整的 `video` 对象。单页查询和实时事件保留原始内容。

原视频资源位于 `message.content.video`，常用字段如下。

- `tkey`，换取播放资料的资源标识。
- `skey`，视频解密密钥。
- `md5`，原始加密 MP4 的 MD5。
- `vid`，视频资源标识。
- `is_new_encrypt`，服务端加密标志。

程序先用 `tkey` 调用 `batch_play_info`，不直接猜测 CDN 地址。只使用 `original_encrypted_url`，不使用预览、封面或低清地址。

### 8.2 视频下载校验

`private_videos._download()` 只接受 HTTPS 且主机名匹配 `*.douyinvod.com` 的地址。

- 不跟随重定向。
- 单文件上限 1 GiB。
- 使用流式读取并限制累计长度。
- 文件至少包含 12 字节，并且第 5 至第 8 字节必须是 `ftyp`。
- 消息提供 MD5 时，用它校验下载的加密原文件。

这里的 `ftyp` 只表示 MP4 容器存在，不表示内容已经解密。真正的明文校验在解密后再次进行。

### 8.3 Python CENC/AES-CTR 解密

实现位于 `utils/private_video_decrypt.py`。抖音视频使用 MP4 CENC 结构保存加密样本，解密不是简单地对整个文件做一次 AES。

#### 8.3.1 解析 MP4 box

程序从顶层 box 找到 `moov`，再沿以下层级定位轨道信息：

```text
moov
  └─ trak
      └─ mdia
          └─ minf
              └─ stbl
                  ├─ stsd
                  ├─ stsz
                  ├─ stsc
                  ├─ stco 或 co64
                  └─ senc
```

- `stsd` 判断 sample entry 是 `encv` 还是 `enca`。
- `sinf/frma` 保存原始编码类型，例如 `hvc1`、`avc1` 或 `mp4a`。
- `sinf/schi/tenc` 提供默认 IV 长度。
- `stsz` 提供每个样本的大小。
- `stsc` 和 `stco/co64` 将 chunk 偏移展开为样本偏移。
- `senc` 为每个样本提供 IV，必要时还提供 clear/protected 子样本范围。

解析器会核对样本数量和偏移。遇到解析错误时，按第 8.4 节的条件决定是否尝试网页 Worker。

#### 8.3.2 样本解密

每个样本的解密流程如下。

1. 读取 `senc` 中的 IV。
2. 如果存在子样本信息，只提取 protected 区域，clear 区域保持原样。
3. 将 IV 右侧补零到 16 字节作为 AES-CTR 初始计数器。
4. 使用消息或播放资料中的 `skey` 创建 AES 解密器。
5. 仅对 protected 字节执行 AES-CTR 解密。
6. 将解密结果写回样本原位置。

视频轨道可能使用子样本加密，因此不能把整段 MP4 或整个样本直接解密。音频轨道通常没有子样本列表，代码会对整个样本执行解密。

#### 8.3.3 重建 moov

样本字节解密后，还需要把容器声明从加密编码改回原编码。

- `encv` 或 `enca` 改为 `sinf/frma` 指定的原始类型。
- 移除 `senc`、`saiz`、`saio`、`sgpd` 和 `sbgp` 等加密描述 box。
- 保留其他时间、索引、编解码器配置和轨道信息。
- 重新计算受影响容器 box 的长度。
- 如果重建后的 `moov` 变短，在其后用 `free` box 补齐差额。这样即使 `moov` 位于 `mdat` 之前，媒体数据的起始位置也保持不变，`stco` 和 `co64` 中的偏移仍然有效。

结果仍是 MP4 容器，视频编码和音频编码保持原样，不做转码。实际样本已验证可以被 FFmpeg 识别为 HEVC 视频和 AAC 音频。

### 8.4 网页 Worker 兜底

`_FallbackVideoDecryptor` 对两条路径的输出执行相同的校验。`_validated_video()` 检查 `ftyp` 后，使用 PyAV 解码第一条视频轨道的首帧。如果存在音轨，还要解码第一条音轨的首帧。缺少视频轨道、首帧无法解码或被标记为损坏，都会导致校验失败。首帧通过不能保证整段视频都可播放。

```text
Python 解密并校验首帧
  ├─ 通过 -> 返回 MP4
  └─ 解密或校验失败
       ├─ 原文件超过 64 MiB -> 跳过浏览器兜底
       └─ 原文件不超过 64 MiB -> _ChromeVideoDecryptor
            ├─ 启动临时 Chrome 和独立 profile
            ├─ 注入当前 Cookie
            ├─ 打开私信页面
            ├─ 动态查找 decryptVideo Worker
            ├─ 发送 context 初始化消息
            ├─ 发送 request/decryptVideo 消息
            ├─ 接收 Blob 并转为 Base64
            └─ Python 端校验首帧，通过后返回 MP4
```

Worker 的调用协议如下。

```javascript
{type: "context", id: "...", ____CORS_WORKER____: true}

{
  type: "request",
  handler: "decryptVideo",
  arguments: [skey, encryptedArrayBuffer],
  id: "...",
  ____CORS_WORKER____: true
}
```

浏览器传输视频时会产生 Base64、JSON 等多份副本，因此 64 MiB 限制只用于浏览器兜底。Python 路径仍可处理下载上限 1 GiB 以内的文件。本地校验时如果缺少 PyAV，程序会直接报错，因为浏览器返回的结果也需要 PyAV 校验。

程序通过 CDP 传递 Cookie 和执行页面脚本。同一批导出可以复用临时 Chrome 实例。网页兜底失败或导出结束时，程序会关闭 WebSocket、终止 Chrome 并删除临时 profile。

这个兜底依赖抖音网页端仍提供兼容的 Worker。如果网页端更换协议、入口或密钥规则，Python 和 Worker 都可能失败，需要重新抓取异步 chunk 并更新实现。当前代码保留动态查找和已知入口候选，不能保证对未来网页版本永久兼容。

## 9. 增量导出、去重和本地链接

### 9.1 消息去重

有 `server_message_id` 或 `index_in_conversation` 时，去重键包含会话 ID、服务端消息 ID和会话内序号。缺少这两个 ID 时，程序会对完整消息对象做稳定 JSON 序列化。

用于本地输出的字段不会影响无 ID 消息去重，包括：

- `message_type_name`
- `aweme_url`
- `video_url`
- `local_image_url`
- `local_video_url`
- `sender_nickname`
- `is_self`

这样重复导出不会因为本地补充链接或名称而生成第二条消息。

### 9.2 `--days` 筛选

默认只导出 JSON。`--images` 和 `--videos` 可单独使用或组合使用，分别对应 Python 接口的 `download_images` 和 `download_videos`。`--days N` 只影响本次选中的媒体处理和最近 N 天文件。累计历史仍会保存完整的增量结果。

```bash
.venv/bin/python private_history.py --images --videos --days 7
```

交互式运行时，如果没有显式传入 `--days`，程序会询问最近天数。命令行参数优先于交互输入。

### 9.3 JSON 字段顺序和链接

历史导出会在固定头部字段中写入：

```text
message_type
message_type_name
aweme_url
local_image_url
local_video_url
sender_nickname
is_self
```

正文 `content` 放在后面，其他字段继续保留。媒体成功保存后写入本地 `file://` URI，例如：

```json
{
  "message_type": 30,
  "message_type_name": "视频",
  "local_video_url": "file:///绝对路径/...__videos/123_original.mp4"
}
```

累计 JSON 和最近 N 天 JSON 共用同一批消息对象，因此成功下载后两个文件都会得到本地链接。JSON 本身使用临时文件、`fsync` 和原子替换写入，写入失败时保留旧文件。

## 10. 调试和故障排查

### 10.1 请求失败

视频下载失败时，若有备用地址，程序会继续尝试。所有地址均失败后，标准错误只输出最后一次异常的类型（例如 `TimeoutError`），避免异常正文中的签名 URL 进入日志。

1. 先检查 HTTP 状态码和响应类型。
2. 如果是空响应、HTML 或挑战页，检查 Cookie、`a_bogus`、`msToken`、`webid`、`uifid` 和风控头。
3. 对比浏览器抓包时的 query 顺序、空值字段和 Referer。
4. 检查 `curl_cffi` 的 impersonate 和 HTTP/2 配置。
5. 不要只对比 Python 代码里的 headers 字典，应同时检查 `requestWillBeSentExtraInfo`。

### 10.2 图片无法打开

按顺序检查：

1. 下载密文 MD5 是否匹配。
2. `skey` 是否为 64 位十六进制。
3. nonce 是否是前 12 字节。
4. AES-GCM 认证标签是否位于密文末尾。
5. 解密后魔数是否属于支持的图片格式。
6. `data_size` 是否与明文长度一致。

### 10.3 视频没有画面或声音

按顺序检查：

1. 下载的是 `original_encrypted_url`，不是 `poster` 或预览 URL。
2. 下载密文的 MD5 是否匹配。
3. `skey` 是否来自同一份播放资料。
4. `senc` 样本数量是否与 `stsz` 样本数量一致。
5. 样本偏移是否来自正确的 `stsc` 和 `stco/co64`。
6. 是否只解密 protected 子样本范围。
7. `moov` 中是否移除了加密描述并恢复 `frma` 编码类型。
8. 使用 `ffprobe` 检查容器、视频流和音频流。

### 10.4 Worker 兜底失败

检查以下项目：

- 加密原文件是否超过 64 MiB，当前 Python 环境是否已安装 PyAV（`av`）。
- 本机是否安装 Google Chrome 或 Chromium。
- Chrome 是否允许启动临时 profile 和 DevTools 端口。
- Cookie 是否仍然有效。
- Worker URL 是否返回 JavaScript，而不是登录页或风控页。
- Worker 是否仍支持 `context` 和 `request/decryptVideo` 协议。
- 当前加密视频是否属于网页端能播放的同一加密版本。

## 11. 测试策略

定向测试覆盖以下内容：

- protobuf envelope 和消息字段解析。
- 图片地址校验、AES-GCM 解密、格式识别和增量保存。
- 视频播放资料解析、CDN 校验、MD5 校验、本地保存和失败日志脱敏。
- MP4 box 解析、CENC 样本解密和 `moov` 重建。
- 首帧校验、Worker 兜底的大小限制和异常隔离。
- 累计历史和最近 N 天 JSON 同步写入本地链接。

建议运行：

```bash
.venv/bin/python -B -m pytest -q -p no:cacheprovider \
  tests/test_private_video_decrypt.py \
  tests/test_private_videos.py \
  tests/test_private_images.py \
  tests/test_private_history_export.py \
  tests/test_privactx_connector.py
```

测试使用模拟网络响应和临时目录，不会验证真实账号的登录态、风控状态或未来网页版本的 Worker 兼容性。

## 12. 安全与维护边界

- 只读取用户已授权访问的私信和媒体。
- 不在日志、测试快照或提交记录中保存 Cookie、密钥、签名 URL 或真实聊天正文。
- 下载前校验域名、协议、大小和格式，避免把任意 URL 当作媒体地址访问。
- 浏览器兜底使用独立临时 profile，完成后删除。
- 网页抓包用于理解本项目已授权的调用链，不应绕过验证码、访问控制或其他安全机制。
- 抖音网页接口、参数签名、protobuf 字段和 Worker 入口都可能变化。维护时应先重新抓包，再更新解析器和测试样本。
