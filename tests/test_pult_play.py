"""Offline acceptance of the separately staged, human-attributed Pult PLAY."""
import asyncio
from hashlib import sha256
import json

import discord
import pytest

import bot
import dj
import pult
from test_pult_skip import GUILD, LISTENER, make_harness


pytestmark = pytest.mark.asyncio
TITLE = '  поставь Лунныи\u0306 Ёж — эхо  '


def play_frame(h, title=TITLE, *, nonce=None):
    msg = h.frame('play', nonce=nonce)
    payload = json.loads(msg.embeds[0].footer.text.split(' ', 1)[1])
    payload['query_sha256'] = sha256(title.encode('utf-8')).hexdigest()
    msg.content = title
    msg.embeds = [discord.Embed().set_footer(text='DS_PULT_V1 ' + json.dumps(payload))]
    return msg


async def run_one_player_item(h):
    player = asyncio.create_task(h.app.player(GUILD, h.state))
    try:
        await asyncio.wait_for(h.state.queue.join(), 2)
    finally:
        player.cancel()
        await asyncio.gather(player, return_exceptions=True)


@pytest.mark.parametrize('mode', ['idle', 'manual-track', 'station'])
async def test_consented_play_keeps_exact_title_human_and_normal_ack(make_harness, monkeypatch, mode):
    h = await make_harness(humans=2)
    if mode == 'idle':
        h.voice.is_playing.return_value = False
        h.voice.source = None
    else:
        h.state.queue.put_nowait((h.channel, 'previous', 'previous'))
    if mode == 'station':
        h.state.radio.enabled = h.state.radio.playing_station = True
        h.state.radio.station = 'fixture station'
    def no_parser(_):
        pytest.fail('A relay title is a typed query, not an ordinary command to parse')
    monkeypatch.setattr(bot, 'parse', no_parser)
    msg = play_frame(h)
    await h.app.on_message(msg)
    items = list(h.state.queue._queue)
    assert [item[1] for item in items] == ([] if mode == 'idle' else ['previous']) + [TITLE]
    assert items[-1][0] is h.channel and items[-1][2] == TITLE
    h.channel.send.assert_awaited_once_with('Добавлено: ' + discord.utils.escape_markdown(TITLE))
    assert h.voice.stop.call_count == int(mode == 'station')
    h.voice.disconnect.assert_not_awaited()
    assert h.state.manual_pending == 0
    if mode == 'station':
        assert h.state.radio.enabled and h.state.radio.station == 'fixture station'
    assert {call.args[0] for call in h.guild.fetch_member.await_args_list} == set(h.fresh)
    assert await h.app.dj_db('queries', GUILD, LISTENER) == [TITLE]
    assert await h.app.dj_db('queries', GUILD, pult.BOT_ID) == []
    db = h.app.dj_store.db
    assert tuple(db.execute('SELECT guild, message, user, query FROM requests').fetchone()) == (GUILD, msg.id, LISTENER, TITLE)
    assert db.execute('SELECT COUNT(*) FROM votes').fetchone()[0] == 0



@pytest.mark.parametrize('characters,accepted', [(120, True), (121, False)])
async def test_play_title_length_ceiling(make_harness, characters, accepted):
    h = await make_harness()
    title = 'Я' * characters
    await h.app.on_message(play_frame(h, title))
    assert [item[1] for item in h.state.queue._queue] == ([title] if accepted else [])
    assert await h.app.dj_db('queries', GUILD, LISTENER) == ([title] if accepted else [])
    h.voice.stop.assert_not_called()

@pytest.mark.parametrize('denial', ['role', 'voice-view', 'voice-connect', 'text-view', 'text-send', 'full'])
async def test_denied_or_full_play_is_not_queued_recorded_or_a_radio_stop(make_harness, denial):
    h = await make_harness(humans=2)
    h.state.radio.enabled = h.state.radio.playing_station = True
    h.state.radio.station = 'fixture station'
    if denial == 'role':
        other = h.fresh[h.people[1].id]
        other.roles = []
        other._roles = discord.utils.SnowflakeList([])
    elif denial == 'full':
        for i in range(h.state.queue.maxsize):
            h.state.queue.put_nowait((h.channel, f'old {i}', f'old {i}'))
    else:
        actor = h.fresh[LISTENER]
        perms = actor.fixture_text_perms if denial.startswith('text-') else actor.fixture_perms
        key = {'voice-view':'view_channel','voice-connect':'connect','text-view':'view_channel','text-send':'send_messages'}[denial]
        setattr(perms, key, False)
    before = list(h.state.queue._queue)
    await h.app.on_message(play_frame(h))
    h.untouched()
    assert list(h.state.queue._queue) == before
    assert h.state.radio.playing_station and h.state.radio.station == 'fixture station'
    assert await h.app.dj_db('queries', GUILD, LISTENER) == []
    assert h.app.dj_store.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0] == 0
    assert not any(TITLE in str(call.args) for call in h.channel.send.await_args_list)


