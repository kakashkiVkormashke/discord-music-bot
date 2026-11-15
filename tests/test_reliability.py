import asyncio
import gc
import json
import sys
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import bot
import extractor


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, 'channel_config_candidates', lambda: [tmp_path / 'channels.json'])
    return bot.MusicBot()


def fake_request(query='test', mode='auto'):
    guild = SimpleNamespace(id=1, voice_client=None)
    channel = SimpleNamespace(id=2, guild=guild, send=AsyncMock())
    target = SimpleNamespace(id=3)
    return bot.Request(channel, target, query, query, mode)


def fake_message(client, text, request=None):
    request = request or fake_request(text)
    client.should_handle_channel = lambda channel: True
    voice = Mock(spec=bot.discord.VoiceChannel)
    voice.id = 3
    request.voice_channel = voice
    return SimpleNamespace(
        author=SimpleNamespace(bot=False, voice=SimpleNamespace(channel=voice)),
        guild=request.channel.guild, channel=request.channel, content=text,
    )


async def until(predicate, timeout=1):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.001)


async def shutdown(client):
    client.closing = True
    tasks = []
    for state in client.states.values():
        if state.worker:
            state.worker.cancel()
            tasks.append(state.worker)
    await asyncio.gather(*tasks, return_exceptions=True)
    await client.close()


@pytest.mark.parametrize('text,expected', [
    ('ещё', 'playlist_next'), ('СКИП!', 'skip'), ('стоп', 'stop'),
    ('пауза', 'pause'), ('продолжи', 'resume'), ('очередь', 'queue'),
])
def test_existing_commands(text, expected):
    assert bot.parse(text)[0] == expected


def test_query():
    assert bot.parse('включи Мой трек') == ('play', 'Мой трек')


def test_playlist_batches_keep_order_and_do_not_overfill(client):
    state = bot.GuildState()
    request = fake_request('after')
    state.queue.put(request)
    state.playlist = bot.PlaylistSession('big', [(str(i), str(i)) for i in range(80)])
    count, left = client.enqueue_playlist_batch(state, request.channel, request.voice_channel, front=True)
    assert count == bot.PLAYLIST_BATCH_SIZE
    assert [x.query for x in list(state.queue.items)[:count]] == [str(i) for i in range(count)]
    assert state.queue.items[-1] is request
    assert left == 80 - count
    while not state.queue.full():
        client.enqueue_playlist_batch(state, request.channel, request.voice_channel)
    offset = state.playlist.offset
    assert client.enqueue_playlist_batch(state, request.channel, request.voice_channel)[0] == 0
    assert state.playlist.offset == offset


async def test_queue_capacity_and_wakeup():
    queue = bot.RequestQueue(maxsize=2)
    consumer = asyncio.create_task(queue.get())
    await asyncio.sleep(0)
    queue.put('one')
    assert await consumer == 'one'
    queue.put('two')
    queue.put('three')
    with pytest.raises(asyncio.QueueFull):
        queue.put('four')
    assert await queue.get() == 'two'
    queue.clear()
    queue.put('five')
    assert await queue.get() == 'five'


async def test_hung_search_skip_cancels_and_next_track_works(client):
    first_started = asyncio.Event()
    second_done = asyncio.Event()

    async def play(request, state):
        if request.query == 'hang':
            first_started.set()
            await asyncio.Event().wait()
        second_done.set()

    client.play_request = play
    state = client.state_for(1)
    request = fake_request('hang')
    message = fake_message(client, 'скип', request)
    state.queue.put(request)
    state.queue.put(fake_request('second'))
    await first_started.wait()
    await asyncio.wait_for(client.on_message(message), 0.2)
    await asyncio.wait_for(second_done.wait(), 0.2)
    assert not state.worker.done()
    await shutdown(client)


async def test_stop_clears_pending_requests_and_playlist(client):
    client.play_request = AsyncMock(side_effect=lambda *args: asyncio.sleep(0))
    state = client.state_for(1)
    state.playlist = bot.PlaylistSession('playlist', [('url', 'title')])
    for i in range(10):
        state.queue.put(fake_request(str(i)))
    await client.on_message(fake_message(client, 'стоп'))
    assert state.queue.qsize() == 0
    assert state.playlist is None
    assert not state.stopping
    await shutdown(client)


