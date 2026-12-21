# Commit 更新记录

本文件用于记录本仓库后续每次 `commit（Git 本地提交）` 的新增内容、修改内容和回滚内容。

## 记录规则

每次提交后，按照以下格式补充一条记录：

- 提交编号：完整或短提交哈希；
- 提交信息：Git 提交说明；
- 修改内容：本次提交新增、修改或删除的功能；
- 影响范围：涉及的文件、函数和配置；
- 验证结果：编译检查、测试结果或运行结果。

---

## 第 12 次提交 — Add Douyin post links to private history exports

- 提交时间：2026-12-21
- 提交定位：`git log -1 --oneline --grep='^Add Douyin post links to private history exports$' master`（父提交：`7d64228`）。
- 修改内容：
  - 新增 `_add_private_aweme_url（为私信分享卡片生成作品页链接的函数）`，支持短视频、图文、评论和其他作品卡片；
  - 根据评论所属作品的媒体类型生成视频或图文链接，类型不明时使用通用详情页；
  - 增量合并后为新旧消息统一补齐 `aweme_url（作品页链接）`，迁移 `video_url（旧版视频链接）`，不额外请求作品接口；
  - 去重时忽略本地生成的链接，避免重复导出；累计历史和最近天数文件共用同一套链接生成逻辑。
- 影响文件：`dy_apis/douyin_api.py（抖音接口封装文件）`、`tests/test_private_history_export.py（私信导出测试文件）`。
- 验证结果：8 个相关测试通过；Python 编译检查和 Git 差异格式检查通过。

---

## 1749346 — Add incremental private history export

- 提交时间：2026-12-21
- 修改内容：
  - 修改 `export_private_history（增量导出私信历史的函数）`，默认读取已有完整历史并增量同步新消息；
  - 新增 `_private_message_key（生成私信消息去重键的函数）`，使用服务器消息 ID和会话内索引避免重复导出；
  - 新增 `_private_message_sort_key（生成私信消息排序键的函数）`，合并后按消息时间升序排列；
  - 新增 `_load_private_history（读取已有历史文件的函数）` 和 `_write_private_history（写入历史 JSON 文件的函数）`；
  - 每次最多请求 `max_pages（最大请求页数参数）` × `count（每页消息数量参数）` 条消息；
  - 指定 `days（最近天数参数）` 时，先增量更新完整历史，再在本地筛选并单独生成最近天数 JSON 文件；
  - 新增 `recent_output_path（生成最近天数文件路径的函数）`，并避免把最近天数文件误认成完整历史文件；
  - 新增私信增量导出、最近天数导出和文件路径相关测试。
- 影响文件：`dy_apis/douyin_api.py（抖音接口封装文件）`、`private_history.py（私信历史导出脚本）`、`tests/test_private_history_export.py（私信导出测试文件）`。
- 验证结果：5 个相关测试通过；Python 编译检查通过；Git 差异格式检查通过。

---

## f992f36 — Add recent-days filter for private history

- 提交时间：2026-12-21
- 修改内容：
  - 新增 `days（最近天数参数）`，支持筛选最近 N 天的私信消息；
  - 新增 `ask_days（交互询问导出天数的函数）`，选择会话后可直接输入最近天数；
  - 修改 `export_private_history（分页导出私信历史记录的函数）`，按照 `timestamp_ms（消息时间戳）` 过滤历史消息；
  - 当分页数据已经早于 `cutoff_ms（筛选截止时间的毫秒时间戳）` 时停止继续请求更早页面；
  - 保留空输入导出全部历史的行为；
  - 增加 `--days（最近天数命令行参数）`，支持非交互方式指定天数；
  - 导出文件仍按照会话名称和 `short_id（会话短 ID）` 更新对应 JSON 文件。
- 影响文件：`dy_apis/douyin_api.py（抖音接口封装文件）`、`private_history.py（私信历史导出脚本）`。
- 验证结果：最近天数过滤测试通过；Python 编译检查通过；2 个项目测试通过。

## 5f05c19 — Cache names and export history per conversation

