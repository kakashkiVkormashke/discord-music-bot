"""Opt-in Discord receiver for authenticated Chupep skip and title requests."""

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import math
import os
import re
import time
import unicodedata

import discord


BOT_ID = 1429436818499047484
CHANNEL_ID = 1429229290540503061
_ROLE_NAME = 'Чупеп'
_PREFIX = 'DS_PULT_V1 '
_FIELDS = {'command', 'guild_id', 'voice_channel_id', 'user_id', 'ts', 'nonce'}
_ID = re.compile(r'[1-9][0-9]{0,19}')
_NONCE = re.compile(r'[0-9a-f]{24}')
_DIGEST = re.compile(r'[0-9a-f]{64}')
# Match the sender's title guards. Normalize only for validation, never output.
_NON_TITLE = re.compile(
    r'(?:[a-z][a-z0-9+.-]*://|www\.|//|@(?:everyone|here)\b'
    r'|(?:https?|ftp|file|discord|data|javascript|ytsearch|scsearch|ytsearchdate)\s*:'
    r'|(?:[\w-]+\.)+[a-z]{2,63}\b|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b)',
    re.I,
)
_NON_TITLE_RAW = re.compile(r'[<>@#*\x60_\[\]{}|\\]|://|www\.|[\w-]+\.[\w-]{2,}', re.I)
_MAX_HUMANS = 4
_MAX_VOICES = 16
_BUDGET = 3.0
_COOLDOWN = 2.0
log = logging.getLogger('music.pult')


def _id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError
    number = int(value)
    if number >= 2**64:
        raise ValueError
    return number


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


@dataclass(frozen=True, repr=False)
class _Relay:
    action: str
    query: str | None
    guild: int
    voice: int
    user: int
    ts: int
    nonce: str
    created: float

    def fresh(self, now):
        return -3 <= now - self.ts <= 20 and -3 <= now - self.created <= 20


def _title(text):
    if not isinstance(text, str) or not 1 <= len(text) <= 120 or not text.strip():
        return None
    if _NON_TITLE_RAW.search(text) or any(unicodedata.category(char).startswith('C') for char in text):
        return None
    checked = unicodedata.normalize('NFKC', text)
    if (any(unicodedata.category(char).startswith('C') or unicodedata.category(char) in {'Zl', 'Zp'}
            for char in checked) or any(char in checked for char in '<>\x60') or _NON_TITLE.search(checked)):
        return None
    return text


def _decode_relay(message):
    try:
        if len(message.embeds) != 1:
            return None
        footer = message.embeds[0].footer.text
        if (not isinstance(footer, str) or not footer.startswith(_PREFIX)
                or len(footer) > 768 or '\n' in footer or '\r' in footer):
            return None
        data = json.loads(footer[len(_PREFIX):], object_pairs_hook=_unique_pairs)
        if not isinstance(data, dict):
            return None
        action = data.get('command')
        query = None
        if action == 'skip':
            if set(data) != _FIELDS or message.content != 'скип':
                return None
        elif action == 'play':
            if set(data) != _FIELDS | {'query_sha256'}:
                return None
            query = _title(message.content)
            digest = data['query_sha256']
            if (query is None or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                    or sha256(query.encode('utf-8')).hexdigest() != digest):
                return None
        else:
            return None
        ts, nonce = data['ts'], data['nonce']
        if type(ts) is not int or ts <= 0 or not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            return None
        relay = _Relay(action, query, _id(data['guild_id']), _id(data['voice_channel_id']),
                       _id(data['user_id']), ts, nonce, message.created_at.timestamp())
        return relay if relay.fresh(time.time()) else None
    except (AttributeError, TypeError, ValueError, OverflowError, OSError, RecursionError):
        return None


@dataclass(frozen=True, repr=False)
class _Applied:
    guild: int
    actor: int
    query: str | None = None


@dataclass(frozen=True, repr=False)
class _Room:
    guild: object
    channel: object
    voice: object
    role_id: int
    humans: tuple[int, ...]
    roster: frozenset[int]

    def same_as(self, other):
        return (
            other is not None and self.guild is other.guild and self.channel is other.channel
            and self.voice is other.voice and self.role_id == other.role_id
            and self.humans == other.humans and self.roster == other.roster
        )


