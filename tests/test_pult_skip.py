"""Offline acceptance of Muzon's skip-only Discord relay."""
import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
import pytest_asyncio

import bot
import dj
import pult


pytestmark = pytest.mark.asyncio
GUILD, VOICE, ROLE, LISTENER, MUZON = 701, 702, 703, 704, 705
ROLE_NAME = 'Чупеп'
ENV = ('PULT_ENABLED', 'PULT_GUILD_ID', 'PULT_VOICE_CHANNEL_IDS', 'PULT_CONSENT_ROLE_ID', 'PULT_FOLLOW_MUZON')


class Harness:
    def __init__(self, app, humans):
        self.app = app
        self.guild = Mock(spec=discord.Guild)
        self.guild.id, self.guild.unavailable = GUILD, False
        self.room = object.__new__(discord.VoiceChannel)
        self.room.id, self.room.name, self.room.guild = VOICE, 'fixture', self.guild
        self.room._state = app._connection
        self.role = self.make_role(ROLE)
        self.roles = [self.role]
        self.guild.roles = self.roles
        self.guild.get_role.side_effect = lambda rid: next((r for r in self.roles if r.id == rid), None)
        self.author = self.member(pult.BOT_ID, bot=True)
        self.muzon = self.guild.me = self.member(MUZON, bot=True)
        self.people = [self.member(LISTENER + 1000 * n) for n in range(humans)]
        self.members = {m.id: m for m in (self.author, self.muzon, *self.people)}
        self.fresh = {m.id: self.member(m.id) for m in self.people}
        self.actor = self.people[0]
        self.guild._voice_states = {uid: m.voice for uid, m in self.members.items()}
        self.guild.get_member.side_effect = self.members.get
        self.guild.fetch_member = AsyncMock(side_effect=self.fresh.__getitem__)
        self.voice = Mock(spec=discord.VoiceClient)
        self.voice.channel = self.room
        self.voice.is_connected.return_value = True
        self.voice.is_playing.return_value = True
        self.voice.is_paused.return_value = False
        self.voice.source = Mock()
        self.voice.stop = Mock()
        self.voice.disconnect = AsyncMock()
        self.guild.voice_client = self.voice
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild = pult.CHANNEL_ID, self.guild
        self.channel.name, self.channel.type = 'fixture-requests', discord.ChannelType.text
        self.channel.send = AsyncMock()
        self.channel.permissions_for.side_effect = lambda member: member.fixture_text_perms
        self.guild.get_channel.side_effect = {self.room.id: self.room, self.channel.id: self.channel}.get
        self.app._connection._guilds[GUILD] = self.guild
        self.app._connection.user = self.muzon
        self.app.channels[GUILD] = self.channel.id
        self.state = self.app.states[GUILD] = bot.GuildState(voice=self.voice)
        self.serial = 0

    def make_role(self, rid, *, name=ROLE_NAME, managed=False):
        return discord.Role(
            guild=self.guild, state=self.app._connection,
            data={'id': str(rid), 'name': name, 'permissions': '0', 'position': 1,
                  'color': 0, 'hoist': False, 'mentionable': False, 'managed': managed},
        )

    def member(self, uid, *, bot=False):
        member = Mock(spec=discord.Member)
        member.id, member.bot, member.guild = uid, bot, self.guild
        member.voice = discord.VoiceState(data={}, channel=self.room)
        member.roles = [] if bot else [self.role]
        member._roles = discord.utils.SnowflakeList(role.id for role in member.roles)
        member.fixture_perms = discord.Permissions(view_channel=True, connect=True)
        member.fixture_text_perms = discord.Permissions(view_channel=True, send_messages=True)
        return member

    def frame(self, action='skip', *, nonce=None, age=0):
        self.serial += 1
        created = datetime.now(timezone.utc) - timedelta(seconds=age)
        content = {'skip': 'скип', 'playlist_next': 'дальше', 'play': 'Лунный Ёж'}[action]
        data = dict(command=action, guild_id=str(GUILD), voice_channel_id=str(VOICE),
                    user_id=str(LISTENER), ts=int(created.timestamp()),
                    nonce=nonce or f'{self.serial:024x}')
        if action == 'play':
            data['query_sha256'] = sha256(content.encode('utf-8')).hexdigest()
        embed = discord.Embed().set_footer(text='DS_PULT_V1 ' + json.dumps(data))
        return SimpleNamespace(
            id=800 + self.serial, content=content, embeds=[embed], author=self.author,
            created_at=created, channel=self.channel, guild=self.guild, webhook_id=None,
        )

    def text(self, content, *, author=None):
        self.serial += 1
        return SimpleNamespace(id=900 + self.serial, content=content, author=author or self.actor,
                               guild=self.guild, channel=self.channel, embeds=[], webhook_id=None)

    def untouched(self):
        self.voice.stop.assert_not_called()
        self.voice.disconnect.assert_not_awaited()
        assert self.state.generation == 0 and self.state.manual_pending == 0


