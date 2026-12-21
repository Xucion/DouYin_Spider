import json
import time
from unittest.mock import patch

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
    assert json.loads(output.read_text(encoding='utf-8')) == page[::-1]
    assert json.loads(recent.read_text(encoding='utf-8')) == messages


def test_conversation_output_path_ignores_recent_days_file(tmp_path):
    recent = tmp_path / '会话__recent_3d__123.json'
    recent.write_text('[]', encoding='utf-8')

    output = conversation_output_path(
        {'name': '会话', 'conversation_short_id': 123},
        tmp_path,
    )

    assert output == tmp_path / '会话__123.json'