async def test_extraction_failure_does_not_stop_queue(client):
    calls = []

    async def play(request, state):
        calls.append(request.query)
        if request.query == 'bad':
            raise TimeoutError()

    client.play_request = play
    state = client.state_for(1)
    state.queue.put(fake_request('bad'))
    state.queue.put(fake_request('good'))
    await until(lambda: calls == ['bad', 'good'])
    assert not state.worker.done()
    await shutdown(client)


async def test_enqueue_is_fast_and_does_not_extract_in_message_handler(client):
    client.resolver.resolve = AsyncMock(side_effect=TimeoutError())
    message = fake_message(client, 'https://example.com/playlist')
    await asyncio.wait_for(client.on_message(message), 0.2)
    assert message.channel.send.await_count >= 1
    await shutdown(client)


async def test_lost_audio_callback_returns():
    voice = Mock()
    voice.is_playing.return_value = False
    voice.is_paused.return_value = False
    source = SimpleNamespace(last_frame=time.monotonic())
    done = asyncio.get_running_loop().create_future()
    await asyncio.wait_for(bot.MusicBot.wait_audio(None, voice, source, done, interval=0.001), 0.1)
    assert not done.cancelled()


async def test_stalled_audio_has_deadline():
    voice = Mock()
    voice.is_playing.return_value = True
    voice.is_paused.return_value = False
    source = SimpleNamespace(last_frame=time.monotonic() - 1)
    done = asyncio.get_running_loop().create_future()
    with pytest.raises(TimeoutError):
        await bot.MusicBot.wait_audio(None, voice, source, done, interval=0.001, stall_timeout=0.01)


async def test_timeout_error_from_audio_callback_is_not_swallowed():
    voice = Mock()
    source = SimpleNamespace(last_frame=time.monotonic())
    done = asyncio.get_running_loop().create_future()
    done.set_result(TimeoutError('callback failure'))
    with pytest.raises(TimeoutError, match='callback failure'):
        await bot.MusicBot.wait_audio(None, voice, source, done, interval=0.001)


async def test_no_playing_status_when_ffmpeg_produces_no_frames(client):
    source = SimpleNamespace(frames_read=0, _current_error=None)
    done = asyncio.get_running_loop().create_future()
    done.set_result(None)
    with pytest.raises(bot.MediaError, match='empty_audio'):
        await client.wait_audio_started(source, done)


async def test_startup_reports_audio_source_failure(client):
    error = RuntimeError('ffmpeg failed')
    source = SimpleNamespace(frames_read=0, _current_error=error)
    done = asyncio.get_running_loop().create_future()
    done.set_result(None)
    with pytest.raises(RuntimeError, match='ffmpeg failed'):
        await client.wait_audio_started(source, done)


async def test_wrapper_exposes_ffmpeg_error():
    error = RuntimeError('ffmpeg failed')
    wrapped = bot.ProgressAudio(SimpleNamespace(_current_error=error, cleanup=lambda: None))
    assert wrapped._current_error is error


async def test_pause_does_not_trigger_stall():
    voice = Mock()
    voice.is_playing.return_value = True
    voice.is_paused.return_value = True
    source = SimpleNamespace(last_frame=time.monotonic() - 100)
    done = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(bot.MusicBot.wait_audio(None, voice, source, done, interval=0.001, stall_timeout=0.01))
    await asyncio.sleep(0.03)
    assert not task.done()
    voice.is_paused.return_value = False
    await asyncio.sleep(0.002)
    done.set_result(None)
    await task


async def test_late_callback_after_cancel_does_not_corrupt_next_playback(client, monkeypatch):
    voice = Mock()
    voice.is_connected.return_value = True
    voice.is_playing.return_value = True
    voice.is_paused.return_value = False
    client.ensure_voice = AsyncMock(return_value=voice)
    client.resolver.resolve = AsyncMock(return_value={'kind': 'track', 'url': 'https://example.com/audio', 'title': 'title'})
    sources = []
    callbacks = []
    monkeypatch.setattr(bot.discord, 'FFmpegPCMAudio', lambda *a, **k: sources.append(Mock()) or sources[-1])
    client.wait_audio_started = AsyncMock()
    voice.play.side_effect = lambda source, after: callbacks.append(after)
    request = fake_request()
    state = bot.GuildState()
    first = asyncio.create_task(client.play_request(request, state))
    await until(lambda: len(callbacks) == 1)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    second = asyncio.create_task(client.play_request(request, state))
    await until(lambda: len(callbacks) == 2)
    callbacks[0](None)
    await asyncio.sleep(0.01)
    assert not second.done()
    callbacks[1](None)
    await second
    assert all(source.cleanup.call_count >= 1 for source in sources)