@pytest_asyncio.fixture
async def make_harness(monkeypatch, tmp_path):
    apps = []
    monkeypatch.setattr(bot.MusicBot, 'load_channels', lambda self: {})
    monkeypatch.setattr(discord.VoiceChannel, 'permissions_for', lambda room, member: member.fixture_perms)

    async def create(*, enabled='1', humans=1, config=None, db='relay'):
        for name in ENV:
            monkeypatch.delenv(name, raising=False)
        settings = {'PULT_GUILD_ID': str(GUILD), 'PULT_VOICE_CHANNEL_IDS': str(VOICE),
                    'PULT_CONSENT_ROLE_ID': str(ROLE)}
        if enabled is not None:
            settings['PULT_ENABLED'] = enabled
        settings.update(config or {})
        for key, value in settings.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(dj, 'DJ_DATA_PATH', tmp_path / (db + '.sqlite3'))
        app = bot.MusicBot()
        apps.append(app)
        await app._async_setup_hook()
        app._ready.set()
        app.on_connect = AsyncMock()
        app.on_ready = AsyncMock()
        app.on_disconnect = AsyncMock()
        app.on_resumed = AsyncMock()
        app.http.request = AsyncMock(side_effect=AssertionError('offline fixture forbids Discord HTTP'))
        h = Harness(app, humans)
        app.dispatch('connect')
        app.dispatch('ready')
        await asyncio.sleep(0)
        return h

    yield create
    for app in reversed(apps):
        app.http.request.assert_not_awaited()
        await app.close()


async def test_consented_skip_uses_original_transport_and_keeps_music_state(make_harness):
    h = await make_harness(humans=2)
    h.state.current = 'fixture playing'
    h.state.radio.enabled = h.state.radio.playing_station = True
    h.state.radio.station = 'fixture station'
    h.state.playlist = bot.PlaylistSession('fixture list', [('q', 'title')])
    h.state.queue.put_nowait((h.channel, 'already queued', 'already queued'))
    await h.app.on_message(h.frame())
    h.voice.stop.assert_called_once_with()
    h.voice.disconnect.assert_not_awaited()
    assert h.state.generation == 1 and h.state.manual_pending == 0
    assert h.state.current == 'fixture playing'
    assert h.state.radio.enabled and h.state.radio.playing_station and h.state.radio.station == 'fixture station'
    assert h.state.playlist.offset == 0 and h.state.queue.get_nowait()[1] == 'already queued'
    assert {call.args[0] for call in h.guild.fetch_member.await_args_list} == set(h.fresh)
    assert await h.app.dj_db('queries', GUILD) == []


