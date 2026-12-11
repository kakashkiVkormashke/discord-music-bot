import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
import bot

COOKIE_TEXT = ('# Netscape HTTP Cookie File\n'
               '.youtube.com\tTRUE\t/\tTRUE\t2000000000\tLOGIN_INFO\ttest-cookie-do-not-use\n')


@pytest.fixture
def cookies(monkeypatch, tmp_path):
    bot.cleanup_youtube_cookies()
    path = tmp_path / 'youtube-cookies.txt'
    path.write_text(COOKIE_TEXT, encoding='utf-8')
    monkeypatch.setenv('YTDLP_COOKIES_FILE', str(path))
    yield path
    bot.cleanup_youtube_cookies()


def test_no_cookies_by_default(monkeypatch):
    monkeypatch.delenv('YTDLP_COOKIES_FILE', raising=False)
    assert 'cookiefile' not in bot.ydl_options()


def test_read_only_upload_is_copied_to_private_writable_runtime_file(cookies):
    cookies.chmod(stat.S_IREAD)
    try:
        path = Path(bot.youtube_cookiefile())
        assert path != cookies
        assert path.read_text(encoding='utf-8') == COOKIE_TEXT
        assert bot.ydl_options()['cookiefile'] == str(path)
        path.write_text(COOKIE_TEXT + '# updated by yt-dlp\n', encoding='utf-8')
        assert cookies.read_text(encoding='utf-8') == COOKIE_TEXT
        if os.name == 'posix':
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        cookies.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_runtime_cookie_updates_are_kept_until_source_changes(cookies):
    old = Path(bot.youtube_cookiefile())
    old.write_text(COOKIE_TEXT + '# rotated\n', encoding='utf-8')
    assert bot.youtube_cookiefile() == str(old)
    cookies.write_text(COOKIE_TEXT + '# new export\n', encoding='utf-8')
    new = Path(bot.youtube_cookiefile())
    assert new != old
    assert not old.exists()
    assert '# new export' in new.read_text(encoding='utf-8')


def test_cleanup_removes_temporary_secret_copy(cookies):
    path = Path(bot.youtube_cookiefile())
    bot.cleanup_youtube_cookies()
    assert not path.exists()
    assert cookies.exists()


def test_missing_file_has_clear_error_without_secret(monkeypatch, tmp_path):
    monkeypatch.setenv('YTDLP_COOKIES_FILE', str(tmp_path / 'missing'))
    with pytest.raises(bot.UserMediaError, match='YTDLP_COOKIES_FILE'):
        bot.ydl_options()


@pytest.mark.parametrize('content', [
    'not a cookie file', '# Netscape HTTP Cookie File\n',
    '# Netscape HTTP Cookie File\nsecret=do-not-log-this',
])
def test_invalid_cookie_format_rejected_without_printing_content(cookies, content):
    cookies.write_text(content, encoding='utf-8')
    with pytest.raises(bot.UserMediaError) as caught:
        bot.ydl_options()
    assert 'secret=' not in str(caught.value)
    assert 'do-not-log-this' not in str(caught.value)


def test_cookie_users_are_serialized_across_guilds(cookies, monkeypatch):
    active = 0
    maximum = 0
    counter_lock = threading.Lock()

    class FakeYDL:
        def __init__(self, options):
            assert options['cookiefile'] != str(cookies)

        def __enter__(self):
            nonlocal active, maximum
            with counter_lock:
                active += 1
                maximum = max(maximum, active)
            return self

        def extract_info(self, target, download=False):
            time.sleep(0.03)
            return {'url': 'https://cdn.example/audio', 'title': 'track'}

        def __exit__(self, *args):
            nonlocal active
            with counter_lock:
                active -= 1

    monkeypatch.setattr(bot.yt_dlp, 'YoutubeDL', FakeYDL)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(bot.extract_target, ['one', 'two']))
    assert len(results) == 2
    assert maximum == 1


def test_cookie_parser_errors_do_not_expose_secret_rows(cookies, capsys):
    cookies.write_text(COOKIE_TEXT.replace('2000000000', 'invalid_expiry'), encoding='utf-8')
    with pytest.raises(bot.UserMediaError):
        bot.youtube_cookiefile()
    captured = capsys.readouterr()
    assert 'test-cookie-do-not-use' not in captured.err
    assert 'test-cookie-do-not-use' not in captured.out


def test_windows_cookie_export_is_normalized_to_linux(cookies):
    cookies.write_bytes(b'\xef\xbb\xbf' + COOKIE_TEXT.replace('\n', '\r\n').encode('utf-8'))
    path = Path(bot.youtube_cookiefile())
    assert path.read_bytes() == COOKIE_TEXT.encode('utf-8')


def test_missing_temp_directory_has_clear_cookie_error(cookies, monkeypatch):
    def unavailable(**kwargs):
        raise OSError('not writable')
    monkeypatch.setattr(bot.tempfile, 'mkstemp', unavailable)
    with pytest.raises(bot.UserMediaError, match='рабочую копию'):
        bot.youtube_cookiefile()