def _playback_target(voice, state):
    source = voice.source
    if source is None or not (voice.is_playing() or voice.is_paused()):
        return None
    # The automatic crossfader can reuse the same Discord source across tracks.
    mixer = state.radio.mixer
    if source is mixer and mixer.next_item is not None:
        return None
    return source, mixer.source if source is mixer else None


class PultMixin:
    def init_pult(self):
        self.pult_enabled = False
        mode = os.getenv('PULT_ENABLED', '0')
        if mode == '0':
            return
        try:
            if mode != '1':
                raise ValueError
            guild = _id(os.getenv('PULT_GUILD_ID', '').strip())
            role = _id(os.getenv('PULT_CONSENT_ROLE_ID', '').strip())
            follow = os.getenv('PULT_FOLLOW_MUZON', '0')
            if follow not in ('0', '1'):
                raise ValueError
            raw_voices = os.getenv('PULT_VOICE_CHANNEL_IDS', '').strip()
            parts = raw_voices.split(',') if raw_voices else []
            if len(parts) > _MAX_VOICES or (not parts and follow != '1'):
                raise ValueError
            voices = frozenset(_id(part.strip()) for part in parts)
            reserved = {CHANNEL_ID, guild, role}
            if len(voices) != len(parts) or len(reserved) != 3 or voices & reserved:
                raise ValueError
        except ValueError:
            log.warning('stage=disabled reason=invalid_scope')
            return
        self._pult_guild = guild
        self._pult_role = role
        self._pult_voices = voices
        self._pult_follow_muzon = follow == '1'
        self._pult_follow_since = None
        self._pult_epoch = 0
        self._pult_online = self._pult_ready_once = False
        self._pult_ready_at = math.inf
        self._pult_suspended_guild = None
        self._pult_busy = False
        self._pult_lookup = None
        self._pult_last_skip = self._pult_last_play = -math.inf
        self.pult_enabled = True

    def dispatch(self, event, /, *args, **kwargs):
        # Observe gateway/cache transitions synchronously, before discord.py
        # schedules event handlers that might otherwise resume in another order.
        if getattr(self, 'pult_enabled', False):
            try:
                if event in ('connect', 'disconnect', 'ready', 'resumed'):
                    self._pult_epoch += 1
                    if event == 'connect':
                        self._pult_ready_once = False
                    elif event == 'ready':
                        self._pult_ready_once = True
                    self._pult_online = event in ('ready', 'resumed') and self._pult_ready_once
                    self._pult_ready_at = time.time() if self._pult_online else math.inf
                elif args:
                    self._pult_observe_scope(event, args)
            except (AttributeError, TypeError, ValueError):
                self._pult_epoch += 1
                self._pult_online = False
        return super().dispatch(event, *args, **kwargs)

    def _pult_observe_scope(self, event, args):
        subject = args[0]
        if event in ('guild_available', 'guild_unavailable', 'guild_join', 'guild_remove'):
            if subject.id == self._pult_guild:
                self._pult_epoch += 1
                if event in ('guild_unavailable', 'guild_remove'):
                    # The pinned SDK can reuse this object and merge cached
                    # voice states when the guild comes back. Require a new cache.
                    self._pult_suspended_guild = subject
            return
        guild = getattr(subject, 'guild', None)
        if guild is None or guild.id != self._pult_guild:
            return
        if event == 'voice_state_update' and len(args) == 3:
            before, after = (getattr(item.channel, 'id', None) for item in args[1:])
            if before == after:
                return
            relevant = before in self._pult_voices or after in self._pult_voices
            if self._pult_follow_muzon:
                me = getattr(self.user, 'id', None)
                if me is None:
                    me = getattr(guild.me, 'id', None)
                if me is not None and subject.id == me:
                    # Invalidate queued or delayed actions from the old room,
                    # including a move out and back to the same channel.
                    now = time.time()
                    previous = self._pult_follow_since
                    self._pult_follow_since = now if previous is None else max(previous, now)
                    relevant = True
                elif not self._pult_voices:
                    current = getattr(getattr(guild.voice_client, 'channel', None), 'id', None)
                    relevant = (subject.id == BOT_ID or
                                current is not None and current in (before, after))
            if relevant:
                self._pult_epoch += 1
        elif event in ('guild_role_create', 'guild_role_delete', 'guild_role_update',
                       'guild_channel_create', 'guild_channel_delete', 'guild_channel_update',
                       'member_remove', 'member_update'):
            self._pult_epoch += 1

    def _pult_room(self, message, relay, epoch):
        if (not self.pult_enabled or not self._pult_online or epoch != self._pult_epoch
                or not self.is_ready() or self.is_closed() or not relay.fresh(time.time())
                or relay.created < self._pult_ready_at):
            return None
        guild = message.guild
        if (relay.guild != self._pult_guild or guild.id != relay.guild
                or self.get_guild(relay.guild) is not guild or guild.unavailable
                or guild is self._pult_suspended_guild):
            return None
        if (self._pult_voices or not self._pult_follow_muzon) and relay.voice not in self._pult_voices:
            return None
        since = self._pult_follow_since
        if since is not None:
            # The existing wire timestamp is integral seconds and the relay
            # allows up to 3 s of clock lead. Do not rely only on when Discord
            # delivered the message after we re-entered this room.
            if relay.created < since or relay.ts < math.ceil(since + 3):
                return None
        text_channel = guild.get_channel(CHANNEL_ID)
        if (text_channel is not message.channel or getattr(text_channel, 'guild', None) is not guild
                or not self.should_handle_channel(text_channel)):
            return None
        role_matches = [role for role in guild.roles if role.name == _ROLE_NAME]
        if len(role_matches) != 1:
            return None
        role = role_matches[0]
        if role.id != self._pult_role or role.id == guild.id or role.managed is not False:
            return None
        channel = guild.get_channel(relay.voice)
        voice = guild.voice_client
        if (not isinstance(channel, discord.VoiceChannel) or voice is None or not voice.is_connected()
                or getattr(voice.channel, 'id', None) != relay.voice or voice.channel.guild is not guild):
            return None
        if self._pult_follow_muzon and not isinstance(voice.channel, discord.VoiceChannel):
            return None
        states = channel.voice_states
        me = guild.me
        if not isinstance(states, dict) or me is None or me.bot is not True:
            return None
        roster = frozenset(states)
        if me.id == BOT_ID or not {relay.user, BOT_ID, me.id} <= roster:
            return None
        humans = []
        for uid, state in states.items():
            state_channel = getattr(state, 'channel', None)
            if getattr(state_channel, 'id', None) != relay.voice or state_channel.guild is not guild:
                return None
            member = me if uid == me.id else guild.get_member(uid)
            # voice_states is the presence roster, not the members list.
            # Unknown identity blocks; don't fetch arbitrary additional users.
            if member is None or member.id != uid or type(getattr(member, 'bot', None)) is not bool:
                return None
            if uid == BOT_ID and not member.bot:
                return None
            if not member.bot:
                humans.append(uid)
                if len(humans) > _MAX_HUMANS:
                    return None
        if relay.user not in humans:
            return None
        return _Room(guild, channel, voice, role.id, tuple(sorted(humans)), roster)

    async def _pult_consent(self, room, deadline):
        loop = asyncio.get_running_loop()
        if self._pult_lookup is not None or loop.time() >= deadline:
            return None
        pending = asyncio.gather(*(room.guild.fetch_member(uid) for uid in room.humans),
                                 return_exceptions=True)
        self._pult_lookup = pending

        def finished(future):
            if self._pult_lookup is future:
                self._pult_lookup = None
            if not future.cancelled():
                future.exception()

        pending.add_done_callback(finished)
        # A timed-out SDK read may already be in progress. Do not retry or
        # start another group until this at-most-four group finishes.
        done, _ = await asyncio.wait({pending}, timeout=max(0.0, deadline - loop.time()))
        if pending not in done or loop.time() >= deadline:
            return None
        verified = {}
        for uid, member in zip(room.humans, pending.result(), strict=True):
            if (isinstance(member, BaseException) or getattr(member, 'id', None) != uid
                    or getattr(member, 'guild', None) is not room.guild or member.bot is not False
                    or not any(role.id == room.role_id for role in member.roles)):
                return None
            verified[uid] = member
        return verified

    async def handle_pult(self, message):
        if (not self.pult_enabled or self._pult_busy or self._pult_lookup is not None
                or not self._pult_online or message.guild is None
                or getattr(message.author, 'bot', None) is not True or message.author.id != BOT_ID
                or message.webhook_id is not None or not isinstance(message.channel, discord.TextChannel)
                or message.channel.id != CHANNEL_ID or message.channel.type != discord.ChannelType.text):
            return
        self._pult_busy = True
        try:
            applied = await self._pult_command(message)
        except TimeoutError:
            log.info('stage=rejected reason=deadline')
            return
        except Exception:
            log.info('stage=rejected reason=relay_unavailable')
            return
        finally:
            self._pult_busy = False
        if applied is None:
            return
        if applied.query is not None:
            try:
                await self.record_manual_request(applied.guild, message.id, applied.actor, applied.query)
            except Exception:
                log.info('stage=history_unconfirmed reason=storage')
        try:
            if applied.query is None:
                await self.say(message.channel, 'Перехожу к следующему треку.')
            else:
                await self.acknowledge_manual_track(message.channel, applied.query)
        except Exception:
            log.info('stage=ack_unconfirmed reason=delivery')

    async def _pult_command(self, message):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _BUDGET
        relay = _decode_relay(message)
        if relay is None:
            return None
        last = self._pult_last_skip if relay.action == 'skip' else self._pult_last_play
        if loop.time() - last < _COOLDOWN:
            return None
        epoch = self._pult_epoch
        room = self._pult_room(message, relay, epoch)
        if room is None:
            return None
        state = self.states.get(relay.guild)
        if state is None or state.voice is not room.voice:
            return None
        target = _playback_target(room.voice, state) if relay.action == 'skip' else None
        if relay.action == 'skip' and target is None:
            return None
        generation = state.generation if relay.action == 'skip' else None

        async with asyncio.timeout_at(deadline):
            # Claim once. A failure or timeout may have committed; never retry.
            if not await self.dj_db('consume_pult_nonce', relay.guild, relay.nonce, relay.ts, time.time()):
                return None
            if not room.same_as(self._pult_room(message, relay, epoch)):
                return None
            members = await self._pult_consent(room, deadline)
            if members is None:
                log.info('stage=rejected reason=consent_unverified')
                return None

            def commit():
                return self._pult_commit(message, relay, epoch, room, state, generation,
                                         members, target, deadline, loop)

            if relay.action == 'play':
                async with state.request_lock:
                    async with state.lock:
                        return commit()
            async with state.lock:
                return commit()

    def _pult_commit(self, message, relay, epoch, room, state, generation, members, target, deadline, loop):
        # No network, DB or acknowledgement between scope recheck and mutation.
        # A queued title does not target the current track. A manual skip or
        # station handoff may change generation; an actual STOP still loses
        # the same live voice/state proof below. SKIP remains track-bound.
        if (loop.time() >= deadline or self.states.get(relay.guild) is not state
                or state.voice is not room.voice
                or (relay.action == 'skip' and state.generation != generation)
                or not room.same_as(self._pult_room(message, relay, epoch))):
            return None
        if any(not any(role.id == room.role_id for role in member.roles)
               for member in members.values()):
            return None
        actor = members[relay.user]
        voice_permissions = room.channel.permissions_for(actor)
        text_permissions = message.channel.permissions_for(actor)
        if (not voice_permissions.view_channel or not voice_permissions.connect
                or not text_permissions.view_channel or not text_permissions.send_messages):
            return None
        if relay.action == 'skip':
            current = _playback_target(room.voice, state)
            if (current is None or current[0] is not target[0] or current[1] is not target[1]
                    or loop.time() >= deadline):
                return None
            self._pult_last_skip = loop.time()
            try:
                self.apply_skip(state, room.voice)
            except Exception:
                log.warning('stage=unconfirmed reason=skip_invocation')
                return None
            log.info('stage=applied reason=skip_invoked')
            return _Applied(relay.guild, actor.id)

        if state.queue.full():
            log.info('stage=no_effect reason=queue_full')
            return None
        query = self.private_track_title(relay.query)
        if not isinstance(query, str) or query != relay.query or loop.time() >= deadline:
            return None
        self._pult_last_play = loop.time()
        try:
            self.queue_manual_track(state, message.channel, query)
        except Exception:
            log.warning('stage=unconfirmed reason=track_commit')
            return None
        log.info('stage=applied reason=track_queued')
        try:
            self.yield_live_station_for_relay(state, room.voice)
        except Exception:
            log.warning('stage=unconfirmed reason=station_yield')
        return _Applied(relay.guild, actor.id, query)