@pytest.mark.parametrize('change', ['role-removed', 'same-name-new-role', 'reconnect'])
async def test_play_rechecks_scope_after_async_lookup_without_yielding_station(make_harness, change):
    h = await make_harness()
    h.state.radio.enabled = h.state.radio.playing_station = True
    h.state.radio.station = 'fixture station'
    started, release = asyncio.Event(), asyncio.Event()

    async def deferred(uid):
        started.set()
        await release.wait()
        return h.fresh[uid]

    h.guild.fetch_member.side_effect = deferred
    pending = asyncio.create_task(h.app.on_message(play_frame(h)))
    try:
        await asyncio.wait_for(started.wait(), 1)
        if change == 'role-removed':
            h.roles.clear()
        elif change == 'same-name-new-role':
            h.roles[:] = [h.make_role(h.role.id + 19)]
        else:
            h.app.dispatch('disconnect')
            h.app.dispatch('connect')
            h.app.dispatch('ready')
    finally:
        release.set()
        await asyncio.wait_for(pending, 1)
    h.untouched()
    assert h.state.queue.empty() and h.state.radio.playing_station
    h.channel.send.assert_not_awaited()
    assert await h.app.dj_db('queries', GUILD, LISTENER) == []


async def test_same_play_nonce_does_not_duplicate_request_after_database_reopen(make_harness):
    nonce = 'ab' * 12
    first = await make_harness(db='same-play')
    await first.app.on_message(play_frame(first, nonce=nonce))
    assert first.state.queue.qsize() == 1
    assert await first.app.dj_db('queries', GUILD, LISTENER) == [TITLE]
    await first.app.close()

    second = await make_harness(db='same-play')
    await second.app.on_message(play_frame(second, nonce=nonce))
    assert second.state.queue.empty()
    second.channel.send.assert_not_awaited()
    assert await second.app.dj_db('queries', GUILD, LISTENER) == [TITLE]


@pytest.mark.parametrize('enabled', ['0', '1'])
async def test_text_and_relay_stay_in_order_while_relay_next_does_nothing(make_harness, enabled):
    h = await make_harness(enabled=enabled)
    h.state.playlist = bot.PlaylistSession('fixture list', [('tail', 'tail')])
    await h.app.on_message(h.text('поставь Кино'))
    await h.app.on_message(play_frame(h))
    await h.app.on_message(h.frame('playlist_next'))
    assert h.state.playlist.offset == 0
    await h.app.on_message(h.text('дальше'))
    expected = ['Кино'] + ([TITLE] if enabled == '1' else []) + ['tail']
    assert [item[1] for item in h.state.queue._queue] == expected
    assert h.state.playlist.offset == 1
    h.voice.stop.assert_not_called()



@pytest.mark.parametrize('relay_first', [False, True])
async def test_mixed_requests_queue_in_acceptance_order_and_station_yields_once(make_harness, relay_first):
    h = await make_harness()
    h.state.radio.enabled = h.state.radio.playing_station = True
    h.state.radio.station = 'fixture station'

    def stop_player():
        # discord.py stop() clears its player/source synchronously; the old
        # station flag may survive until our synthetic callback is run.
        h.voice.is_playing.return_value = False
        h.voice.source = None

    h.voice.stop.side_effect = stop_player
    if relay_first:
        await h.app.on_message(play_frame(h))
        await h.app.on_message(h.text('поставь Кино'))
        expected = [TITLE, 'Кино']
    else:
        started, release = asyncio.Event(), asyncio.Event()

        async def deferred(uid):
            started.set()
            await release.wait()
            return h.fresh[uid]

        h.guild.fetch_member.side_effect = deferred
        pending = asyncio.create_task(h.app.on_message(play_frame(h)))
        try:
            await asyncio.wait_for(started.wait(), 1)
            assert h.state.queue.empty() and h.state.manual_pending == 0
            h.voice.stop.assert_not_called()
            await asyncio.wait_for(h.app.on_message(h.text('поставь Кино')), 1)
            assert [item[1] for item in h.state.queue._queue] == ['Кино']
        finally:
            release.set()
            await asyncio.wait_for(pending, 2)
        expected = ['Кино', TITLE]
    assert [item[1] for item in h.state.queue._queue] == expected
    assert sorted(await h.app.dj_db('queries', GUILD, LISTENER)) == sorted(expected)
    h.voice.stop.assert_called_once_with()
    assert h.state.radio.enabled and h.state.radio.station == 'fixture station'
    assert h.state.manual_pending == 0