@pytest.mark.parametrize('cfg', [
    {'enabled': None}, {'enabled': '0'}, {'config': {'PULT_GUILD_ID': f'{GUILD},{GUILD+9}'}},
    {'config': {'PULT_GUILD_ID': str(GUILD+9)}}, {'config': {'PULT_VOICE_CHANNEL_IDS': str(VOICE+9)}},
    {'config': {'PULT_CONSENT_ROLE_ID': ''}}, {'config': {'PULT_CONSENT_ROLE_ID': str(ROLE+9)}},
])
async def test_default_and_wrong_scope_are_inert(make_harness, cfg):
    h = await make_harness(**cfg)
    await h.app.on_message(h.frame())
    h.untouched()
    h.guild.fetch_member.assert_not_awaited()
    h.channel.send.assert_not_awaited()


async def test_trusted_bot_channel_and_next_is_not_a_relay_action(make_harness):
    h = await make_harness()
    wrong_author = h.frame()
    wrong_author.author = h.member(pult.BOT_ID+9, bot=True)
    wrong_channel = h.frame()
    wrong_channel.channel = SimpleNamespace(id=pult.CHANNEL_ID+9, guild=h.guild)
    no_embed = h.frame()
    no_embed.embeds = []
    for msg in (wrong_author, wrong_channel, no_embed, h.frame('playlist_next'), h.frame(age=21)):
        await h.app.on_message(msg)
    h.untouched()
    h.guild.fetch_member.assert_not_awaited()
    h.channel.send.assert_not_awaited()
    assert h.state.queue.empty()


@pytest.mark.parametrize('which', [
    'missing-fresh-role', 'duplicate-role-name', 'managed-role', 'view', 'connect', 'text-view', 'text-send',
])
async def test_consent_role_and_fresh_actor_permissions_are_required(make_harness, which):
    h = await make_harness(humans=2)
    if which == 'missing-fresh-role':
        h.fresh[h.people[1].id].roles = []
        h.fresh[h.people[1].id]._roles = discord.utils.SnowflakeList([])
    elif which == 'duplicate-role-name':
        h.roles.append(h.make_role(ROLE+9))
    elif which == 'managed-role':
        h.role.managed = True
    elif which in ('view', 'connect'):
        setattr(h.fresh[LISTENER].fixture_perms, 'view_channel' if which == 'view' else 'connect', False)
    else:
        setattr(h.fresh[LISTENER].fixture_text_perms, 'view_channel' if which == 'text-view' else 'send_messages', False)
    await h.app.on_message(h.frame())
    h.untouched()
    assert h.state.queue.empty()
    h.channel.send.assert_not_awaited()


@pytest.mark.parametrize('n', [4, 5])
async def test_full_human_roster_is_bounded(make_harness, n):
    h = await make_harness(humans=n)
    await h.app.on_message(h.frame())
    if n == 4:
        assert h.guild.fetch_member.await_count == 4
        h.voice.stop.assert_called_once_with()
    else:
        h.guild.fetch_member.assert_not_awaited()
        h.untouched()


@pytest.mark.parametrize('change', ['reconnect', 'guild-replaced', 'role-removed'])
async def test_scope_is_still_current_after_async_role_lookup(make_harness, change):
    h = await make_harness()
    started, release = asyncio.Event(), asyncio.Event()

    async def deferred(uid):
        started.set()
        await release.wait()
        return h.fresh[uid]

    h.guild.fetch_member.side_effect = deferred
    pending = asyncio.create_task(h.app.on_message(h.frame()))
    try:
        await asyncio.wait_for(started.wait(), 1)
        if change == 'reconnect':
            h.app.dispatch('disconnect')
            h.app.dispatch('connect')
            h.app.dispatch('ready')
        elif change == 'guild-replaced':
            h.app._connection._guilds[GUILD] = Mock(spec=discord.Guild)
        else:
            h.roles.clear()
    finally:
        release.set()
        await asyncio.wait_for(pending, 1)
    h.untouched()
    h.channel.send.assert_not_awaited()


