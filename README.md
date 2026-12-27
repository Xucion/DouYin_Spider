# Privactx · 抖音只读连接器

基于 [cv-cat/Douyin_Spider](https://github.com/cv-cat/Douyin_Spider) 的本地分支，
用于把用户授权的抖音私信与作品信息提供给 Privactx。这里只负责数据读取与导出，
不包含 Privactx 的数据库、索引、权限网关或 MCP Server。原项目仅供学习与技术研究使用。

## 入口与边界

| 优先级 | 保留能力 | 入口 |
| --- | --- | --- |
| P0 | 单聊、群聊、联系人昵称、历史私信增量导出、分享卡片、作品详情 | [private_history.py](private_history.py) · [DouyinAPI](dy_apis/douyin_api.py) |
| P1 | 实时私信、个人主页与已发布作品、关注、喜欢页、收藏夹列表 | [DouyinRecvMsg](dy_apis/douyin_recv_msg.py) · [DouyinAPI](dy_apis/douyin_api.py) |
| P2 | 粉丝、评论及回复、通知、按链接或主页导出作品与下载媒体 | [DouyinAPI](dy_apis/douyin_api.py) · [Data_Spider](main.py) · [数据工具](utils/data_util.py) |

已移除公共搜索、推荐流、直播和直播电商、创建会话、发送私信、点赞、评论发布、
收藏变更和创作者发布。查询个人账号标识时仍可能读取创作者站点的个人资料。
“只读”指不主动执行账号业务写操作；登录、同步和下载仍可能访问网络、刷新会话或写入本地文件。
通知查询请求指定不标记已读，服务端实际行为尚未验证。

## 使用

### 1. 首次同步前：配置抖音 Cookie

**配置位置：仓库根目录的 `.env`（与 `private_history.py` 同级），填写 `DY_COOKIES`（抖音主站登录 Cookie）。**
如果已有 `.env`，直接编辑该文件；如果没有，在仓库根目录执行以下命令，从 [.env.example](.env.example) 创建本地配置：

```bash
test -e .env || cp .env.example .env
```

用文本编辑器打开 `.env`，将自己已登录的抖音网页版请求中 `Cookie` 请求头的完整值粘贴到等号后。
保留分号分隔的所有键值对，写在同一行，不要带 `Cookie:` 前缀。以下仅为格式示例：

```dotenv
DY_COOKIES="key1=value1; key2=value2; key3=value3"
```

如改用扫码登录，将该项留空，并确保终端环境中也未设置同名变量。
不要把真实 Cookie 写入 `.env.example`。

### 2. 安装依赖并查看帮助

建议 Python 3.11，部分登录流程依赖 Node.js。在仓库根目录执行：

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python private_history.py --help
```

直接运行 `main.py` 或默认启动 Docker 镜像只显示帮助，不会登录。

### 3. 同步历史私信

以下命令会使用本机配置的授权账号联网并写入本地文件：

```bash
.venv/bin/python private_history.py
.venv/bin/python private_history.py --days 7
```

交互时输入列表中的会话序号（从 1 开始），再输入最近天数，直接回车可导出全部已同步的消息。
非交互调用需同时指定 `--conversation-id` 和 `--short-id`，群聊还需提供对应的 `--conversation-type`。
指定会话后，如已有对应短 ID 的累计文件或指定了 `--output`，程序跳过会话列表请求。
不同账号应隔离本地配置、缓存和输出目录。
不要将凭证、完整聊天文件或昵称缓存提交到 Git 或直接交给 Agent。

### 4. 按需下载并解密私信原图

默认只导出 JSON。加上 `--images` 后，程序会下载并解密直接发送的图片（消息类型 27）的原图。
程序会检查已同步的历史消息，补下载缺少的原图。指定 `--days N` 时只处理最近 N 天的图片。
没有原图时会报告失败，不会另存其他尺寸。

```bash
# 同步会话并保存原图
.venv/bin/python private_history.py --images
```

- 原图保存在累计历史文件旁的 `会话名__短ID__images/` 下，按实际格式命名，如 `消息ID_original.heic`。已有原图会跳过。
- 图片消息的 `local_image_url` 指向本地原图，例如 `file:///Users/me/chat__1__images/123_original.heic`。这是本机绝对路径，空格和中文等字符会进行 URL 编码。累计历史和最近 N 天的文件共用同一链接。
- 只有本次成功保存原图才会写入链接。不加 `--images` 时不检查图片目录。跳过已有文件时保留原有链接，缺少链接时仍为 `null`。移动文件后，旧链接可能失效。
- 单个下载文件上限 64 MiB。签名链接过期、密钥缺失或认证失败时跳过该图，继续处理其他消息，最后以非零状态退出。妥善保管含密钥的 JSON 和已解密的图片。

## Privactx 接入约定

- **历史导入**：默认读取 `datas/private_history/会话名__短ID.json`，这是按时间升序排列的消息数组。
  `--days N` 另存 `__recent_Nd__` 时间切片，不应与累计文件重复导入。昵称缓存位于
  `datas/private_user_names.json`。文件名不是稳定身份标识；导入端需另外绑定本人账号。
- **标识与内容**：按账号、会话、服务端消息 ID 和会话内索引去重。时间为 `timestamp_ms`；
  新导出的正文保存在 `content`，非 JSON 文本保留为字符串，移除重复的 `content_raw`。
  旧记录如果只有 `content_raw`，保留原字段，不再解析。大整数 ID 在 JavaScript 侧需要无损解析。
- **图片字段**（类型 27）保留 `content.inline_pic` 和原图信息，移除 `content.inline_sign` 以及
  `content.resource_url` 中的 `large_url_list`、`medium_url_list`、`thumb_url_list`。
  该规则也适用于再次导出的旧图片消息，与是否使用 `--images` 无关。
- **消息类型与字段顺序**：保留数字 `message_type`，紧随其后写入中文 `message_type_name`
  （如 7 为“文本”、77 为“图文分享”）。未知或缺失的类型名称为 `null`。再次导出会更新旧记录的
  类型名称，名称不参与去重。`aweme_url`（如有）、`sender_nickname` 和 `is_self` 均排在 `content` 前。
- **发送者**：累计历史和时间切片均在每条消息中写入 `sender_nickname` 和 `is_self`。
  仅对缺少昵称的消息按 `sender_sec_uid` 去重，优先使用本地缓存，缺失时批量查询昵称。通过当前账号 UID
  与 `sender_uid` 判断本人。无法确认的字段为 `null`，下次导出会尝试补齐。
  昵称是首次补全时的资料，不一定是发消息时的昵称。新增字段不参与去重。
- **分享**：类型 8、77、105、110 可补充 `aweme_url`。链接不代表作品可访问；
  需要时单独调用 `get_work_info`。默认不下载附件，`--images` 只处理直接发送的图片。
- **卡片精简**：导出时按[字段清单](CHANGELOG.md)去掉分享卡片的头像、封面、空锚点和“拍同款”等模板入口，
  保留作者昵称、标题、作品 ID、评论和直接发送的媒体。**再次导出也会精简该会话的旧消息，**
  如需保留原始卡片，请先备份。此规则不影响实时回调和单页历史接口。
- **覆盖范围**：默认每次最多请求 20 页 × 50 条，遇到整页重复可能提前停止。
  没有历史回填断点，重复执行或指定天数不保证补齐漏掉的旧消息。
- **文件保护** 累计文件无法读取、JSON 无效或内容不是消息对象数组时，导出停止并提示文件路径。
  累计文件和最近 N 天的文件各自写入同目录临时文件，写完后再原子替换。
- **实时事件**：显式构造 `DouyinRecvMsg(auth, on_event=callback)` 并调用 `start()`。
  回调保留 `content_raw` 原始正文，不补全类型名称、昵称和本人标记，也会收到已读通知等非正文事件。默认只打印事件类型，
  不自动写入历史文件。调用方负责过滤、授权、去重和持久化。
- **兴趣数据**：喜欢页与收藏夹是两类不同的数据；收藏夹目前只请求第一页 20 条，
  不提供完整收藏作品或观看历史。实际可用范围取决于账号权限和接口状态。

## 离线检查

```bash
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest -q tests/test_private_history_export.py tests/test_privactx_connector.py tests/test_private_images.py
.venv/bin/python -m pytest -q tests/
```

接入测试使用模拟响应和临时文件，不验证真实登录或平台可用性。
基线 `bc5021d` 已有一项设备档案快照测试失败（`tests/test_dtrait_profile.py`）。
