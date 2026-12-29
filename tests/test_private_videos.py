import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import av
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from websocket import WebSocketTimeoutException

import private_history
from dy_apis.douyin_api import DouyinAPI
from private_history import recent_output_path
from utils.private_video_decrypt import _decrypt_sample, decrypt_video
from utils.private_videos import _FallbackVideoDecryptor, _resolve_video_urls, export_private_videos


VIDEO_URL = 'https://v95-sz-cold.douyinvod.com/test/video.mp4?signature=private'
MP4 = b'\x00\x00\x00\x1cftypisom\x00\x00\x02\x00isomiso2mp41' + b'video-bytes'


def video_message():
    return {
        'message_type': 30,
        'server_message_id': 123,
        'content': {'video': {
            'is_new_encrypt': 1,
            'md5': hashlib.md5(MP4, usedforsecurity=False).hexdigest(),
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


def auth():
    return SimpleNamespace(
        cookie={'UIFID': 'uifid', 's_v_web_id': 'verify_1'},
        webid='webid',
        msToken='mstoken',
    )


class FakeDecryptor:
    def decrypt(self, skey, encrypted):
        assert skey == '1' * 32
        return encrypted

    def close(self):
        pass


def test_video_resolves_play_url_and_saves_original(tmp_path):
    message = video_message()
    payload = {'err_no': 0, 'data': {'play_infos': [{
        'original_encrypted_url': {'main_url': VIDEO_URL},
        'encrypted_url': {'main_url': VIDEO_URL},
    }]}}
    with patch('utils.private_videos.requests.post', return_value=http_response(payload=payload)) as post, \
            patch('utils.private_videos.requests.get', return_value=http_response(data=MP4)) as get:
        counts = export_private_videos([message], auth(), tmp_path, decryptor=FakeDecryptor())

    assert counts == {'saved': 1}
    path = tmp_path / '123_original.mp4'
    assert path.read_bytes() == MP4
    assert message['local_video_url'] == path.as_uri()
    body = json.loads(post.call_args.kwargs['data'])
    assert body['req_infos'] == [{'item_id': 0, 'tos_key': 'vid-v0203example', 'type': 2}]
    assert get.call_args.args[0] == VIDEO_URL


def test_video_play_requests_do_not_reuse_previous_parameters():
    payload = {'data': {'play_infos': [{'original_encrypted_url': {'main_url': VIDEO_URL}}]}}
    with patch('utils.private_videos.requests.post', return_value=http_response(payload=payload)), \
            patch('utils.private_videos.generate_a_bogus', side_effect=['first', 'second']) as sign:
        for key in ('video-one', 'video-two'):
            _resolve_video_urls(auth(), {'tkey': key})

    assert sign.call_count == 2
    for call in sign.call_args_list:
        assert 'a_bogus=' not in call.args[0]


def test_video_reuses_existing_file_without_request_or_backfill(tmp_path):
    message = video_message()
    path = tmp_path / '123_original.mp4'
    path.write_bytes(MP4)
    with patch('utils.private_videos.requests.post', side_effect=AssertionError('unexpected resolve')):
        assert export_private_videos([message], auth(), tmp_path, decryptor=FakeDecryptor()) == {'existing': 1}
    assert 'local_video_url' not in message


def test_video_failure_isolated_and_does_not_accept_untrusted_url(tmp_path):
    message = video_message()
    payload = {'err_no': 0, 'data': {'play_infos': [{
        'original_encrypted_url': {'main_url': 'https://example.com/video.mp4'},
    }]}}
    with patch('utils.private_videos.requests.post', return_value=http_response(payload=payload)), \
            patch('utils.private_videos.requests.get', side_effect=AssertionError('unexpected download')):
        counts = export_private_videos([message], auth(), tmp_path, decryptor=FakeDecryptor())
    assert counts == {'failed': 1}
    assert message['local_video_url'] is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('error_type', [TimeoutError, ValueError])
def test_video_failure_only_logs_last_error_type(tmp_path, capsys, error_type):
    message = video_message()
    backup = VIDEO_URL.replace('private', 'backup')
    candidates = [(VIDEO_URL, '1' * 32), (backup, '1' * 32)]
    errors = [OSError(VIDEO_URL), error_type(backup)]
    with patch('utils.private_videos._resolve_video_urls', return_value=candidates), \
            patch('utils.private_videos.requests.get', side_effect=errors) as get:
        counts = export_private_videos([message], auth(), tmp_path)

    assert get.call_count == 2
    assert counts == {'failed': 1}
    assert message['local_video_url'] is None
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == f'{error_type.__name__}\n'


def test_decrypt_sample_preserves_clear_subsamples():
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    iv = bytes.fromhex("0011223344556677")
    protected = b"encrypted-one" + b"encrypted-two"
    decryptor = Cipher(
        algorithms.AES(key), modes.CTR(iv + b"\0" * 8)
    ).encryptor()
    encrypted = decryptor.update(protected) + decryptor.finalize()
    source = b"HEAD" + encrypted[:13] + b"KEEP" + encrypted[13:]
    expected = b"HEAD" + protected[:13] + b"KEEP" + protected[13:]

    assert _decrypt_sample(source, key, iv, [(4, 13), (4, 13)]) == expected


def encrypted_mp4(path, faststart=False):
    options = {
        'encryption_scheme': 'cenc-aes-ctr',
        'encryption_key': '1' * 32,
        'encryption_kid': '2' * 32,
    }
    if faststart:
        options['movflags'] = '+faststart'
    with av.open(str(path), 'w', format='mp4', options=options) as container:
        stream = container.add_stream('mpeg4', rate=1)
        stream.width = stream.height = 64
        frame = av.VideoFrame(64, 64, 'yuv420p')
        for plane in frame.planes:
            plane.update(bytes([128]) * plane.buffer_size)
        container.mux(stream.encode(frame))
        container.mux(stream.encode())
    return path.read_bytes()


@pytest.mark.parametrize('faststart', [False, True])
def test_video_layout_and_decode(tmp_path, faststart):
    source = encrypted_mp4(tmp_path / 'input.mp4', faststart)
    assert (source.index(b'moov') < source.index(b'mdat')) == faststart
    with patch('utils.private_videos._ChromeVideoDecryptor') as chrome:
        result = _FallbackVideoDecryptor(auth()).decrypt('1' * 32, source)
    chrome.assert_not_called()
    assert result.index(b'mdat') == source.index(b'mdat')
    path = tmp_path / 'output.mp4'
    path.write_bytes(result)
    with av.open(str(path)) as container:
        assert next(container.decode(video=0)).width == 64


@pytest.mark.parametrize('python_result', [ValueError('new algorithm'), MP4])
def test_video_python_failure_or_invalid_output_falls_back(tmp_path, python_result):
    source = encrypted_mp4(tmp_path / 'input.mp4')
    valid = decrypt_video(source, '1' * 32)
    with patch('utils.private_videos.decrypt_video', side_effect=[python_result]), \
            patch('utils.private_videos._ChromeVideoDecryptor') as chrome:
        worker = chrome.return_value
        worker.decrypt.return_value = valid
        decryptor = _FallbackVideoDecryptor(auth())
        assert decryptor.decrypt('1' * 32, source) == valid
        decryptor.close()
    worker.decrypt.assert_called_once_with('1' * 32, source)
    worker.close.assert_called_once()


def test_worker_invalid_output_is_not_saved(tmp_path):
    message = video_message()
    with patch('utils.private_videos._resolve_video_urls', return_value=[(VIDEO_URL, '1' * 32)]), \
            patch('utils.private_videos._download', return_value=MP4), \
            patch('utils.private_videos._ChromeVideoDecryptor') as chrome:
        chrome.return_value.decrypt.return_value = MP4
        assert export_private_videos([message], auth(), tmp_path) == {'failed': 1}
    assert message['local_video_url'] is None
    assert not list(tmp_path.iterdir())


def test_worker_size_limit_only_applies_to_fallback(tmp_path):
    source = encrypted_mp4(tmp_path / 'input.mp4')
    with patch('utils.private_videos._WORKER_LIMIT', 1), \
            patch('utils.private_videos._ChromeVideoDecryptor') as chrome:
        decryptor = _FallbackVideoDecryptor(auth())
        assert decryptor.decrypt('1' * 32, source)
        with pytest.raises(ValueError, match='超过'):
            decryptor.decrypt('1' * 32, MP4)
    chrome.assert_not_called()


@pytest.mark.parametrize('stage', ['init', 'decrypt'])
def test_worker_timeout_does_not_interrupt_history(tmp_path, stage):
    first, second = video_message(), video_message()
    second['server_message_id'] = 124
    output = tmp_path / 'chat.json'
    counts = {}
    valid = decrypt_video(encrypted_mp4(tmp_path / 'input.mp4'), '1' * 32)
    with patch.object(DouyinAPI, 'get_private_history', return_value=([first, second], 0)), \
            patch('utils.private_videos._resolve_video_urls', return_value=[(VIDEO_URL, '1' * 32)]), \
            patch('utils.private_videos._download', return_value=MP4), \
            patch('utils.private_videos.decrypt_video', side_effect=[ValueError(), valid]), \
            patch('utils.private_videos._ChromeVideoDecryptor') as chrome:
        target = chrome if stage == 'init' else chrome.return_value.decrypt
        target.side_effect = WebSocketTimeoutException('timeout')
        DouyinAPI.export_private_history(auth(), 'chat', 1, output, download_videos=True, video_counts=counts)
    assert counts == {'failed': 1, 'saved': 1}
    messages = json.loads(output.read_text(encoding='utf-8'))
    assert messages[0]['local_video_url'] is None
    assert messages[1]['local_video_url'] == (tmp_path / 'chat__videos/124_original.mp4').as_uri()


@pytest.mark.parametrize('flags', [[], ['--images'], ['--videos'], ['--images', '--videos']])
def test_cli_selects_media_independently(tmp_path, capsys, flags):
    argv = ['private_history.py', '--conversation-id', 'chat', '--short-id', '1',
            '--output', str(tmp_path / 'chat.json'), *flags]
    page = [{'message_type': 27}, video_message()]
    with patch('sys.argv', argv), patch('private_history.load_env', return_value=auth()), \
            patch.object(DouyinAPI, 'get_private_history', return_value=(page, 0)), \
            patch('dy_apis.douyin_api.export_private_images') as images, \
            patch('dy_apis.douyin_api.export_private_videos') as videos:
        private_history.main()

    log = capsys.readouterr().out
    assert images.called == ('--images' in flags) == ('__images' in log)
    assert videos.called == ('--videos' in flags) == ('__videos' in log)


def test_cli_video_failure_reports_error_after_saving_history(tmp_path, capsys):
    output = tmp_path / 'chat.json'
    argv = ['private_history.py', '--conversation-id', 'chat', '--short-id', '1',
            '--videos', '--output', str(output)]
    with patch('sys.argv', argv), patch('private_history.load_env', return_value=auth()), \
            patch.object(DouyinAPI, 'get_private_history', return_value=([video_message()], 0)), \
            patch('utils.private_videos._resolve_video_urls', return_value=[]), \
            pytest.raises(SystemExit) as error:
        private_history.main()

    assert error.value.code == 1
    assert json.loads(output.read_text(encoding='utf-8'))[0]['local_video_url'] is None
    assert '视频新增 0，已有 0，失败 1' in capsys.readouterr().out


def test_history_trims_only_video_previews_before_dedup(tmp_path):
    output = tmp_path / 'chat.json'
    message = video_message()
    message.pop('server_message_id')
    content = message['content']
    content.update(inline_pic='keep', duration='12', nested={'poster': 'keep', 'inline_sign': 'keep'})
    expected = json.loads(json.dumps(content))
    content.update(inline_sign='old', poster={'origin_url_list': ['old']})
    output.write_text(json.dumps([message]), encoding='utf-8')
    content.update(inline_sign='new', poster={'origin_url_list': ['new']})
    original = json.loads(json.dumps(message))

    with patch.object(DouyinAPI, 'get_private_history', return_value=([message], 0)):
        result, = DouyinAPI.export_private_history(auth(), 'chat', 1, output)

    assert result['content'] == expected
    assert json.loads(output.read_text(encoding='utf-8')) == [result]
    assert message == original


def test_history_export_writes_video_link_to_cumulative_and_recent_files(tmp_path):
    message = video_message()
    message['content'].update(inline_pic='keep', inline_sign='remove', poster={'oid': 'remove'})
    message['timestamp_ms'] = int(time.time() * 1000)
    output = tmp_path / 'chat__1.json'
    recent = recent_output_path(output, 1)
    payload = {'err_no': 0, 'data': {'play_infos': [{
        'original_encrypted_url': {'main_url': VIDEO_URL},
    }]}}
    with patch.object(DouyinAPI, 'get_private_history', return_value=([message], 0)), \
            patch('utils.private_videos.requests.post', return_value=http_response(payload=payload)), \
            patch('utils.private_videos.requests.get', return_value=http_response(data=MP4)), \
            patch('utils.private_videos._FallbackVideoDecryptor', return_value=FakeDecryptor()):
        result = DouyinAPI.export_private_history(
            auth(), 'chat', 1, output, days=1, download_videos=True,
            video_counts={},
        )
    assert result[0]['local_video_url'] == (tmp_path / 'chat__1__videos/123_original.mp4').as_uri()
    assert result[0]['content'] == {'video': video_message()['content']['video'], 'inline_pic': 'keep'}
    assert json.loads(output.read_text(encoding='utf-8')) == result
    assert json.loads(recent.read_text(encoding='utf-8')) == result
