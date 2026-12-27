import json
import time
from unittest.mock import Mock, patch

from dy_apis.douyin_api import DouyinAPI
from private_history import conversation_output_path, recent_output_path


def test_incremental_export_merges_and_stops_after_overlap(tmp_path):
    now = int(time.time() * 1000)
    existing = [
        {'server_message_id': 1, 'index_in_conversation': 1, 'timestamp_ms': now - 2000},
        {'server_message_id': 2, 'index_in_conversation': 2, 'timestamp_ms': now - 1000},
    ]
    newest_page = [
        {'server_message_id': 3, 'index_in_conversation': 3, 'timestamp_ms': now},
        existing[1],
    ]
    overlap_page = [existing[1], existing[0]]
    output = tmp_path / 'history.json'
    output.write_text(json.dumps(existing), encoding='utf-8')

    with patch.object(
        DouyinAPI,
        'get_private_history',
        side_effect=[(newest_page, 1), (overlap_page, 0)],
    ) as request:
        messages = DouyinAPI.export_private_history(
            None,
            'conversation',
            1,
            str(output),
            max_pages=5,
            count=2,
        )

    assert [message['server_message_id'] for message in messages] == [1, 2, 3]
    assert request.call_count == 2
    assert json.loads(output.read_text(encoding='utf-8')) == messages


def test_recent_days_export_updates_full_file_and_writes_separate_file(tmp_path):
    now = int(time.time() * 1000)
    page = [
        {'server_message_id': 2, 'index_in_conversation': 2, 'timestamp_ms': now},
        {'server_message_id': 1, 'index_in_conversation': 1, 'timestamp_ms': now - 1000},
    ]
    output = tmp_path / '会话__123.json'
    recent = recent_output_path(output, 1)

    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)):
        messages = DouyinAPI.export_private_history(
            None,
            'conversation',
            123,
            str(output),
            days=1,
        )

    assert output.exists()
    assert recent.exists()
    assert json.loads(output.read_text(encoding='utf-8')) == [
        {**m, 'sender_nickname': None, 'is_self': None} for m in page[::-1]
    ]
    assert json.loads(recent.read_text(encoding='utf-8')) == messages


def test_history_omits_raw_content_on_export_and_reexport(tmp_path):
    now = int(time.time() * 1000)
    output = tmp_path / '会话__123.json'
    recent = recent_output_path(output, 1)
    old = {'timestamp_ms': now - 1000, 'content_raw': '{"text":"你好"}'}
    output.write_text(json.dumps([old]), encoding='utf-8')
    page = [
        {'timestamp_ms': now, 'content': None, 'content_raw': ''},
        {**old, 'content': {'text': '你好'}},
    ]
    expected = [
        {'timestamp_ms': now - 1000, 'content': {'text': '你好'}, 'sender_nickname': None, 'is_self': None},
        {'timestamp_ms': now, 'content': None, 'sender_nickname': None, 'is_self': None},
    ]
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)):
        for _ in range(2):
            assert DouyinAPI.export_private_history(None, 'conversation', 123, str(output), days=1) == expected
            for path in (output, recent):
                assert json.loads(path.read_text(encoding='utf-8')) == expected
    assert all('content_raw' in m for m in page)


def test_history_strips_only_card_previews_without_changing_source():
    image = {'url_list': ['preview'], 'width': 100}
    post_preview = {
        'content_thumb': image, 'cover_url': image, 'cover_url_v2': image,
        'cover_width': 100, 'cover_height': 200,
    }
    post = {'content_name': '作者', 'content_title': '标题', 'itemId': '123', 'uid': '42'}
    comment = {'comment': '正文', 'comment_url': image, 'itemId': '123'}
    live = {'room_id': '42', 'room_owner_name': '主播', 'room_description': '简介'}
    for kind, keep, drop in [
        (8, post, post_preview),
        (77, {**post, 'image_count': 3}, post_preview),
        (168, {**post, 'article_info': {'business_id': '42'}}, post_preview),
        (105, comment, {'content_thumb': image, 'cover_url': image}),
        (110, {'item_id': '123'}, {'cover_url': image}),
        (110, {'aweme_info': {'item_id': 123}}, {'cover_url': image}),
        (21, live, {'cover_url': image, 'room_owner_avatar': image, 'bottom_card_icon': image}),
    ]:
        keep = {**keep, 'future_field': {'cover_url': image}}
        source = {'message_type': kind, 'content': {**keep, **drop}}
        result = DouyinAPI._history_message(source)
        assert result['content'] == keep
        assert source['content'] == {**keep, **drop}
        assert DouyinAPI._history_message(result) == result


