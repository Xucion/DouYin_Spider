import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from dy_apis.douyin_api import DouyinAPI
from private_history import recent_output_path
from utils.private_videos import export_private_videos


VIDEO_URL = 'https://v95-sz-cold.douyinvod.com/test/video.mp4?signature=private'
MP4 = b'\x00\x00\x00\x1cftypisom\x00\x00\x02\x00isomiso2mp41' + b'video-bytes'


def video_message():
    return {
        'message_type': 30,
        'server_message_id': 123,
        'content': {'video': {
            'is_new_encrypt': 1,
            'md5': '0' * 32,
            'skey': '1' * 32,
            'tkey': 'vid-v0203example',
            'vid': 'v0203example',
        }},
    }


def http_response(*, data=None, payload=None):
    response = MagicMock()
    response.status_code = 200
    response.headers = {'content-length': str(len(data))} if data is not None else {}
    response.json.return_value = payload
    response.iter_content.return_value = [data] if data is not None else []
    return response


def json_response(payload):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = payload
    return response


def auth():
    return SimpleNamespace(
        cookie={'UIFID': 'uifid', 's_v_web_id': 'verify_1'},
        webid='webid',
        msToken='mstoken',
    )


def test_video_resolves_play_url_and_saves_original(tmp_path):
    message = video_message()
    payload = {'err_no': 0, 'data': {'play_infos': [{
        'original_encrypted_url': {'main_url': VIDEO_URL},
        'encrypted_url': {'main_url': VIDEO_URL},
    }]}}
    with patch('utils.private_videos.requests.post', return_value=json_response(payload)) as post, \
            patch('utils.private_videos.requests.get', return_value=http_response(data=MP4)) as get:
        counts = export_private_videos([message], auth(), tmp_path)

    assert counts == {'saved': 1}
    path = tmp_path / '123_original.mp4'
    assert path.read_bytes() == MP4
    assert message['local_video_url'] == path.as_uri()
    body = json.loads(post.call_args.kwargs['data'])
    assert body['req_infos'] == [{'item_id': 0, 'tos_key': 'vid-v0203example', 'type': 2}]
    assert get.call_args.args[0] == VIDEO_URL


def test_video_reuses_existing_file_without_request_or_backfill(tmp_path):
    message = video_message()
    path = tmp_path / '123_original.mp4'
    path.write_bytes(MP4)
    with patch('utils.private_videos.requests.post', side_effect=AssertionError('unexpected resolve')):
        assert export_private_videos([message], auth(), tmp_path) == {'existing': 1}
    assert 'local_video_url' not in message


def test_video_failure_isolated_and_does_not_accept_untrusted_url(tmp_path):
    message = video_message()
    payload = {'err_no': 0, 'data': {'play_infos': [{
        'original_encrypted_url': {'main_url': 'https://example.com/video.mp4'},
    }]}}
    with patch('utils.private_videos.requests.post', return_value=json_response(payload)), \
            patch('utils.private_videos.requests.get', side_effect=AssertionError('unexpected download')):
        counts = export_private_videos([message], auth(), tmp_path)
    assert counts == {'failed': 1}
    assert message['local_video_url'] is None
    assert not list(tmp_path.iterdir())


def test_history_export_writes_video_link_to_cumulative_and_recent_files(tmp_path):
    message = video_message()
    message['timestamp_ms'] = int(time.time() * 1000)
    output = tmp_path / 'chat__1.json'
    recent = recent_output_path(output, 1)
    payload = {'err_no': 0, 'data': {'play_infos': [{
        'original_encrypted_url': {'main_url': VIDEO_URL},
    }]}}
    with patch.object(DouyinAPI, 'get_private_history', return_value=([message], 0)), \
            patch('utils.private_videos.requests.post', return_value=json_response(payload)), \
            patch('utils.private_videos.requests.get', return_value=http_response(data=MP4)):
        result = DouyinAPI.export_private_history(
            auth(), 'chat', 1, output, days=1, download_images=True,
        )
    assert result[0]['local_video_url'] == (tmp_path / 'chat__1__videos/123_original.mp4').as_uri()
    assert json.loads(output.read_text(encoding='utf-8'))[0]['local_video_url'] == result[0]['local_video_url']
    assert json.loads(recent.read_text(encoding='utf-8'))[0]['local_video_url'] == result[0]['local_video_url']
