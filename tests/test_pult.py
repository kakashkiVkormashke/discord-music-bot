import asyncio
import hashlib
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import bot
import pult
from dj_store import DJStore
from test_dj import client, voice_fixture


@pytest.fixture
def relay(client):
    member, target, voice, guild, channel = voice_fixture()
    target.id = 55
    target.permissions_for.return_value = SimpleNamespace(view_channel=True, connect=True)
    remote = SimpleNamespace(id=pult.BOT_ID, bot=True, voice=SimpleNamespace(channel=target))
    guild.me = SimpleNamespace(id=81, bot=True, voice=SimpleNamespace(channel=target))
    target.members = [member, remote, guild.me]
    guild.get_member = lambda uid: {member.id: member, remote.id: remote}.get(uid)
    channel.id = pult.CHANNEL_ID
    state = bot.GuildState(voice=voice)
    client.state_for = lambda _: state
    state.voice = voice
    client.pult_enabled = True
    client.pult_guilds = {guild.id}
    client.pult_voices = {target.id}
    client.pult_consents = {member.id}
    client.say = AsyncMock()
    def message(action='skip', content=None, **changes):
        text = content if content is not None else {'skip':'скип', 'playlist_next':'дальше', 'play':'Depeche Mode — Personal Jesus'}[action]
        data = dict(command=action, guild_id=str(guild.id), user_id=str(member.id),
                    voice_channel_id=str(target.id), nonce='0123456789abcdef01234567', ts=int(time.time()))
        if action == 'play': data['query_sha256'] = hashlib.sha256(text.encode()).hexdigest()
        data.update(changes)
        return SimpleNamespace(id=123, author=remote, guild=guild, channel=channel,
                               webhook_id=None, content=text, created_at=datetime.now(timezone.utc),
                               embeds=[SimpleNamespace(footer=SimpleNamespace(text='DS_PULT_V1 '+json.dumps(data)))])
    return client, state, member, remote, target, voice, guild, channel, message


async def test_valid_skip_and_duplicate_do_not_vote(relay):
    c, state, member, remote, target, voice, guild, channel, make = relay
    msg = make()
    await c.on_message(msg)
    await c.on_message(msg)
    voice.stop.assert_called_once()
    assert state.generation == 1 and state.queue.empty()
    assert await c.dj_db('queries', guild.id) == []
    await c.close()


async def test_next_batch_is_not_skip(relay):
    c, state, _, _, _, voice, _, _, make = relay
    state.playlist = bot.PlaylistSession('Test', [('one','one'),('two','two')])
    await c.on_message(make('playlist_next'))
    assert state.queue.qsize() == 2 and state.playlist.offset == 2
    voice.stop.assert_not_called()
    await c.close()


async def test_exact_title_and_human_attribution_no_parser(relay, monkeypatch):
    c, state, member, _, _, voice, guild, _, make = relay
    monkeypatch.setattr(bot, 'parse', Mock(side_effect=AssertionError('relay must not parse title')))
    title = '  это да это нет  '
    await c.on_message(make('play', title))
    assert state.queue.get_nowait()[1:] == (title,title)
    assert await c.dj_db('queries', guild.id, member.id) == [title]
    assert await c.dj_db('queries', guild.id, pult.BOT_ID) == []
    assert c.dj_store.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0] == 0
    assert state.manual_pending == 0
    voice.stop.assert_not_called()
    await c.close()


@pytest.mark.parametrize('change', [
    {'guild_id':'2'}, {'user_id':'8'}, {'voice_channel_id':'56'}, {'user_id':7},
    {'user_id':'0'}, {'user_id':str(2**64)}, {'user_id':'07'},
    {'nonce':'A'*24}, {'nonce':'a'*23}, {'ts':True}, {'ts':int(time.time())-30},
    {'ts':int(time.time())+10}, {'command':'stop'}, {'query_sha256':'a'*64}, {'extra':1},
])
async def test_invalid_metadata_silent(relay, change):
    c, state, _, _, _, voice, _, _, make = relay
    await c.on_message(make(**change))
    voice.stop.assert_not_called(); c.say.assert_not_awaited()
    assert state.queue.empty()
    await c.close()


@pytest.mark.parametrize('text', ['скип ', 'Скип', 'дальше', ''])
async def test_command_must_match_exactly(relay, text):
    c, _, _, _, _, voice, _, _, make = relay
    await c.on_message(make(content=text))
    voice.stop.assert_not_called(); c.say.assert_not_awaited()
    await c.close()