def test_history_preserves_attachments_unrecognized_cards_and_non_object_content():
    media = {'cover_url': 'image', 'cover_width': 10, 'content_thumb': 'thumb',
             'resource_url': 'original', 'poster': 'poster', 'video': 'clip'}
    for kind in (1, 5, 7, 17, 27, 30, 91, 110, 502, 40001, 99999):
        message = {'message_type': kind, 'content': media.copy()}
        assert DouyinAPI._history_message(message)['content'] == media
    for content in (None, 'plain text', ['item']):
        assert DouyinAPI._history_message({'message_type': 8, 'content': content})['content'] == content


def test_card_preview_cleanup_before_dedup_for_history_and_recent_files(tmp_path):
    now = int(time.time() * 1000)
    output = tmp_path / 'history.json'
    recent = tmp_path / 'recent.json'
    card = {'message_type': 77, 'timestamp_ms': now - 1000}
    body = {'itemId': '123', 'content_name': '作者'}
    old = {**card, 'content_raw': json.dumps({**body, 'cover_url': 'old'})}
    output.write_text(json.dumps([old]), encoding='utf-8')
    page = [
        {'message_type': 8, 'timestamp_ms': now, 'content': {'itemId': '456', 'content_thumb': 'avatar'}},
        {**card, 'content': {**body, 'cover_url': 'new'}},
    ]
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)):
        for _ in range(2):
            messages = DouyinAPI.export_private_history(
                None, 'conversation', 1, str(output), days=1, recent_output_path=str(recent),
            )
            assert [m['content'] for m in messages] == [body, {'itemId': '456'}]
            assert messages[0]['aweme_url'].endswith('/note/123')
            assert messages[1]['aweme_url'].endswith('/video/456')
            for path in (output, recent):
                assert json.loads(path.read_text(encoding='utf-8')) == messages


def test_history_resolves_senders_once_and_backfills_cached_and_old_messages(tmp_path):
    auth = Mock()
    auth.get_uid.return_value = 42
    output = tmp_path / 'group.json'
    recent = tmp_path / 'recent.json'
    cache = tmp_path / 'names.json'
    cache.write_text(json.dumps({'a': '甲'}), encoding='utf-8')
    now = int(time.time() * 1000)
    old = {'sender_uid': 1, 'sender_sec_uid': 'a', 'timestamp_ms': now - 1000}
    output.write_text(json.dumps([old]), encoding='utf-8')
    page = [
        {'sender_uid': '42', 'sender_sec_uid': 'b', 'timestamp_ms': now},
        {'sender_uid': 42, 'sender_sec_uid': 'b', 'timestamp_ms': now - 100},
        {'sender_uid': 3, 'sender_sec_uid': 'c', 'timestamp_ms': now - 200},
        old,
    ]
    profiles = {'b': {'nickname': ' 乙 '}, 'c': {'nickname': '丙'}}
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)), \
            patch.object(DouyinAPI, 'get_im_user_info', return_value=profiles) as lookup:
        for _ in range(2):
            messages = DouyinAPI.export_private_history(
                auth, 'group', 1, str(output), conversation_type=2, days=1,
                recent_output_path=str(recent), name_cache_path=cache,
            )
            assert [(m['sender_nickname'], m['is_self']) for m in messages] == [
                ('甲', False), ('丙', False), ('乙', True), ('乙', True),
            ]
            for path in (output, recent):
                assert json.loads(path.read_text(encoding='utf-8')) == messages
        lookup.assert_called_once_with(auth, ['b', 'c'], timeout=30)
    assert json.loads(cache.read_text(encoding='utf-8')) == {'a': '甲', 'b': '乙', 'c': '丙'}


