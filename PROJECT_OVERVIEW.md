# 项目概览

## 定位

Python 接口库和独立脚本，当前以抖音只读数据读取和私信历史导出为重点。

## 主要入口

| 功能 | 入口 |
|---|---|
| 历史私信导出 | [private_history.py](private_history.py) |
| 抖音接口封装 | [dy_apis/douyin_api.py](dy_apis/douyin_api.py) |
| 私信协议解析 | [utils/im_wire.py](utils/im_wire.py) |
| 实时私信监听 | [dy_apis/douyin_recv_msg.py](dy_apis/douyin_recv_msg.py) |
| 图片下载与解密 | [private_history.py](private_history.py) |

## 历史私信导出

- `list_private_conversations（获取会话列表的函数）`：读取会话并解析名称；
- `get_private_history（获取单页历史消息的函数）`：分页读取历史消息；
- `export_private_history（增量导出历史消息的函数）`：去重、排序、写入累计文件和时间切片；
- `get_im_user_info（获取私信用户资料的函数）`：补充发送者昵称；
- `protobuf（私信二进制协议）`：由 `utils/im_wire.py（私信协议解析文件）` 编解码。

默认输出：

```text
datas/private_history/会话名__短ID.json
datas/private_history/会话名__recent_Nd__短ID.json
datas/private_user_names.json
```

## 只读边界

不主动发送消息、创建会话、标记已读、点赞、评论、收藏变更或发布作品。登录、接口请求、消息同步和图片下载仍会访问网络并写入本地文件。

## 验证

```bash
.venv/bin/python -m pytest -q tests/test_private_history_export.py tests/test_privactx_connector.py tests/test_private_images.py
```

测试使用模拟响应，不验证真实登录状态和线上接口可用性。
