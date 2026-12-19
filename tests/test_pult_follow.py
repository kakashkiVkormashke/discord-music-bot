"""Offline receiver-only coverage of current-voice follow mode."""
import asyncio
from datetime import datetime, timezone
import json
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import pult
from test_pult_skip import GUILD, ROLE, VOICE, make_harness


pytestmark = pytest.mark.asyncio
FOLLOW = {'PULT_FOLLOW_MUZON': '1', 'PULT_VOICE_CHANNEL_IDS': ''}
NEW = VOICE + 90


def cached_room(h, room_id, channel_class=discord.VoiceChannel):
    channel = object.__new__(channel_class)
    channel.id, channel.name, channel.guild = room_id, 'fixture-new', h.guild
    channel._state = h.app._connection
    earlier_lookup = h.guild.get_channel.side_effect
    h.guild.get_channel.side_effect = lambda cid: channel if cid == room_id else earlier_lookup(cid)
    h.app.dispatch('guild_channel_create', channel)
    return channel


def change_voice(h, person, target):
    before = person.voice
    after = discord.VoiceState(data={}, channel=target)
    person.voice = after
    h.guild._voice_states[person.id] = after
    if person is h.muzon:
        h.voice.channel = target
    h.app.dispatch('voice_state_update', person, before, after)


def entire_room_moves(h, target):
    for person in h.members.values():
        change_voice(h, person, target)


def move_clock(h, monkeypatch):
    # Start on a known fractional epoch strictly after the ready timestamp.
    wall = [math.ceil(h.app._pult_ready_at) + .125]
    monkeypatch.setattr(pult, 'time', SimpleNamespace(time=lambda: wall[0]))
    h.app.on_voice_state_update = AsyncMock()
    return wall


def frame(h, voice_id, *, action='skip', wall=None, old_ts=None):
    msg = h.frame(action)
    fields = json.loads(msg.embeds[0].footer.text.split(' ', 1)[1])
    fields['voice_channel_id'] = str(voice_id)
    if wall is not None:
        msg.created_at = datetime.fromtimestamp(wall, tz=timezone.utc)
        fields['ts'] = int(wall) if old_ts is None else old_ts
    msg.embeds = [discord.Embed().set_footer(text='DS_PULT_V1 ' + json.dumps(fields))]
    return msg


@pytest.mark.parametrize('cfg, enabled', [
    ({'PULT_VOICE_CHANNEL_IDS': ''}, False),
    ({'PULT_VOICE_CHANNEL_IDS': '  ', 'PULT_FOLLOW_MUZON': '0'}, False),
    ({'PULT_VOICE_CHANNEL_IDS': '  ', 'PULT_FOLLOW_MUZON': '1'}, True),
    ({'PULT_VOICE_CHANNEL_IDS': ',' , 'PULT_FOLLOW_MUZON': '1'}, False),
    ({'PULT_VOICE_CHANNEL_IDS': f'{VOICE},{VOICE}', 'PULT_FOLLOW_MUZON': '1'}, False),
    ({'PULT_VOICE_CHANNEL_IDS': str(ROLE), 'PULT_FOLLOW_MUZON': '1'}, False),
    ({'PULT_VOICE_CHANNEL_IDS': str(GUILD), 'PULT_FOLLOW_MUZON': '1'}, False),
    ({'PULT_VOICE_CHANNEL_IDS': str(pult.CHANNEL_ID), 'PULT_FOLLOW_MUZON': '1'}, False),
    ({'PULT_FOLLOW_MUZON': 'true'}, False),
    ({'PULT_FOLLOW_MUZON': '1 '}, False),
    ({'PULT_FOLLOW_MUZON': '1', 'PULT_GUILD_ID': str(pult.CHANNEL_ID)}, False),
])
async def test_follow_opt_in_and_malformed_configuration_never_broaden(make_harness, cfg, enabled):
    h = await make_harness(config=cfg)
    assert h.app.pult_enabled is enabled
    await h.app.on_message(h.frame())
    if enabled:
        h.voice.stop.assert_called_once_with()
    else:
        h.untouched()
        h.guild.fetch_member.assert_not_awaited()


@pytest.mark.parametrize('action', ['skip', 'play'])
async def test_follow_accepts_new_current_ordinary_room_without_id_config(make_harness, monkeypatch, action):
    h = await make_harness(config=FOLLOW, humans=2)
    wall = move_clock(h, monkeypatch)
    new = cached_room(h, NEW)
    entire_room_moves(h, new)
    wall[0] += 5
    await h.app.on_message(frame(h, VOICE, action=action, wall=wall[0]))
    h.untouched()
    h.guild.fetch_member.assert_not_awaited()

    await h.app.on_message(frame(h, NEW, action=action, wall=wall[0]))
    h.voice.disconnect.assert_not_awaited()
    assert h.guild.fetch_member.await_count == 2
    if action == 'skip':
        h.voice.stop.assert_called_once_with()
        assert h.state.queue.empty()
    else:
        h.voice.stop.assert_not_called()
        assert h.state.queue.get_nowait()[1] == 'Лунный Ёж'


async def test_follow_nonempty_list_is_still_an_extra_restriction(make_harness, monkeypatch):
    h = await make_harness(config=FOLLOW | {'PULT_VOICE_CHANNEL_IDS': str(NEW)})
    wall = move_clock(h, monkeypatch)
    await h.app.on_message(frame(h, VOICE, wall=wall[0]))
    h.untouched()
    h.guild.fetch_member.assert_not_awaited()
    new = cached_room(h, NEW)
    entire_room_moves(h, new)
    wall[0] += 5
    await h.app.on_message(frame(h, NEW, wall=wall[0]))
    h.voice.stop.assert_called_once_with()