def test_sender_lookup_failure_preserves_export_and_retries_on_overlap(tmp_path):
    auth = Mock()
    auth.get_uid.side_effect = [RuntimeError(), 7]
    output = tmp_path / 'history.json'
    cache = tmp_path / 'names.json'
    page = [{'sender_uid': 7, 'sender_sec_uid': 'a', 'content': {'text': '消息'}}]
    with patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)), \
            patch.object(DouyinAPI, 'get_im_user_info', side_effect=[TimeoutError(), {'a': {'nickname': '甲'}}]):
        first = DouyinAPI.export_private_history(auth, 'chat', 1, str(output), name_cache_path=cache)
        assert first == [{**page[0], 'sender_nickname': None, 'is_self': None}]
        assert not cache.exists()
        second = DouyinAPI.export_private_history(auth, 'chat', 1, str(output), name_cache_path=cache)
        assert second == [{**page[0], 'sender_nickname': '甲', 'is_self': True}]


def test_conversation_output_path_ignores_recent_days_file(tmp_path):
    recent = tmp_path / '会话__recent_3d__123.json'
    recent.write_text('[]', encoding='utf-8')

    output = conversation_output_path(
        {'name': '会话', 'conversation_short_id': 123},
        tmp_path,
    )

    assert output == tmp_path / '会话__123.json'


def test_aweme_links_backfill_history_and_survive_incremental_export(tmp_path):
    now = int(time.time() * 1000)
    old = {'message_type': 8, 'content': {'itemId': '123'}, 'timestamp_ms': now - 1000}
    new = {'message_type': 77, 'content': {'itemId': 456}, 'timestamp_ms': now}
    output = tmp_path / 'history.json'
    recent = tmp_path / 'recent.json'
    legacy = {**old, 'video_url': 'https://www.douyin.com/video/123'}
    output.write_text(json.dumps([legacy]), encoding='utf-8')

    with patch.object(DouyinAPI, 'get_private_history', side_effect=[([new, old], 0), ([old], 0)]):
        messages = DouyinAPI.export_private_history(
            None, 'conversation', 1, str(output), days=1, recent_output_path=str(recent),
        )
        assert messages == [
            {**old, 'aweme_url': 'https://www.douyin.com/video/123', 'sender_nickname': None, 'is_self': None},
            {**new, 'aweme_url': 'https://www.douyin.com/note/456', 'sender_nickname': None, 'is_self': None},
        ]
        assert json.loads(recent.read_text(encoding='utf-8')) == messages
        assert DouyinAPI.export_private_history(None, 'conversation', 1, str(output)) == messages
        assert json.loads(output.read_text(encoding='utf-8')) == messages


def test_aweme_links_for_comments_and_other_share_cards():
    for message_type, content, path in [
        (105, {'itemId': '123', 'media_type': 1}, 'video/123'),
        (105, {'itemId': 456, 'media_type': '2'}, 'note/456'),
        (105, {'itemId': 789}, 'discover?modal_id=789'),
        (110, {'item_id': '123'}, 'discover?modal_id=123'),
        (110, {'aweme_info': {'item_id': 456}}, 'discover?modal_id=456'),
    ]:
        message = {'message_type': message_type, 'content': content}
        DouyinAPI._add_private_aweme_url(message)
        assert message['aweme_url'] == f'https://www.douyin.com/{path}'


def test_aweme_links_skip_other_cards_and_invalid_ids():
    for message in [
        {'message_type': 7, 'content': {'itemId': '123'}},
        {'message_type': 77, 'content': {'itemId': 0}},
        {'message_type': 105, 'content': {'comment_id': '123'}},
        {'message_type': 110, 'content': {'aweme_info': None}},
        {'message_type': 8, 'content': 'invalid'},
        {'message_type': 8, 'content': {}},
        {'message_type': 8, 'content': {'itemId': '123/other'}},
    ]:
        DouyinAPI._add_private_aweme_url(message)
        assert 'aweme_url' not in message
