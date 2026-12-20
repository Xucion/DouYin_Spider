# coding=utf-8
"""只读导出抖音私信历史记录。"""

import argparse
import os

from dy_apis.douyin_api import DouyinAPI
from utils.common_util import load_env


def build_parser():
    parser = argparse.ArgumentParser(description='只读导出抖音私信历史记录')
    parser.add_argument('--conversation-id', help='会话 ID')
    parser.add_argument('--short-id', type=int, help='会话短 ID')
    parser.add_argument('--conversation-type', type=int, default=1, help='会话类型，默认 1')
    parser.add_argument('--max-pages', type=int, default=20, help='最多翻页数，默认 20')
    parser.add_argument('--count', type=int, default=50, help='每页消息数，最多 50')
    parser.add_argument(
        '--output',
        default='datas/private_history.json',
        help='JSON 输出路径，默认 datas/private_history.json',
    )
    return parser


def choose_conversation(conversations):
    if not conversations:
        raise RuntimeError('没有获取到私信会话')
    print('私信会话列表：')
    for index, conversation in enumerate(conversations, start=1):
        name = conversation.get('name') or '(未命名会话)'
        short_id = conversation.get('conversation_short_id')
        print(
            f'{index}. {name} | '
            f'conversation_id={conversation.get("conversation_id")} | '
            f'short_id={short_id}'
        )
    choice = input('请输入要导出的会话序号：').strip()
    try:
        selected = conversations[int(choice) - 1]
    except (ValueError, IndexError) as exc:
        raise RuntimeError('会话序号无效') from exc
    return selected


def main():
    parser = build_parser()
    args = parser.parse_args()
    auth = load_env()

    if not args.conversation_id or args.short_id is None:
        conversations = DouyinAPI.list_private_conversations(auth)
        selected = choose_conversation(conversations)
        conversation_id = selected['conversation_id']
        short_id = selected['conversation_short_id']
        conversation_type = selected.get('conversation_type') or args.conversation_type
    else:
        conversation_id = args.conversation_id
        short_id = args.short_id
        conversation_type = args.conversation_type

    messages = DouyinAPI.export_private_history(
        auth,
        conversation_id,
        short_id,
        args.output,
        conversation_type=conversation_type,
        max_pages=args.max_pages,
        count=args.count,
    )
    print(f'已导出 {len(messages)} 条消息：{os.path.abspath(args.output)}')


if __name__ == '__main__':
    main()