@pytest.mark.parametrize('scope', ['stage', 'stale-stage', 'different-guild', 'not-all-in-current'])
async def test_follow_still_rejects_nonordinary_or_wrong_live_scope(make_harness, monkeypatch, scope):
    h = await make_harness(config=FOLLOW)
    wall = move_clock(h, monkeypatch)
    if scope == 'stage':
        stage = cached_room(h, NEW, discord.StageChannel)
        entire_room_moves(h, stage)
        actual = frame(h, NEW, wall=wall[0] + 5)
    elif scope == 'stale-stage':
        stage = object.__new__(discord.StageChannel)
        stage.id, stage.guild = VOICE, h.guild
        # The cached ordinary channel and voice-state roster are stale; the
        # actual connected voice client references a Stage of the same ID.
        h.voice.channel = stage
        actual = frame(h, VOICE, wall=wall[0])
    elif scope == 'different-guild':
        actual = frame(h, VOICE, wall=wall[0])
        h.guild.id = GUILD + 90
    else:
        new = cached_room(h, NEW)
        change_voice(h, h.muzon, new)
        actual = frame(h, NEW, wall=wall[0] + 5)
    wall[0] += 5
    await h.app.on_message(actual)
    h.untouched()
    h.guild.fetch_member.assert_not_awaited()
    h.channel.send.assert_not_awaited()


@pytest.mark.parametrize('member', ['muzon', 'speaker'])
async def test_inflight_a_to_b_to_a_invalidates_epoch_even_with_same_final_room(make_harness, monkeypatch, member):
    h = await make_harness(config=FOLLOW)
    wall = move_clock(h, monkeypatch)
    new = cached_room(h, NEW)
    started, release = asyncio.Event(), asyncio.Event()

    async def lookup(uid):
        started.set()
        await release.wait()
        return h.fresh[uid]

    h.guild.fetch_member.side_effect = lookup
    pending = asyncio.create_task(h.app.on_message(frame(h, VOICE, wall=wall[0])))
    try:
        await asyncio.wait_for(started.wait(), 1)
        mover = h.muzon if member == 'muzon' else h.actor
        change_voice(h, mover, new)
        change_voice(h, mover, h.room)
        assert h.voice.channel is h.room and h.actor.voice.channel is h.room
    finally:
        release.set()
        await asyncio.wait_for(pending, 1)
    h.untouched()
    h.channel.send.assert_not_awaited()


@pytest.mark.parametrize('extra_ids', ['', f'{VOICE},{NEW}'])
async def test_late_old_envelope_after_return_is_rejected_until_fresh(make_harness, monkeypatch, extra_ids):
    h = await make_harness(config=FOLLOW | {'PULT_VOICE_CHANNEL_IDS': extra_ids})
    wall = move_clock(h, monkeypatch)
    new = cached_room(h, NEW)
    # A legitimate sender clock can lead by three seconds and ts truncates
    # to an integral second. Discord receives this old request after return.
    pre_move_ts = int(wall[0] + 3)
    wall[0] += .4
    entire_room_moves(h, new)
    wall[0] += .4
    entire_room_moves(h, h.room)
    reentered = wall[0]
    wall[0] += .15
    delayed = frame(h, VOICE, wall=wall[0], old_ts=pre_move_ts)
    decoded = pult._decode_relay(delayed)
    assert decoded is not None and decoded.created > reentered
    # Valid under ordinary envelope-age checks, rejected by the follow floor.
    await h.app.on_message(delayed)
    h.untouched()
    h.guild.fetch_member.assert_not_awaited()
    h.channel.send.assert_not_awaited()
    wall[0] = math.ceil(reentered + 3) + .01
    await h.app.on_message(frame(h, VOICE, wall=wall[0]))
    h.voice.stop.assert_called_once_with()


async def test_fixed_list_has_no_new_voice_timestamp_floor(make_harness, monkeypatch):
    h = await make_harness(config={'PULT_FOLLOW_MUZON': '0', 'PULT_VOICE_CHANNEL_IDS': str(VOICE)})
    wall = move_clock(h, monkeypatch)
    new = cached_room(h, NEW)
    encoded = int(wall[0])
    wall[0] += .4
    entire_room_moves(h, new)
    wall[0] += .4
    entire_room_moves(h, h.room)
    await h.app.on_message(frame(h, VOICE, wall=wall[0], old_ts=encoded))
    h.voice.stop.assert_called_once_with()


@pytest.mark.parametrize('missing_identity', ['guild-me', 'client-user'])
async def test_follow_marks_own_move_during_cache_gap_and_never_lowers_floor(make_harness, monkeypatch, missing_identity):
    h = await make_harness(config=FOLLOW)
    wall = move_clock(h, monkeypatch)
    new = cached_room(h, NEW)
    if missing_identity == 'guild-me':
        h.guild.me = None
    else:
        h.app._connection.user = None
    change_voice(h, h.muzon, new)
    latest = wall[0]
    assert h.app._pult_follow_since == latest
    h.guild.me = h.muzon
    h.app._connection.user = h.muzon

    wall[0] -= 1
    change_voice(h, h.muzon, h.room)
    assert h.app._pult_follow_since == latest
    wall[0] = latest + .9
    # Valid under freshness checks and below the retained boundary but at
    # or above the threshold a naive recomputed boundary would have allowed.
    delayed = frame(h, VOICE, wall=wall[0], old_ts=math.ceil(latest + 2))
    assert pult._decode_relay(delayed) is not None
    await h.app.on_message(delayed)
    h.untouched()
    h.guild.fetch_member.assert_not_awaited()