async def test_role_lookup_has_one_total_three_second_budget(make_harness, monkeypatch):
    h = await make_harness(humans=2)
    original = asyncio.timeout_at
    budgets, release = [], asyncio.Event()

    def accelerated(deadline):
        now = asyncio.get_running_loop().time()
        budgets.append(deadline - now)
        return original(now + 0.02)

    async def delayed(uid):
        if uid != LISTENER:
            await release.wait()
        return h.fresh[uid]

    h.guild.fetch_member.side_effect = delayed
    monkeypatch.setattr(pult.asyncio, 'timeout_at', accelerated)
    try:
        await h.app.on_message(h.frame())
        assert len(budgets) == 1 and 0 < budgets[0] <= 3
        h.untouched()
        h.channel.send.assert_not_awaited()
    finally:
        release.set()
        if h.app._pult_lookup is not None:
            await h.app._pult_lookup


async def test_same_skip_does_not_repeat_across_sqlite_reopen(make_harness):
    first = await make_harness(db='same')
    message = first.frame(nonce='1a' * 12)
    await first.app.on_message(message)
    first.voice.stop.assert_called_once_with()
    await first.app.close()

    second = await make_harness(db='same')
    duplicate = second.frame(nonce='1a' * 12)
    await second.app.on_message(duplicate)
    second.untouched()
    second.channel.send.assert_not_awaited()
    second.guild.fetch_member.assert_not_awaited()
    # A new command in this same freshly opened receiver is otherwise eligible.
    await second.app.on_message(second.frame())
    second.voice.stop.assert_called_once_with()


@pytest.mark.parametrize('enabled', ['0', '1'])
@pytest.mark.parametrize('old_playlist', [False, True])
async def test_normal_text_play_fifo_and_playlist_next_keep_baseline(make_harness, monkeypatch, enabled, old_playlist):
    h = await make_harness(enabled=enabled)
    monkeypatch.setattr(bot, 'PLAYLIST_BATCH_SIZE', 2)
    started, release = threading.Event(), threading.Event()
    old_tail = ['old-2', 'old-3'] if old_playlist else []
    if old_playlist:
        h.state.radio.enabled = h.state.radio.playing_station = True
        h.state.radio.station = 'fixture station'
        h.state.playlist = bot.PlaylistSession('old', [('old-1', 'old-1'), *[(i, i) for i in old_tail]], offset=1)

    def slow_playlist(query):
        started.set()
        assert release.wait(3)
        return {'title': 'fixture playlist', 'items': [(str(i), str(i)) for i in range(1, 5)]}

    monkeypatch.setattr(bot, 'extract_playlist', slow_playlist)
    first = asyncio.create_task(h.app.on_message(h.text('поставь https://youtube.com/playlist?list=fixture')))
    pending = [first]
    try:
        assert await asyncio.to_thread(started.wait, 1)
        pending.append(asyncio.create_task(h.app.on_message(h.text('поставь Кино'))))
        for _ in range(200):
            if h.state.manual_pending == 2:
                break
            await asyncio.sleep(0.005)
        assert h.state.manual_pending == 2 and h.state.queue.empty()
        # Baseline: control messages do not wait for an in-flight manual lookup.
        generation_while_probing = h.state.generation
        await h.app.on_message(h.text('дальше'))
        if not old_playlist:
            h.channel.send.assert_awaited_with('Сначала скинь ссылку на плейлист.')
        assert [item[1] for item in h.state.queue._queue] == old_tail
        assert h.state.generation == generation_while_probing
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*pending), 2)
    assert [item[1] for item in h.state.queue._queue] == old_tail + ['1', '2', 'Кино']
    await h.app.on_message(h.text('дальше'))
    assert [item[1] for item in h.state.queue._queue] == old_tail + ['1', '2', 'Кино', '3', '4']
    assert h.state.manual_pending == 0 and h.state.playlist.offset == 4
    assert h.voice.stop.call_count == int(old_playlist)
    assert not any('Запрос отменён' in call.args[0] for call in h.channel.send.await_args_list)
    h.guild.fetch_member.assert_not_awaited()
