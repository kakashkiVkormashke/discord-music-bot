"""Fail-closed DS_PULT_V1 relay. No audio, user commands or model dependencies."""
import hashlib
import json
import os
import re
import time
import unicodedata

import discord

BOT_ID = 1429436818499047484
CHANNEL_ID = 1429229290540503061


def ids(value):
    parts = value.split(',') if value else []
    if any(not valid_id(p.strip()) for p in parts):
        return set()
    return {int(p.strip()) for p in parts}


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value) and int(value) < 2**64


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate field')
        result[key] = value
    return result


def decode(message, now):
    try:
        if len(message.embeds) != 1:
            return
        footer = message.embeds[0].footer.text
        if not isinstance(footer, str) or not footer.startswith('DS_PULT_V1 ') or len(footer) > 1600:
            return
        data = json.loads(footer[11:], object_pairs_hook=unique_object)
        fields = {'command', 'guild_id', 'user_id', 'voice_channel_id', 'ts', 'nonce'}
        if not isinstance(data, dict):
            return
        action = data.get('command')
        if action == 'play':
            fields.add('query_sha256')
        if set(data) != fields or action not in {'skip', 'playlist_next', 'play'}:
            return
        if not all(valid_id(data[key]) for key in ('guild_id', 'user_id', 'voice_channel_id')):
            return
        if type(data['ts']) is not int or not -3 <= now - data['ts'] <= 20:
            return
        if not -3 <= now - message.created_at.timestamp() <= 20:
            return
        if not isinstance(data['nonce'], str) or not re.fullmatch('[0-9a-f]{24}', data['nonce']):
            return
        text = message.content
        if action in {'skip', 'playlist_next'}:
            if text != {'skip': 'скип', 'playlist_next': 'дальше'}[action]:
                return
        else:
            digest = data['query_sha256']
            if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
                return
            if not isinstance(text, str) or not 1 <= len(text) <= 120 or not text.strip():
                return
            if any(unicodedata.category(c).startswith('C') for c in text):
                return
            if re.search(r'[<>@#*`_\[\]{}|\\]|://|www\.|[\w-]+\.[\w-]{2,}', text, re.I):
                return
            if hashlib.sha256(text.encode('utf-8')).hexdigest() != digest:
                return
        return data
    except (AttributeError, TypeError, ValueError, UnicodeError, OverflowError):
        return


class PultMixin:
    def init_pult(self):
        self.pult_enabled = os.getenv('PULT_ENABLED', '0') == '1'
        self.pult_guilds = ids(os.getenv('PULT_GUILD_ID', ''))
        self.pult_voices = ids(os.getenv('PULT_VOICE_CHANNEL_IDS', ''))
        self.pult_consents = ids(os.getenv('PULT_CONSENT_USER_IDS', ''))
        self.pult_last = {}

    def pult_member(self, message, data):
        guild = message.guild
        now = time.time()
        if not (-3 <= now - data['ts'] <= 20 and -3 <= now - message.created_at.timestamp() <= 20):
            return
        if len(self.pult_guilds) != 1 or guild.id not in self.pult_guilds or int(data['guild_id']) != guild.id:
            return
        if int(data['voice_channel_id']) not in self.pult_voices:
            return
        member = guild.get_member(int(data['user_id']))
        remote = guild.get_member(BOT_ID)
        vc = guild.voice_client
        target = getattr(getattr(member, 'voice', None), 'channel', None)
        if (not member or member.bot or member.id not in self.pult_consents or
                not isinstance(target, discord.VoiceChannel) or target.id != int(data['voice_channel_id']) or
                not vc or not vc.is_connected() or vc.channel != target or
                getattr(getattr(guild.me, 'voice', None), 'channel', None) != target or
                getattr(getattr(remote, 'voice', None), 'channel', None) != target):
            return
        if any(not person.bot and person.id not in self.pult_consents for person in target.members):
            return
        perms = target.permissions_for(member)
        if not (perms.view_channel and perms.connect):
            return
        return member

    async def handle_pult(self, message):
        if (not self.pult_enabled or not message.guild or not message.author.bot or
                message.author.id != BOT_ID or message.channel.id != CHANNEL_ID or
                getattr(message, 'webhook_id', None) is not None):
            return
        data = decode(message, time.time())
        if not data or not self.pult_member(message, data):
            return
        key = (message.guild.id, int(data['user_id']))
        now = time.monotonic()
        if now - self.pult_last.get(key, -100) < 2:
            return
        if not await self.dj_db('consume_pult_nonce', message.guild.id, data['nonce'], data['ts'], time.time()):
            return
        # Another command can be accepted while the SQLite worker is awaited.
        now = time.monotonic()
        if now - self.pult_last.get(key, -100) < 2:
            return
        self.pult_last[key] = now
        member = self.pult_member(message, data)
        if member is None:
            return
        async def execute():
            await self.execute_music(message.guild, message.channel, member, message.id,
                                     data['command'], message.content if data['command'] == 'play' else '',
                                     guard=lambda: self.pult_member(message, data) is not None)
        if data['command'] == 'play':
            await self.manual_music(message.guild, member, execute,
                                    guard=lambda: self.pult_member(message, data) is not None)
        else:
            await execute()
