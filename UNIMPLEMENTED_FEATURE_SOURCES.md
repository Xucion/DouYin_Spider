# 未实现功能资料索引

保存项目中尚未实现、但网上已有接口或逆向资料的功能，相关信息不够时再去检索。

## 索引

| 功能 | 状态 | 资料 |
|---|---|---|
| 私信历史读取 | 已实现 | [详情](#私信历史读取) |
| 收藏信息读取 | 待研究 | — |
| 点赞信息读取 | 待研究 | — |

## 私信历史读取

- **接口**：`get_message_by_init（获取会话列表的接口）`，协议编号 `2043`；`get_by_conversation（获取历史消息的接口）`，协议编号 `301`。
- **要点**：`protobuf（私信二进制协议）`、`conversation_id（会话 ID）`、`cursor（分页游标）`。
- **资料**：
  - PR #109：<https://github.com/cv-cat/DouYin_Spider/pull/109>
  - creatorhub：<https://deepwiki.com/3441293738/creatorhub/5.1-douyin-integration>
  - douyin-spark：<https://githubhelp.com/xianyulolo8/douyin-spark>
  - TikUltra：<https://tikultra.com/docs/catalog>
  - Matrix-TikTok：<https://pkg.go.dev/github.com/httpjamesm/matrix-tiktok/pkg/libtiktok>

## 新增功能模板

### 功能名称

- **状态**：待研究 / 实现中 / 已实现
- **接口或协议**：
- **资料来源**：
- **实现位置**：
- **备注**：
