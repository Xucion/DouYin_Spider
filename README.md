# Privactx · 抖音只读连接器

基于 [DouYin_Spider](https://github.com/cv-cat/DouYin_Spider) 的本地分支，用于读取和导出用户授权的抖音数据，当前重点是历史私信。

本项目只负责数据读取、处理和本地导出，不包含数据库、索引、权限网关或 MCP Server。原项目仅供学习和技术研究使用。

## 文档

- [项目概览](PROJECT_OVERVIEW.md)：功能边界、代码入口、数据结构和测试说明
- [未实现功能资料索引](UNIMPLEMENTED_FEATURE_SOURCES.md)：可复用的接口和逆向资料
- [更新日志](CHANGELOG.md)：功能和字段变更记录

## 快速开始

### 1. 配置 Cookie

```bash
test -e .env || cp .env.example .env
```

编辑 `.env`，填写 `DY_COOKIES`（抖音主站登录 Cookie）：

```dotenv
DY_COOKIES="key1=value1; key2=value2"
```

不要提交真实 Cookie、聊天记录或昵称缓存。

### 2. 安装依赖

建议使用 Python 3.11：

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

### 3. 导出历史私信

```bash
.venv/bin/python private_history.py --help
.venv/bin/python private_history.py
.venv/bin/python private_history.py --days 7
```

程序会列出私信会话，选择会话后导出 JSON。默认使用增量同步；指定 `--days N` 时，从累计历史中筛选最近 N 天并另存文件。

### 4. 下载私信图片和视频原文件

```bash
.venv/bin/python private_history.py --images
```

仅处理直接发送的图片和视频，不下载分享作品。图片会保存到历史文件旁的 `__images/` 目录，视频会保存到 `__videos/` 目录。
已有文件直接跳过，不补写本地链接。图片使用消息中的原图地址和密钥下载解密。

视频通过 `content.video.tkey` 获取原视频地址，下载后优先用 Python 解密。保存前使用 PyAV 检查视频首帧，有音轨时也检查音频首帧。本地解密或校验失败时，仅对不超过 64 MiB 的视频启动临时 Chrome 或 Chromium，调用网页端 `decryptVideo` Worker 重试并执行相同校验。视频保存成功后才写入 `local_video_url`。

无论是否启用 `--images`，导出历史时都会保留视频消息的内嵌预览 `content.inline_pic`，移除 `content.inline_sign` 和 `content.poster`。再次导出时，累计文件中的旧视频消息也会按此规则精简。

## 当前边界

- 历史私信：只读、支持单聊和群聊、增量导出、消息排序、发送者信息和作品链接。
- 实时私信：保留 WebSocket 接收能力，不自动写入历史文件。
- 其他接口：以项目概览和源码实际情况为准。
- 不主动发送消息、创建会话、点赞、评论、收藏变更或发布作品。

## 离线检查

```bash
.venv/bin/python -m pytest -q tests/test_private_history_export.py tests/test_privactx_connector.py tests/test_private_images.py tests/test_private_videos.py tests/test_private_video_decrypt.py
```

测试使用模拟响应和临时文件，不代表真实账号或线上接口一定可用。