def noisy_ytdlp(probes, required_prefix):
    class Provider:
        def __init__(self, options):
            self.logger = options.get('logger')

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, query, *, download):
            probes.append((query, self.logger is not None, download))
            assert query.startswith(required_prefix)
            if self.logger:
                self.logger.debug('debug: ' + TITLE)
                self.logger.warning('warning: ' + TITLE)
                self.logger.error('error: ' + TITLE)
            raise RuntimeError('raw provider exception: ' + TITLE)

    return Provider


async def test_direct_provider_and_player_do_not_log_the_relay_title(make_harness, monkeypatch, caplog):
    h = await make_harness()
    await h.app.on_message(play_frame(h))
    probes = []
    caplog.set_level('INFO')
    monkeypatch.setattr(bot.yt_dlp, 'YoutubeDL', noisy_ytdlp(probes, 'ytsearch1:'))
    await run_one_player_item(h)
    assert probes == [('ytsearch1:' + TITLE, True, False)]
    assert TITLE.strip() not in caplog.text
    assert 'RuntimeError' in caplog.text
    h.voice.play.assert_not_called()


async def test_ffmpeg_stderr_and_late_audio_callback_do_not_log_the_relay_title(make_harness, monkeypatch, caplog):
    h = await make_harness()
    await h.app.on_message(play_frame(h))
    caplog.set_level('INFO')
    opened = []

    def fake_open(self, url, *, stderr, **kwargs):
        self._process = type('Process', (), {'pid': 18, 'poll': lambda self: 1})()
        opened.append(url)
        if hasattr(stderr, 'write'):
            stderr.write(('raw ffmpeg diagnostic: ' + TITLE).encode('utf-8'))
            stderr.flush()

    monkeypatch.setattr(discord.FFmpegPCMAudio, '__init__', fake_open)
    monkeypatch.setattr(discord.FFmpegPCMAudio, 'cleanup', lambda self: None)
    monkeypatch.setattr(bot, 'extract', lambda query: {
        'id': 'fixture', 'url': 'https://media.example/fixture', 'title': TITLE,
        'duration': 1, 'format_id': 'fixture', 'protocol': 'https',
    })

    def done(source, *, after):
        source.cleanup()
        after(RuntimeError('raw audio callback: ' + TITLE))

    h.voice.play.side_effect = done
    await run_one_player_item(h)
    assert opened == ['https://media.example/fixture'] and h.voice.play.call_count == 1
    assert TITLE.strip() not in caplog.text
    assert 'audio_error' in caplog.text and 'audio_closed' in caplog.text


async def test_history_search_and_background_provider_exception_hide_relay_title(make_harness, monkeypatch, caplog):
    h = await make_harness()
    await h.app.on_message(play_frame(h))
    assert h.state.queue.get_nowait()[1] == TITLE
    h.state.queue.task_done()
    assert await h.app.dj_db('queries', GUILD, LISTENER) == [TITLE]
    h.state.radio.enabled = True
    h.state.radio.channel = h.channel
    probes = []
    caplog.set_level('INFO')
    monkeypatch.setattr(dj.yt_dlp, 'YoutubeDL', noisy_ytdlp(probes, 'ytsearch10:'))
    h.app.dj_prefetch(GUILD, h.state)
    task = h.state.radio.preparing
    assert task is not None
    await asyncio.wait_for(task, 2)
    await asyncio.sleep(0)
    assert probes and all(TITLE in query and logged and not download for query, logged, download in probes)
    assert TITLE.strip() not in caplog.text
    assert 'RuntimeError' in caplog.text