async def test_disconnect_cancels_current_and_clears_queue(client):
    client._connection.user = SimpleNamespace(id=99)
    state = client.state_for(1)
    state.active = asyncio.create_task(asyncio.sleep(100))
    state.queue.put(fake_request())
    channel = SimpleNamespace(guild=SimpleNamespace(id=1))
    await client.on_voice_state_update(SimpleNamespace(id=99),
                                       SimpleNamespace(channel=channel), SimpleNamespace(channel=None))
    await asyncio.sleep(0)
    assert state.queue.qsize() == 0
    assert state.target is None
    await shutdown(client)


async def test_reconnecting_voice_event_does_not_clear_queue(client):
    client._connection.user = SimpleNamespace(id=99)
    state = bot.GuildState(reconnecting=True)
    client.states[1] = state
    state.queue.put(fake_request())
    channel = SimpleNamespace(guild=SimpleNamespace(id=1))
    await client.on_voice_state_update(SimpleNamespace(id=99),
                                       SimpleNamespace(channel=channel), SimpleNamespace(channel=None))
    assert state.queue.qsize() == 1


def test_channel_config_fallback_and_corrupt_file(client, monkeypatch, tmp_path):
    invalid = tmp_path / 'invalid'
    invalid.write_text('not JSON')
    valid = tmp_path / 'fallback' / 'channels.json'
    monkeypatch.setattr(bot, 'channel_config_candidates', lambda: [invalid / 'channels.json', valid])
    client.channels = {123: 456}
    client.save_channels()
    assert client.load_channels() == {123: 456}
    invalid.write_text('[]')
    monkeypatch.setattr(bot, 'channel_config_candidates', lambda: [invalid, valid])
    assert client.load_channels() == {123: 456}


def test_suffix_and_manual_channel(client):
    guild = SimpleNamespace(id=8)
    channel = Mock(spec=bot.discord.TextChannel)
    channel.guild, channel.id, channel.name = guild, 22, 'music_ms'
    assert client.should_handle_channel(channel)
    client.channels[8] = 23
    assert not client.should_handle_channel(channel)
    channel.id = 23
    assert client.should_handle_channel(channel)


async def test_dead_worker_is_restarted(client):
    state = client.state_for(1)
    state.worker.cancel()
    await asyncio.gather(state.worker, return_exceptions=True)
    previous = state.worker
    assert client.state_for(1).worker is not previous
    await shutdown(client)


async def test_many_requests_have_bounded_tasks_and_memory(client):
    count = 0

    async def play(request, state):
        nonlocal count
        count += 1
        if count % 5 == 0:
            raise ValueError('simulated media failure')

    client.play_request = play
    client.say = AsyncMock()  # clear mock call history per batch below
    tracemalloc.start()
    gc.collect()
    before = tracemalloc.get_traced_memory()[0]
    state = client.state_for(1)
    for batch in range(100):
        for i in range(50):
            state.queue.put(fake_request(str(i)))
        await until(lambda: not state.queue.qsize() and state.active is None)
        client.say.reset_mock()
    gc.collect()
    growth = tracemalloc.get_traced_memory()[0] - before
    tracemalloc.stop()
    assert count == 5000
    assert growth < 3_000_000
    assert not state.worker.done()
    await shutdown(client)


async def test_real_subprocess_timeout_is_killed_and_slot_recovers(monkeypatch, tmp_path):
    worker = tmp_path / 'worker.py'
    worker.write_text("import sys,json,time\nr=json.load(sys.stdin)\n"
                      "if r['query']=='hang': time.sleep(100)\n"
                      "print(json.dumps({'kind':'track','url':'ok'}))\n")
    monkeypatch.setattr(bot, 'WORKER_PATH', worker)
    resolver = bot.MediaResolver(timeout=0.2, concurrency=1)
    with pytest.raises(TimeoutError):
        await resolver.resolve('hang')
    assert not resolver.processes
    resolver.timeout = 2
    assert (await resolver.resolve('good'))['url'] == 'ok'


async def test_real_subprocess_cancellation_is_killed(monkeypatch, tmp_path):
    worker = tmp_path / 'worker.py'
    worker.write_text("import time\ntime.sleep(100)\n")
    monkeypatch.setattr(bot, 'WORKER_PATH', worker)
    resolver = bot.MediaResolver(timeout=10)
    task = asyncio.create_task(resolver.resolve('hang'))
    await until(lambda: bool(resolver.processes))
    process = next(iter(resolver.processes))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert process.returncode is not None
    assert not resolver.processes