@pytest.mark.parametrize('text', ['https://youtube.com/watch?v=x', 'example.com', '<@7>', '**song**', 'song\nnext', 'x\u200by', 'x'*121])
async def test_unsafe_titles_silent(relay, text):
    c, state, _, _, _, voice, _, _, make = relay
    await c.on_message(make('play', text))
    assert state.queue.empty(); c.say.assert_not_awaited()
    await c.close()


@pytest.mark.parametrize('case', ['disabled','webhook','otherbot','channel','noembed','twoembeds','hash','oldmessage',
                                  'member_left','pult_left','muzon_left','unconsenting','permissions','badjson','duplicate_json'])
async def test_fail_closed_cases(relay, case):
    c, state, member, remote, target, voice, guild, channel, make = relay
    msg = make('play')
    if case == 'disabled': c.pult_enabled = False
    if case == 'webhook': msg.webhook_id = 5
    if case == 'otherbot': msg.author = SimpleNamespace(id=999,bot=True)
    if case == 'channel': msg.channel = SimpleNamespace(id=999)
    if case == 'noembed': msg.embeds = []
    if case == 'twoembeds': msg.embeds *= 2
    if case == 'hash': msg.content += 'x'
    if case == 'oldmessage': msg.created_at = datetime.fromtimestamp(time.time()-25, timezone.utc)
    if case == 'member_left': member.voice = None
    if case == 'pult_left': remote.voice = None
    if case == 'muzon_left': guild.me.voice = None
    if case == 'unconsenting': target.members.append(SimpleNamespace(id=999,bot=False))
    if case == 'permissions': target.permissions_for.return_value.connect = False
    if case == 'badjson': msg.embeds[0].footer.text = 'DS_PULT_V1 []'
    if case == 'duplicate_json': msg.embeds[0].footer.text = 'DS_PULT_V1 {"command":"skip","command":"play"}'
    await c.on_message(msg)
    assert state.queue.empty(); voice.stop.assert_not_called(); c.say.assert_not_awaited()
    await c.close()


async def test_rate_limit_and_recheck_after_waiting_lock(relay):
    c, state, member, _, _, voice, _, _, make = relay
    await c.on_message(make())
    await c.on_message(make(nonce='f'*24))
    voice.stop.assert_called_once()
    c.pult_last.clear(); voice.stop.reset_mock(); c.say.reset_mock()
    await state.request_lock.acquire()
    task = asyncio.create_task(c.on_message(make('play', nonce='e'*24)))
    for _ in range(100):
        if state.manual_pending: break
        await asyncio.sleep(.005)
    assert state.manual_pending == 1
    member.voice = None
    state.request_lock.release()
    await task
    assert state.queue.empty() and state.manual_pending == 0
    c.say.assert_not_awaited()
    await c.close()


def test_nonce_survives_database_reopen_and_cannot_be_reused_with_new_timestamp(tmp_path):
    path = tmp_path/'nonce.sqlite3'
    db = DJStore(path)
    assert db.consume_pult_nonce(1, 'a'*24, 100, 100)
    db.close(); db = DJStore(path)
    assert not db.consume_pult_nonce(1, 'a'*24, 100, 110)
    assert not db.consume_pult_nonce(1, 'a'*24, 100, 125)
    assert not db.consume_pult_nonce(1, 'a'*24, 125, 125)
    assert db.consume_pult_nonce(1, 'b'*24, 125, 125)
    assert db.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0] == 0
    db.close()


async def test_relay_manual_station_priority_and_inner_bot_filter(relay):
    c, state, _, _, _, voice, _, _, make = relay
    state.radio.playing_station = 'record'
    msg = make('play')
    await c._on_message(msg)
    assert state.queue.empty()
    await c.on_message(msg)
    voice.stop.assert_called_once()
    assert state.queue.qsize() == 1 and state.manual_pending == 0
    await c.close()


async def test_recheck_consent_inside_state_lock(relay):
    c, state, _, _, target, voice, _, _, make = relay
    await state.lock.acquire()
    task = asyncio.create_task(c.on_message(make()))
    for _ in range(100):
        if c.pult_last: break
        await asyncio.sleep(.005)
    target.members.append(SimpleNamespace(id=999,bot=False))
    state.lock.release()
    await task
    voice.stop.assert_not_called(); c.say.assert_not_awaited()
    await c.close()


async def test_concurrent_distinct_nonces_obey_per_person_rate_limit(relay):
    c, _, _, _, _, voice, _, _, make = relay
    await asyncio.gather(c.on_message(make(nonce='1'*24)), c.on_message(make(nonce='2'*24)))
    voice.stop.assert_called_once()
    await c.close()
