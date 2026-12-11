from unittest.mock import Mock

import pytest
import bot


def unavailable(video='aaaaaaaaaaa', reason='Sign in to confirm your age'):
    return bot.yt_dlp.utils.DownloadError(f'ERROR: [youtube] {video}: {reason}')


def candidate(video):
    return {'id': video, 'url': 'https://www.youtube.com/watch?v=' + video, 'title': video}


def test_successful_search_keeps_one_fast_request(monkeypatch):
    result = {'title': 'track', 'url': 'https://cdn.example/track'}
    extract = Mock(return_value=result)
    alternatives = Mock()
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', alternatives)
    assert bot.extract('song name') is result
    extract.assert_called_once_with('ytsearch1:song name')
    alternatives.assert_not_called()


def test_search_skips_age_restricted_first_video(monkeypatch):
    result = {'title': 'available version', 'url': 'https://cdn.example/track'}
    extract = Mock(side_effect=[unavailable(), result])
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', lambda query: [
        candidate('aaaaaaaaaaa'), candidate('bbbbbbbbbbb'), candidate('ccccccccccc')])
    assert bot.extract('song') is result
    assert [call.args[0] for call in extract.call_args_list] == [
        'ytsearch1:song', 'https://www.youtube.com/watch?v=bbbbbbbbbbb']


def test_only_two_alternatives_are_attempted(monkeypatch):
    extract = Mock(side_effect=[
        unavailable(), unavailable('bbbbbbbbbbb'), unavailable('ccccccccccc')])
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', lambda query: [
        candidate('aaaaaaaaaaa'), candidate('bbbbbbbbbbb'), candidate('ccccccccccc')])
    with pytest.raises(bot.UserMediaError, match='Первые результаты'):
        bot.extract('song')
    assert extract.call_count == 3


def test_unavailable_second_result_uses_third(monkeypatch):
    result = {'title': 'third', 'url': 'https://cdn.example/track'}
    extract = Mock(side_effect=[unavailable(), unavailable('bbbbbbbbbbb'), result])
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', lambda query: [
        candidate('aaaaaaaaaaa'), candidate('bbbbbbbbbbb'), candidate('ccccccccccc')])
    assert bot.extract('song') is result
    assert extract.call_count == 3


def test_direct_age_restricted_url_reports_login_requirement(monkeypatch):
    extract = Mock(side_effect=unavailable())
    alternatives = Mock()
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', alternatives)
    with pytest.raises(bot.UserMediaError, match='подтверждённым возрастом'):
        bot.extract('https://youtube.com/watch?v=aaaaaaaaaaa')
    assert extract.call_count == 1
    alternatives.assert_not_called()


def test_bot_challenge_does_not_trigger_extra_requests(monkeypatch):
    error = bot.yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")
    extract = Mock(side_effect=error)
    alternatives = Mock()
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', alternatives)
    with pytest.raises(bot.yt_dlp.utils.DownloadError):
        bot.extract('song')
    alternatives.assert_not_called()


def test_network_error_does_not_trigger_search_fallback(monkeypatch):
    extract = Mock(side_effect=bot.yt_dlp.utils.DownloadError('HTTP Error 429: Too Many Requests'))
    alternatives = Mock()
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', alternatives)
    with pytest.raises(bot.yt_dlp.utils.DownloadError):
        bot.extract('song')
    alternatives.assert_not_called()


def test_global_error_while_trying_alternative_stops_fallback(monkeypatch):
    extract = Mock(side_effect=[unavailable(), bot.yt_dlp.utils.DownloadError('HTTP Error 403')])
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', lambda query: [
        candidate('aaaaaaaaaaa'), candidate('bbbbbbbbbbb'), candidate('ccccccccccc')])
    with pytest.raises(bot.yt_dlp.utils.DownloadError, match='403'):
        bot.extract('song')
    assert extract.call_count == 2


def test_missing_video_id_in_error_still_tries_later_urls(monkeypatch):
    result = {'title': 'available', 'url': 'https://cdn.example/track'}
    extract = Mock(side_effect=[
        bot.yt_dlp.utils.DownloadError('This video is not available'), result])
    monkeypatch.setattr(bot, 'extract_target', extract)
    monkeypatch.setattr(bot, 'search_alternatives', lambda query: [
        {'url': 'https://youtube.com/watch?v=aaaaaaaaaaa'},
        {'url': 'https://youtube.com/watch?v=bbbbbbbbbbb'}])
    assert bot.extract('song') is result
    assert extract.call_count == 2
