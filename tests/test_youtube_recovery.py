import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import bot


def test_tested_dependency_versions():
    assert bot.discord.__version__ == '2.7.1'
    assert bot.DAVEY_VERSION == '0.1.6'
    assert bot.yt_dlp.version.__version__ == '2026.12.06'
    assert bot.EJS_VERSION == '0.9.0'


@pytest.mark.parametrize('url', [
    'https://www.youtube.com/watch?v=QAGk0dmQGIY',
    'https://youtu.be/QAGk0dmQGIY?si=example',
    'https://m.youtube.com/shorts/abcdefghijk',
    'https://music.youtube.com/watch?v=abcdefghijk',
    'https://youtube.com/live/abcdefghijk',
])
def test_single_videos_do_not_trigger_duplicate_extraction(url):
    assert not bot.should_probe_playlist(url)


@pytest.mark.parametrize('url', [
    'https://youtube.com/playlist?list=PLabc',
    'https://www.youtube.com/watch?v=abcdefghijk&list=PLabc',
    'https://youtu.be/abcdefghijk?list=PLabc',
    'https://soundcloud.com/artist/sets/playlist',
    'https://vk.com/music/playlist/123',
    'https://youtube.com/@Artist/videos',
])
def test_playlist_urls_keep_existing_behavior(url):
    assert bot.should_probe_playlist(url)


def test_search_text_does_not_trigger_a_playlist_probe():
    assert not bot.should_probe_playlist('песня аркадия паровозова')


async def test_single_video_is_queued_without_network_probe(monkeypatch):
    monkeypatch.setattr(bot.MusicBot, 'load_channels', lambda self: {})
    playlist_probe = Mock(side_effect=AssertionError('unexpected playlist probe'))
    monkeypatch.setattr(bot, 'extract_playlist', playlist_probe)
    client = bot.MusicBot()
    state = bot.GuildState()
    voice = Mock()
    target = Mock(spec=bot.discord.VoiceChannel)
    voice.channel = target
    voice.is_connected.return_value = True
    guild = SimpleNamespace(id=1, voice_client=voice)
    channel = SimpleNamespace(id=2, guild=guild)
    message = SimpleNamespace(
        author=SimpleNamespace(bot=False, voice=SimpleNamespace(channel=target)),
        guild=guild, channel=channel, content='https://youtube.com/watch?v=QAGk0dmQGIY')
    client.state_for = lambda guild_id: state
    client.should_handle_channel = lambda channel: True
    client.say = AsyncMock()
    try:
        await client.on_message(message)
        assert state.queue.qsize() == 1
        assert state.queue.get_nowait()[1] == message.content
        playlist_probe.assert_not_called()
    finally:
        await client.close()