- 提交时间：2026-12-21
- 修改内容：
  - 新增 `private_user_names.json（私聊用户昵称缓存文件）`，按 `peer_sec_uid（对方用户安全 ID）` 缓存 `nickname（用户昵称）`；
  - 修改 `list_private_conversations（读取私信会话列表的函数）`，只为未缓存的用户请求昵称；
  - 增加缓存读取和原子写入逻辑，重复运行时减少请求次数；
  - 修改 `private_history.py（私信历史导出脚本）`，默认按照群聊名称或用户名称分别导出 JSON 文件；
  - 增加 `safe_filename（清理会话名称并生成安全文件名的函数）`；
  - 增加 `conversation_output_path（生成会话导出路径的函数）`；
  - 文件名包含 `short_id（会话短 ID）`，避免同名会话互相覆盖；
  - 重复导出同一会话时复用已有文件并更新内容；
  - 保留 `--output（显式指定单个输出文件路径的命令行参数）`，新增 `--output-dir（分会话输出目录的命令行参数）`。
- 影响文件：`dy_apis/douyin_api.py（抖音接口封装文件）`、`private_history.py（私信历史导出脚本）`。
- 验证结果：昵称缓存重复读取测试通过；同一会话重复导出后只生成一个文件；Python 编译检查通过；2 个项目测试通过。

## 0fd593b — Resolve private chat nicknames in conversation list

- 提交时间：2026-12-21
- 修改内容：
  - 新增 `get_im_user_info（批量获取私信用户公开资料的函数）`；
  - 优化 `list_private_conversations（读取私信会话列表的函数）`；
  - 单聊会话识别对方的 `sec_uid（抖音用户安全 ID）`；
  - 通过私信用户资料接口批量获取 `nickname（用户昵称）`；
  - 会话列表优先显示真实昵称，不再只显示 `sec_uid（用户安全 ID）`；
  - 增加 `resolve_names（是否解析会话昵称的开关变量）`；
  - 将私信会话列表请求超时时间从 30 秒调整为 60 秒；
  - 获取昵称失败时保留原有会话列表，不影响历史私信读取。
- 影响文件：`dy_apis/douyin_api.py（抖音接口封装文件）`
- 验证结果：Python 编译检查通过。

## 917ef71 — Sort private messages by ascending time

- 提交时间：2026-12-20
- 修改内容：
  - 在 `export_private_history（分页导出私信历史记录的函数）` 中增加消息排序；
  - 按 `timestamp_ms（消息时间戳字段）` 升序排列；
  - 同一时间戳下，按 `index_in_conversation（会话内消息索引字段）` 和 `server_message_id（服务器消息 ID 字段）` 排序；
  - 导出的 JSON 文件从较早消息排列到较新消息。
- 影响文件：`dy_apis/douyin_api.py（抖音接口封装文件）`
- 验证结果：Python 编译检查通过。

## 4426a3e — Revert crawler startup changes

- 提交时间：2026-12-20
- 修改内容：
  - 恢复 `main.py（项目主入口文件）` 到原始状态；
  - 恢复 `.gitignore（Git 忽略规则文件）` 到原始状态；
  - 撤销搜索“榴莲”、限制最多 5 条作品和禁用自动私信的启动逻辑；
  - 保留私信历史读取功能相关代码。
- 影响文件：`main.py（项目主入口文件）`、`.gitignore（Git 忽略规则文件）`
- 验证结果：提交并推送成功。

## 5761023 — Add read-only private history export

- 提交时间：2026-12-20
- 修改内容：
  - 新增 `private_history.py（私信历史导出脚本）`，支持选择会话并导出历史消息；
  - 新增 `utils/im_wire.py（抖音 PC 私信 protobuf 协议解析工具）`；
  - 新增 `list_private_conversations（读取私信会话列表的函数）`；
  - 新增 `get_private_history（读取指定会话历史消息的函数）`；
  - 新增 `export_private_history（分页导出历史消息的函数）`；
  - 仅调用读取接口，不调用 `send_msg（发送私信的函数）`、`create_conversation（创建私信会话的函数）` 或 `mark_read（标记已读的函数）`；
  - 修复单聊会话名称显示 protobuf（二进制协议数据）乱码的问题；
  - 增加私信导出文件的 Git 忽略规则。
- 影响文件：`private_history.py（私信历史导出脚本）`、`utils/im_wire.py（私信协议解析工具）`、`dy_apis/douyin_api.py（抖音接口封装文件）`、`.gitignore（Git 忽略规则文件）`。
- 验证结果：私信会话列表读取成功，历史消息读取成功，JSON 导出成功，相关测试通过。

---

## 后续提交

今后每次创建新的 `commit（Git 本地提交）` 时，都应在本文件顶部新增对应记录，并说明本次提交的功能变化和验证结果。
