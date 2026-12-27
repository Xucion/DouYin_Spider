"""Connector contract tests: synthetic frames only; no credentials or live requests."""

import runpy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from builder.auth import DouyinAuth
from builder.params import Params
from dy_apis.douyin_api import DouyinAPI
from dy_apis.douyin_recv_msg import DouyinRecvMsg
from utils.im_wire import as_int, nested, parse_proto, pb_int, pb_msg, pb_str


def test_read_only_api_surface():
    public = {name for name in vars(DouyinAPI)
              if not name.startswith('_') and callable(getattr(DouyinAPI, name))}
    assert public == {
        'list_private_conversations', 'get_conversation_list', 'get_private_history',
        'export_private_history', 'get_im_user_info', 'get_my_uid', 'get_my_sec_uid',
        'get_user_info', 'get_user_work_info', 'get_user_all_work_info', 'get_work_info',
        'get_user_favorite', 'get_collect_list', 'get_device_id',
        'get_user_follower_list', 'get_some_user_follower_list',
        'get_user_following_list', 'get_some_user_following_list',
        'get_notice_list', 'get_some_notice_list',
        'get_work_out_comment', 'get_work_inner_comment', 'get_work_all_out_comment',
        'get_work_all_inner_comment', 'get_work_all_comment',
    }
    assert not hasattr(DouyinAuth, 'live_auth')
    assert not hasattr(DouyinAuth, 'bootstrap_creator_session')


def test_main_only_prints_help(capsys):
    with patch('utils.common_util.load_env', side_effect=AssertionError('unexpected login')):
        runpy.run_module('main', run_name='__main__')
    assert 'private_history.py' in capsys.readouterr().out


def test_existing_conversation_details_exclude_ticket():
    auth = SimpleNamespace(cookie={}, get_uid=lambda: 1)
    metadata = pb_int(12, 1) + pb_str(13, 'owner')
    conversation = (pb_str(1, 'example') + pb_int(2, 3) + pb_str(4, 'not-context')
                    + pb_msg(50, metadata))
    with patch('dy_apis.douyin_api.requests.post') as post:
        post.return_value.content = pb_msg(6, pb_msg(610, pb_msg(1, conversation)))
        result = DouyinAPI.get_conversation_list(auth, 2, 3)
    assert result == {'conversation_id': 'example', 'conversation_short_id': 3,
                      'owner_uid': 1, 'owner_sec_uid': 'owner'}
    request = parse_proto(post.call_args.kwargs['data'])
    assert as_int(request, 1) == 610
    assert nested(nested(nested(request, 8), 610), 1)[2] == 3


def test_notification_query_does_not_request_mark_read():
    auth = SimpleNamespace(cookie={'s_v_web_id': 'test'}, msToken='test', webid='test')
    with patch('dy_apis.douyin_api.requests.get') as get, patch.object(Params, 'with_a_bogus'):
        get.return_value.text = '{}'
        get.return_value.json.return_value = {'notice_list_v2': ['example']}
        assert DouyinAPI.get_notice_list(auth)['notice_list'] == ['example']
    assert get.call_args.kwargs['params']['is_mark_read'] == '0'


def make_push(kind, content):
    raw = pb_str(1, 'sample') + pb_int(6, kind) + pb_str(8, content)
    return pb_str(7, 'pb') + pb_msg(8, pb_msg(6, pb_msg(500, pb_msg(5, raw))))


@pytest.mark.parametrize('kind,content', [
    (7, '{"text":"example"}'), (5, '{}'), (17, '{}'), (27, '{}'),
    (8, '{"itemId":"123"}'), (77, '{"itemId":"123"}'), (50001, '{"read_index":2}'),
])
def test_push_callbacks_without_live_module(kind, content, capsys):
    events = []
    with patch.object(DouyinAPI, 'get_device_id', return_value='test'):
        listener = DouyinRecvMsg(SimpleNamespace(cookie={'sessionid': 'test'}), on_event=events.append)
    assert 'token' not in Params().get()
    listener.on_message(None, b'\x42\x05')
    listener.on_message(None, pb_str(7, 'text/json'))
    listener.on_message(None, make_push(kind, content))
    event, = events
    assert event['message_type'] == kind
    assert event['content_raw'] == content
    if kind in (8, 77):
        assert event['aweme_url'].endswith('/123')
    assert not capsys.readouterr().out
    listener.on_event = None
    listener.on_message(None, make_push(7, '{"text":"private-example"}'))
    assert 'private-example' not in capsys.readouterr().out


def test_conversation_list_skips_recent_messages():
    auth = SimpleNamespace(cookie={}, get_uid=lambda: 1)
    core = pb_str(1, 'chat') + pb_int(2, 123) + pb_int(3, 2) + pb_str(5, 'group')
    entry = pb_msg(1, core) + pb_msg(2, pb_int(6, 7) + pb_str(8, 'example'))
    with patch('dy_apis.douyin_api.requests.post') as post, \
            patch('dy_apis.douyin_api.parse_chat_message') as parse:
        post.return_value.status_code = 200
        post.return_value.content = pb_msg(6, pb_msg(2043, pb_msg(1, entry)))
        chat, = DouyinAPI.list_private_conversations(auth)
    parse.assert_not_called()
    assert chat['name'] == 'group'
    assert 'last_messages' not in chat


@pytest.mark.parametrize('requested,expected', [(0, 1), (20, 20), (99, 50)])
def test_single_history_page_limits_count_and_keeps_raw_content(requested, expected):
    auth = SimpleNamespace(cookie={})
    raw = '{"inline_sign":"sign","inline_pic":"image"}'
    entry = pb_int(6, 27) + pb_str(8, raw)
    with patch('dy_apis.douyin_api.requests.post') as post:
        post.return_value.status_code = 200
        post.return_value.content = pb_msg(6, pb_msg(301, pb_msg(1, entry)))
        messages, _ = DouyinAPI.get_private_history(auth, 'chat', 123, count=requested)
    request = parse_proto(post.call_args.kwargs['data'])
    assert as_int(nested(nested(request, 8), 301), 6) == expected
    assert messages[0]['content_raw'] == raw
    assert messages[0]['content']['inline_sign'] == 'sign'