async def test_real_resolver_passes_safe_error_category(monkeypatch, tmp_path):
    worker = tmp_path / 'worker.py'
    worker.write_text("print('{\"kind\":\"error\",\"code\":\"authentication_required\"}')")
    monkeypatch.setattr(bot, 'WORKER_PATH', worker)
    resolver = bot.MediaResolver(timeout=2)
    with pytest.raises(bot.MediaError, match='authentication_required'):
        await resolver.resolve('private')
    assert not resolver.processes


async def test_close_terminates_a_real_active_extractor(client, monkeypatch, tmp_path):
    worker = tmp_path / 'worker.py'
    worker.write_text("import time\ntime.sleep(100)\n")
    monkeypatch.setattr(bot, 'WORKER_PATH', worker)
    state = client.state_for(1)
    state.queue.put(fake_request())
    await until(lambda: bool(client.resolver.processes))
    process = next(iter(client.resolver.processes))
    await asyncio.wait_for(client.close(), 2)
    assert process.returncode is not None
    assert state.worker.done()
    assert not client.resolver.processes


async def test_two_guilds_are_independent(client):
    hang = asyncio.Event()
    done = asyncio.Event()

    async def play(request, state):
        if request.query == 'hang':
            await hang.wait()
        else:
            done.set()

    client.play_request = play
    client.state_for(1).queue.put(fake_request('hang'))
    client.state_for(2).queue.put(fake_request('working'))
    await asyncio.wait_for(done.wait(), 0.1)
    await shutdown(client)


async def test_cancel_waiting_for_slot_does_not_kill_another_search(monkeypatch, tmp_path):
    worker = tmp_path / 'worker.py'
    worker.write_text("import time\ntime.sleep(100)\n")
    monkeypatch.setattr(bot, 'WORKER_PATH', worker)
    resolver = bot.MediaResolver(timeout=10, concurrency=1)
    first = asyncio.create_task(resolver.resolve('first'))
    await until(lambda: bool(resolver.processes))
    process = next(iter(resolver.processes))
    second = asyncio.create_task(resolver.resolve('second'))
    await asyncio.sleep(0.01)
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)
    assert process.returncode is None
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert not resolver.processes


async def test_voice_handshake_failure_cleans_registered_client(client):
    request = fake_request()
    voice = Mock()
    voice.disconnect = AsyncMock()
    voice.is_connected.return_value = False

    async def connect(**kwargs):
        request.channel.guild.voice_client = voice
        raise TimeoutError('simulated handshake timeout')

    request.voice_channel.connect = connect
    state = bot.GuildState()
    with pytest.raises(TimeoutError):
        await client.ensure_voice(request, state)
    voice.disconnect.assert_awaited_once_with(force=True)
    assert not state.reconnecting


def test_normal_url_is_resolved_only_once(monkeypatch):
    ydl = Mock()
    ydl.__enter__ = Mock(return_value=ydl)
    ydl.__exit__ = Mock(return_value=False)
    ydl.extract_info.return_value = {'url': 'https://cdn.example/audio', 'title': 'test'}
    monkeypatch.setattr(extractor.yt_dlp, 'YoutubeDL', Mock(return_value=ydl))
    assert extractor.resolve('https://youtube.com/watch?v=abc')['kind'] == 'track'
    assert ydl.extract_info.call_count == 1


def test_playlist_preserves_repeats_and_uses_track_urls(monkeypatch):
    ydl = Mock()
    ydl.__enter__ = Mock(return_value=ydl)
    ydl.__exit__ = Mock(return_value=False)
    ydl.extract_info.return_value = {'title': 'mix', 'entries': [
        {'id': 'abc', 'ie_key': 'Youtube', 'title': 'first'},
        None, {'id': 'abc', 'ie_key': 'Youtube', 'title': 'repeat'},
        {'url': 'https://example.com/song', 'title': 'third'}]}
    monkeypatch.setattr(extractor.yt_dlp, 'YoutubeDL', Mock(return_value=ydl))
    result = extractor.resolve('https://youtube.com/playlist?list=test')
    assert result['kind'] == 'playlist'
    assert len(result['items']) == 3
    assert result['items'][0][0] == result['items'][1][0] == 'https://www.youtube.com/watch?v=abc'
