"""Radio selection and Discord controls, separate from the working PCM audio engine."""
import asyncio
import logging
import os
import random
import time
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import discord
import yt_dlp

from dj_store import DJStore, identity, public_track, track_key
from stations import STATIONS, station_alias

log = logging.getLogger('music.dj')
DJ_CHANNEL_ID = int(os.getenv('DJ_CHANNEL_ID', '1283114998800977930'))
DJ_DATA_PATH = Path(os.getenv('DJ_DATA_PATH', str(Path(__file__).parent / 'data' / 'dj.sqlite3')))
MODES = {'normal': '📻 Обычное радио', 'night': '🌙 Ночной вайб',
         'gaming': '🎮 Под игры', 'fun': '🤡 Угарчик чисто'}
MODE_QUERIES = {'normal': 'песни музыка', 'night': 'спокойные душевные песни chill',
                'gaming': 'энергичные драйвовые песни gaming', 'fun': 'мемные смешные песни ремиксы'}
STARTER_QUERIES = {
    'normal': ['Кино Звезда по имени Солнце', 'Звери Районы кварталы', 'Daft Punk Get Lucky'],
    'night': ['Сплин Выхода нет', 'Кино Пачка сигарет', 'Мумий Тролль Медведица'],
    'gaming': ['The Prodigy Omen', 'Pendulum Witchcraft', 'Carpenter Brut Turbo Killer'],
    'fun': ['песенка енота мем', 'Рикардо Милос ремикс песня', 'кот едет мем песня'],
}


@dataclass
class Radio:
    enabled: bool = False
    mode: str = 'normal'
    revision: int = 0
    channel: object = None
    candidates: deque = field(default_factory=deque)
    prepared: object = None
    preparing: object = None
    current: dict | None = None
    token: str = ''
    reason: str = ''
    current_mode: str = 'normal'
    automatic: bool = False
    card: object = None
    forbidden: set = field(default_factory=set)
    direction: str = ''
    discovery: str = ''
    seed: str = ''
    listener_turn: int = 0
    candidate_owner: int | None = None
    empty_since: float | None = None
    empty_paused: bool = False
    retry_after: float = 0
    last_requester: int | None = None
    station: str | None = None
    playing_station: bool = False
    mixer: object = None
    transition: object = None
    audio_lock: object = field(default_factory=threading.Lock)


def radio_allowed(info, recent, score=5, forbidden=()):
    duration = info.get('duration')
    if not isinstance(duration, (int, float)) or not 0 < duration <= 300:
        return False
    if info.get('is_live') or info.get('live_status') in {'is_live', 'is_upcoming'}:
        return False
    if info.get('availability') in {'private', 'premium_only', 'subscriber_only'} or score <= 0:
        return False
    artist = (info.get('artist') or info.get('uploader') or '').casefold()
    if artist and artist in forbidden:
        return False
    key, name = track_key(info), identity(info)
    return all(key != old_key and (not name or name != old_name) for old_key, old_name in recent)


class MediaProviderLogger:
    """Provider diagnostics may include the exact Discord title or a signed URL."""
    def __init__(self, logger):
        self.logger = logger

    def debug(self, message):
        pass

    def warning(self, message):
        self.logger.warning('stage=provider_warning reason=media_provider')

    def error(self, message):
        self.logger.warning('stage=provider_error reason=media_provider')


def search_radio(query):
    # Flat results only: no signed streams are requested until preparing the next track.
    with yt_dlp.YoutubeDL({'quiet': True, 'logger': MediaProviderLogger(log),
                           'extract_flat': True, 'noplaylist': True,
                          'socket_timeout': 12, 'retries': 1, 'extractor_retries': 1,
                          'playlistend': 10, 'js_runtimes': {'deno': {}}}) as ydl:
        info = ydl.extract_info('ytsearch10:' + query, download=False)
        return [public_track(e) | {'is_live': e.get('is_live'),
                'availability': e.get('availability')} for e in (info or {}).get('entries', []) if e]


def parse_dj(text):
    station = station_alias(text)
    if station:
        return 'station', station
    text = ' '.join(text.lower().replace('ё', 'е').split()).rstrip('!.?')
    modes = {'ночной вайб': 'night', 'под игры': 'gaming', 'угарчик': 'fun',
             'угарчик чисто': 'fun', 'обычное радио': 'normal'}
    if text in modes:
        return 'mode', modes[text]
    if text in {'радио', 'включи радио'}:
        return 'radio', ''
    if text.startswith('радио '):
        return 'radio', text[6:]
    if text in {'выключи радио', 'отключи радио'}:
        return 'radio_off', ''
    if text in {'сбрось настройки радио', 'сброс радио'}:
        return 'reset_radio', ''
    if text in {'без этого исполнителя', 'этого исполнителя сегодня хватит'}:
        return 'exclude', ''
    if text in {'больше нового', 'добавь нового', 'больше знакомого', 'только знакомое', 'только любимое'}:
        return 'discovery', text
    if text in {'потяжелее', 'поспокойнее', 'давай поспокойнее'}:
        return 'direction', 'тяжелая энергичная музыка' if text == 'потяжелее' else 'спокойная музыка'
    if text.startswith(('больше ', 'побольше ')):
        return 'direction', text.split(' ', 1)[1][:150]
    if text in {'вкусы слушателей', 'кто слушает'}:
        return 'listeners', ''
    if text in {'почему этот трек', 'почему этот трек?'}:
        return 'why', ''
    if text in {'мои лайки', 'любимое сервера'}:
        return 'radio', 'по моим лайкам' if text == 'мои лайки' else 'по лайкам'
    return None


class Controls(discord.ui.View):
    def __init__(self, bot, guild_id, token=None, station=False):
        super().__init__(timeout=None if token is None else 21600)
        self.bot, self.guild_id, self.token = bot, guild_id, token
        actions = ([('radio','▶️ Радио'),('radio_off','Выключить радио'),('queue','📋 Очередь'),
                    ('listeners','👥 Слушатели'),('mine','Мои лайки'),('likes','Любимое сервера')]
                   if token is None else
                   [('like','❤️'),('dislike','👎'),('skip','⏭️'),('toggle_pause','⏯️'),
                    ('why','🔎 Почему?'),('stop','⏹️ Стоп')])
        if station:
            actions = [('toggle_pause','⏯️'),('radio_off','Выключить эфир'),('why','🔎 Источник'),('stop','⏹️ Стоп')]
        for action, label in actions:
            button = discord.ui.Button(label=label, custom_id=f'dj:{guild_id}:{token or "panel"}:{action}')
            async def click(interaction, action=action):
                await self.bot.dj_click(interaction, self.guild_id, action, self.token)
            button.callback = click
            self.add_item(button)
        select = discord.ui.Select(placeholder='Режим радио' if token is None else 'Отметить песню для режима…',
                                   custom_id=f'dj:{guild_id}:{token or "panel"}:mode',
                                   options=[discord.SelectOption(label=label, value=mode) for mode,label in MODES.items()])
        async def selected(interaction):
            action = 'mode' if token is None else 'tag'
            await self.bot.dj_click(interaction, guild_id, action, token, select.values[0])
        select.callback = selected
        if not station:
            self.add_item(select)
        if token is None:
            station_select = discord.ui.Select(placeholder='📡 Онлайн-радио: выбрать станцию',
                custom_id=f'dj:{guild_id}:panel:station',
                options=[discord.SelectOption(label=data[0],value=key) for key,data in STATIONS.items()])
            async def select_station(interaction):
                await self.bot.dj_click(interaction,guild_id,'station',value=station_select.values[0])
            station_select.callback = select_station
            self.add_item(station_select)


class DJMixin:
    def init_dj(self):
        self._dj_store = None
        self.dj_jobs = set()
        self.dj_booted = False
        self.dj_io_gate = asyncio.Semaphore(1)
        self.dj_post_lock = asyncio.Lock()
        self.dj_status_message = None
        self.dj_ephemeral = {}
        self.dj_reply_locks = [asyncio.Lock() for _ in range(32)]

    async def dj_reply(self, interaction, text):
        user = getattr(getattr(interaction, 'user', None), 'id', 0)
        async with self.dj_reply_locks[user % len(self.dj_reply_locks)]:
            previous = self.dj_ephemeral.pop(user, None)
            await self.dj_delete(previous)
            message = await interaction.followup.send(text, ephemeral=True, wait=True)
            self.dj_ephemeral[user] = message
        async def expire():
            await asyncio.sleep(15)
            if self.dj_ephemeral.get(user) is message:
                self.dj_ephemeral.pop(user, None)
                await self.dj_delete(message)
        self.dj_task(expire())

    async def dj_delete(self, message):
        if message is not None:
            try:
                await message.delete()
            except discord.HTTPException:
                log.debug('Could not delete an old DJ message')

    async def dj_status(self, channel, text):
        async with self.dj_post_lock:
            await self.dj_delete(self.dj_status_message)
            self.dj_status_message = None
            self.dj_status_message = await channel.send(text[:1900])

    async def dj_clean_history(self, channel):
        panel = await self.dj_db('panel', channel.guild.id)
        if not self.user or not panel:
            return
        try:
            async for message in channel.history(limit=200):
                protected = {panel[1]}
                if self.dj_status_message is not None:
                    protected.add(self.dj_status_message.id)
                for state in self.states.values():
                    if state.radio.card is not None:
                        protected.add(state.radio.card.id)
                if message.author.id == self.user.id and message.id not in protected:
                    await self.dj_delete(message)
        except discord.HTTPException:
            log.warning('Cannot clean old DJ messages; check Read Message History')

    async def dj_io(self, function, *args):
        # A cancelled mode/search must not leave many concurrent yt-dlp threads.
        await self.dj_io_gate.acquire()
        task = self.dj_task(asyncio.to_thread(function, *args), private_media=True)
        task.add_done_callback(lambda _: self.dj_io_gate.release())
        return await asyncio.shield(task)

    @property
    def dj_store(self):
        if self._dj_store is None:
            self._dj_store = DJStore(DJ_DATA_PATH)
        return self._dj_store

    def dj_task(self, coro, *, private_media=False):
        task = asyncio.create_task(coro)
        self.dj_jobs.add(task)
        def ended(t):
            self.dj_jobs.discard(t)
            if t.cancelled():
                return
            error = t.exception()
            if error is not None:
                if private_media:
                    log.warning('stage=media_task_failed reason=%s', type(error).__name__)
                else:
                    log.warning('DJ background task failed: %s', error)
        task.add_done_callback(ended)
        return task

    async def dj_db(self, method, *args, **kwargs):
        return await asyncio.to_thread(getattr(self.dj_store, method), *args, **kwargs)

    def listeners(self, state):
        vc = state.voice
        return [m for m in getattr(getattr(vc, 'channel', None), 'members', []) if not m.bot]

    async def dj_boot(self):
        if self.dj_booted:
            return
        self.dj_booted = True
        channel = self.get_channel(DJ_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            log.warning('DJ channel %s is not visible; existing music channels still work', DJ_CHANNEL_ID)
            return
        try:
            await self.dj_panel(channel)
            await self.dj_clean_history(channel)
            if not await self.dj_db('queries', channel.guild.id):
                for source in channel.guild.text_channels:
                    if not self.should_handle_channel(source) or source.id == DJ_CHANNEL_ID:
                        continue
                    try:
                        async for message in source.history(limit=300):
                            if message.author.bot:
                                continue
                            from bot import parse
                            action, query = parse(message.content)
                            if action == 'play' and query and len(query) <= 500:
                                if query.startswith(('https://','http://')) and message.embeds:
                                    query = message.embeds[0].title or query
                                await self.dj_db('request', channel.guild.id, message.id, message.author.id, query)
                    except discord.HTTPException:
                        log.warning('Cannot read music history in channel %s', source.id)
        except Exception:
            log.exception('Could not initialize DJ panel/storage')

    async def dj_panel(self, channel):
        view = Controls(self, channel.guild.id)
        previous = await self.dj_db('panel', channel.guild.id)
        content = ('🎧 **Диджей** — радио по вкусам слушателей.\n'
                   'Режим выбирается ниже. Заказы из `_ms` всегда раньше радио.\n'
                   'Здесь: «радио», «поставь название/ссылку», «дальше», «пауза», «стоп».\n'
                   'До 5 минут — только автоподбор. Для ручных заказов лимита нет.')
        if previous and previous[0] == channel.id:
            try:
                message = await channel.fetch_message(previous[1])
                await message.edit(content=content, view=view)
                return
            except discord.HTTPException:
                pass
        message = await channel.send(content, view=view)
        await self.dj_db('panel', channel.guild.id, channel.id, message.id)

    def dj_invalidate(self, state):
        radio = state.radio
        with radio.audio_lock:
            radio.revision += 1
            ready, radio.prepared = radio.prepared, None
        radio.candidates.clear()
        if ready and ready.get('source'):
            ready['source'].cleanup()
        if radio.preparing:
            radio.preparing.cancel()
            radio.preparing = None
        radio.retry_after = 0

    def dj_claim_audio(self, state):
        radio = state.radio
        with radio.audio_lock:
            ready = radio.prepared
            if (not ready or not ready.get('source') or not radio.enabled or
                    state.manual_pending or not state.queue.empty() or
                    ready['revision'] != radio.revision):
                return None
            radio.prepared = None
            return ready

    async def dj_command(self, message):
        parsed = parse_dj(message.content)
        if parsed is None:
            return False
        action, value = parsed
        state = self.state_for(message.guild.id)
        result = await self.dj_action(message.guild, message.author, message.channel, state, action, value)
        await self.say(message.channel, result)
        return True

    async def dj_action(self, guild, member, channel, state, action, value=''):
        target = getattr(getattr(member, 'voice', None), 'channel', None)
        vc = guild.voice_client
        if not isinstance(target, discord.VoiceChannel):
            return 'Сначала зайди в обычный голосовой канал.'
        if vc and vc.channel != target:
            return 'Управлять диджеем можно из моего голосового канала.'
        radio = state.radio
        favorites = None
        if action == 'radio' and value in {'по моим лайкам','по лайкам'}:
            favorites = await self.dj_db('seeds', guild.id, member.id if value == 'по моим лайкам' else None,
                                         radio.mode, include_tags=value != 'по моим лайкам')
            if not favorites:
                who = 'У тебя' if value == 'по моим лайкам' else 'На сервере'
                return f'{who} пока нет понравившихся песен в режиме «{MODES[radio.mode]}». '
                # The current playback is left intact when a collection is empty.
            recent = await self.dj_db('recent',guild.id)
            usable = []
            for song in favorites:
                score = await self.dj_db('score',guild.id,track_key(song),radio.mode)
                if radio_allowed(song,recent,score,radio.forbidden):
                    usable.append(song)
            if not usable:
                return (f'В коллекции {len(favorites)} песен, но сейчас ни одна не подходит: '
                        'недавно звучала, длиннее 5 минут или исключена рейтингом. '
                        'Обычное радио найдёт новые песни; прямой заказ разрешён без этих ограничений.')
        if action in {'radio', 'mode', 'station'}:
            async with state.lock:
                vc = guild.voice_client
                if vc and vc.channel != target:
                    return 'Управлять диджеем можно из моего голосового канала.'
                if not vc or not vc.is_connected():
                    try:
                        vc = await target.connect(timeout=30, self_deaf=True)
                    except (discord.DiscordException, asyncio.TimeoutError):
                        return 'Не удалось подключиться. Проверь Connect и Speak.'
                state.voice = vc
                radio.channel = channel
                was_station = radio.playing_station
                radio.enabled = action != 'station'
                radio.station = value if action == 'station' else None
                if was_station or (action == 'station' and radio.automatic):
                    state.generation += 1
                    vc.stop()
                if action == 'mode':
                    radio.mode = value
                elif action == 'radio':
                    radio.seed = value
                    radio.last_requester = member.id
                self.dj_invalidate(state)
            if action == 'station':
                return f'Онлайн-радио: {STATIONS[value][0]}. Заказ из _ms прервёт эфир; после очереди вернусь к станции.'
            if favorites is not None:
                kind = 'твоим лайкам' if value == 'по моим лайкам' else 'лайкам сервера'
                return f'Включена подборка по {kind}: {len(favorites)} песен. Настроение: {MODES[radio.mode]}.'
            return f'Радио включено: {MODES[radio.mode]}. Ручные заявки идут первыми.'
        if action == 'radio_off':
            was_station = radio.playing_station
            radio.enabled = False
            radio.station = None
            if radio.playing_station and vc:
                state.generation += 1
                vc.stop()
            self.dj_invalidate(state)
            if was_station:
                return 'Эфир выключен. Ручные заявки сохранены.'
            return 'Автоподбор выключен. Текущий трек и ручная очередь доиграют.'
        if action == 'listeners':
            names = ', '.join(discord.utils.escape_markdown(m.display_name) for m in self.listeners(state))
            return 'Учитываю вкусы: ' + (names or 'пока никого')
        if action == 'why':
            return radio.reason if radio.current else 'Сейчас ничего не играет.'
        if action == 'reset_radio':
            radio.direction = radio.discovery = radio.seed = ''
            radio.forbidden.clear()
            radio.mode = 'normal'
        elif action == 'exclude':
            artist = (radio.current or {}).get('artist') or (radio.current or {}).get('uploader')
            if not artist:
                return 'У текущего трека не удалось определить исполнителя.'
            radio.forbidden.add(artist.casefold())
        elif action == 'direction':
            radio.direction = value
        elif action == 'discovery':
            radio.discovery = value
        self.dj_invalidate(state)
        return 'Настройки радио обновлены для этой сессии.'

    async def dj_click(self, interaction, guild_id, action, token=None, value=''):
        if not interaction.guild or interaction.guild.id != guild_id:
            return
        await interaction.response.defer(ephemeral=True)
        state = self.state_for(guild_id)
        radio = state.radio
        if token is not None and (token != radio.token or radio.current is None):
            await self.dj_reply(interaction, 'Этот трек уже закончился. Используй новую карточку.')
            return
        target = getattr(getattr(interaction.user, 'voice', None), 'channel', None)
        vc = interaction.guild.voice_client
        if not target or (vc and target != vc.channel) or (not vc and action not in {'radio','mode','mine','likes','station'}):
            await self.dj_reply(interaction, 'Кнопки доступны слушателям моего голосового канала.')
            return
        try:
            if action in {'like', 'dislike'}:
                value = 1 if action == 'like' else -1
                previous = await self.dj_db('vote',guild_id,track_key(radio.current),radio.current_mode,interaction.user.id)
                score = await self.dj_db('rate', guild_id, radio.current, radio.current_mode,
                                         interaction.user.id, radio.token, value)
                text = ('Уже оценено. ' if previous == value else 'Оценка учтена. ') + f'Рейтинг в режиме «{MODES[radio.current_mode]}»: {score}.'
                if score <= 0:
                    self.dj_invalidate(state)
            elif action == 'tag':
                added = await self.dj_db('tag', guild_id, radio.current, value)
                self.dj_invalidate(state)
                text = ('Песня добавлена в коллекцию: ' if added else 'Уже есть в этой коллекции: ') + MODES[value]
            elif action == 'why':
                text = radio.reason
            elif action in {'radio','radio_off','mode','listeners','mine','likes','station'}:
                if action in {'mine','likes'}:
                    value, action = ('по моим лайкам' if action == 'mine' else 'по лайкам'), 'radio'
                text = await self.dj_action(interaction.guild, interaction.user, interaction.channel,
                                            state, action, value)
            else:
                if action == 'toggle_pause':
                    action = 'resume' if vc and vc.is_paused() else 'pause'
                text = await self.dj_transport(state, vc, action, token=token)
            await self.dj_reply(interaction, text)
        except Exception:
            log.exception('DJ button failed')
            await self.dj_reply(interaction, 'Не удалось выполнить действие. Проверь журнал бота.')

    async def dj_transport(self, state, vc, action, token=None):
        async with state.lock:
            if token is not None and (token != state.radio.token or state.radio.current is None):
                return 'Этот трек уже закончился. Используй новую карточку.'
            if action == 'queue':
                rows = ['👤 ' + item[2] for item in list(state.queue._queue)[:15]]
                if state.radio.prepared:
                    rows.append('📻 ' + state.radio.prepared['info'].get('title', 'следующий трек'))
                elif state.radio.candidates:
                    rows.extend('📻 ' + item.get('title', '') for item in list(state.radio.candidates)[:3])
                return 'Сейчас: ' + (state.current or 'тишина') + '\n' + ('\n'.join(rows) or 'Очередь пуста.')
            if action == 'stop':
                state.radio.enabled = False
                state.radio.station = None
                self.dj_invalidate(state)
                state.radio.forbidden.clear()
                state.radio.direction = state.radio.discovery = state.radio.seed = ''
                state.radio.mode = 'normal'
                state.generation += 1
                self.clear_queue(state)
                state.playlist = None
                if vc:
                    vc.stop()
                    await vc.disconnect()
                state.voice = None
                return 'Остановлено, радио выключено, очередь очищена.'
            if action == 'skip':
                state.generation += 1
                if vc:
                    vc.stop()
                return 'Перехожу к следующему треку.'
            if vc and action == 'pause' and vc.is_playing():
                vc.pause()
                state.radio.empty_paused = False
                return 'Пауза.'
            if vc and action == 'resume' and vc.is_paused():
                vc.resume()
                state.radio.empty_paused = False
                return 'Продолжаю.'
            return 'Сейчас нет трека для этого действия.'

    async def dj_next(self, guild_id, state):
        radio = state.radio
        if not radio.enabled or not self.listeners(state) or time.monotonic() < radio.retry_after:
            return None
        revision = radio.revision
        members = self.listeners(state)
        member = members[radio.listener_turn % len(members)]
        radio.listener_turn += 1
        if radio.candidate_owner != member.id:
            radio.candidates.clear()
            radio.candidate_owner = member.id
        mode = radio.mode
        preferred_user = radio.last_requester if radio.seed == 'по моим лайкам' else member.id
        if preferred_user not in {m.id for m in members}:
            preferred_user = member.id
        if radio.seed == 'по лайкам':
            preferred_user = None
        seeds = await self.dj_db('seeds', guild_id, preferred_user, mode, include_tags=radio.seed != 'по моим лайкам')
        known_only = radio.discovery in {'только знакомое', 'только любимое'} or radio.seed in {'по лайкам','по моим лайкам'}
        base = query = ''
        if not radio.candidates:
            probability = 0.15 if radio.discovery in {'больше нового','добавь нового'} else (0.8 if radio.discovery == 'больше знакомого' else 0.5)
            if seeds and (known_only or random.random() < probability):
                radio.candidates.extend(random.sample(seeds, min(3,len(seeds))))
            if not known_only:
                queries = await self.dj_db('queries', guild_id, member.id)
                if not queries:
                    queries = await self.dj_db('queries', guild_id)
                queries = [q for q in queries if not q.startswith(('http://','https://'))]
                if seeds:
                    seed_track = random.choice(seeds)
                    base = seed_track.get('artist') or seed_track['title']
                else:
                    base = random.choice(queries) if queries else ''
                    if not base:
                        known = await self.dj_db('known', guild_id)
                        if known:
                            seed_track = random.choice(known)
                            base = seed_track.get('artist') or seed_track['title']
                if radio.seed and radio.seed not in {'по лайкам','по моим лайкам'}:
                    base = radio.seed
                # Generic mood searches mostly return hour-long compilations.
                # Cold start uses individual song queries; history replaces this
                # fallback as soon as the server has its own requests/preferences.
                query = (' '.join(filter(None, [base, radio.direction or MODE_QUERIES[mode]]))
                         if base else random.choice(STARTER_QUERIES[mode]) + ' песня')
                radio.candidates.extend(await self.dj_io(search_radio, query))
        fallbacks = []
        if not base and radio.seed and radio.seed not in {'по лайкам','по моим лайкам'}:
            base = radio.seed
        if base:
            fallbacks.append(base + ' песня')
        if radio.seed and radio.seed not in {'по лайкам','по моим лайкам'}:
            fallbacks.append(base + ' audio')
        else:
            fallbacks.extend(seed + ' песня' for seed in random.sample(STARTER_QUERIES[mode], 2))
        fallbacks = list(dict.fromkeys(q for q in fallbacks if q != query))[:2]
        for attempt in range(1 + (0 if known_only else len(fallbacks))):
            if attempt:
                radio.candidates.extend(await self.dj_io(search_radio, fallbacks[attempt - 1]))
            recent = await self.dj_db('recent', guild_id)
            eligible, weights = [], []
            checked = len(radio.candidates)
            while radio.candidates:
                info = radio.candidates.popleft()
                score = await self.dj_db('score', guild_id, track_key(info), mode)
                if revision != radio.revision or not radio.enabled:
                    return None
                if radio_allowed(info, recent, score, radio.forbidden):
                    eligible.append(info)
                    weights.append(score)
            log.info('radio_candidates guild=%s mode=%s pass=%s checked=%s eligible=%s',
                     guild_id, mode, attempt + 1, checked, len(eligible))
            if eligible:
                chosen = random.choices(range(len(eligible)), weights=weights, k=1)[0]
                info = eligible.pop(chosen)
                radio.candidates.extend(eligible)
                return {'candidate': info, 'reason': f'{MODES[mode]}; подборка для {member.display_name}. '
                        + ('База: оценки и отмеченные коллекции.' if seeds else 'База: музыкальные заявки или стартовая подборка.'),
                        'revision': revision}
        radio.retry_after = time.monotonic() + 30
        if radio.channel:
            text = ('В этой коллекции пока нет доступных песен без повторов. Нажми «Радио» '
                    'для общей подборки или оцени новые песни.' if known_only else
                    'Радио включено, но три варианта поиска не дали доступной песни до 5 минут без повторов. '
                    'Попробую снова через 30 секунд; можно сменить режим или заказать трек.')
            await self.say(radio.channel, text)
        return None

    def dj_prefetch(self, guild_id, state):
        radio = state.radio
        if not radio.enabled or radio.preparing or radio.prepared:
            return
        async def prepare():
            from bot import extract, DiagnosticPCM, BufferedPCM
            source = None
            item = await self.dj_next(guild_id, state)
            if not item:
                return
            candidate = item['candidate']
            info = await self.dj_io(extract, candidate.get('webpage_url') or candidate['title'])
            score = await self.dj_db('score', guild_id, track_key(info), radio.mode)
            recent = await self.dj_db('recent', guild_id)
            if not (item['revision'] == radio.revision and radio.enabled and
                    radio_allowed(info, recent, score, radio.forbidden)):
                if item['revision'] != radio.revision or not radio.enabled:
                    return
                raise ValueError('Radio candidate failed final eligibility check')
            # Only automatic playback is preloaded. During a radio song open the
            # next decoder close to its end, avoiding a long-lived blocked stream.
            while radio.current and radio.automatic and state.audio:
                duration = radio.current.get('duration') or 0
                if duration - state.audio.frames / 50 <= 12:
                    break
                await asyncio.sleep(0.5)
            if item['revision'] != radio.revision or not radio.enabled:
                return
            try:
                source = DiagnosticPCM(info['url'], playback_id=f'radio-prefetch-{uuid.uuid4().hex[:8]}',
                    private_media=True,
                    before_options='-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -rw_timeout 15000000',
                    options='-vn -loglevel warning')
                first = await asyncio.wait_for(asyncio.to_thread(source.read), timeout=12)
                if not first:
                    raise ValueError('Prepared radio stream has no audio frames')
                radio.prepared = item | {'info': info, 'at': time.monotonic(),
                                         'source': BufferedPCM(source, first)}
                source = None
            finally:
                if source:
                    source.cleanup()
        async def run():
            try:
                from bot import UserMediaError, unavailable_result
                for attempt in range(3):
                    try:
                        await prepare()
                        return
                    except (UserMediaError, ValueError):
                        if attempt == 2:
                            raise
                    except yt_dlp.utils.DownloadError as error:
                        if not unavailable_result(error) or attempt == 2:
                            raise
            except Exception as error:
                log.warning('Radio prefetch failed: %s', type(error).__name__)
                radio.retry_after = time.monotonic() + 10
            finally:
                if radio.preparing is asyncio.current_task():
                    radio.preparing = None
        radio.preparing = self.dj_task(run(), private_media=True)

    async def dj_card(self, guild_id, state, info, automatic, reason):
        radio = state.radio
        radio.current = public_track(info)
        radio.current_mode = radio.mode
        radio.token = uuid.uuid4().hex[:16]
        radio.reason = reason
        radio.automatic = automatic
        channel = self.get_channel(DJ_CHANNEL_ID)
        if not channel or channel.guild.id != guild_id:
            channel = radio.channel
        if not channel:
            return
        embed = discord.Embed(title=str(info.get('title', 'Трек'))[:256],
                              description=reason[:1000], colour=0x8B5CF6)
        url = radio.current.get('webpage_url')
        if url and url.startswith(('https://','http://')):
            embed.url = url
        embed.add_field(name='Режим', value='📡 Онлайн-радио' if info.get('station') else MODES[radio.mode])
        duration = info.get('duration')
        embed.add_field(name='Длительность', value='Прямой эфир' if info.get('station') else
                        (f'{int(duration)//60}:{int(duration)%60:02}' if duration else 'неизвестна'))
        try:
            async with self.dj_post_lock:
                await self.dj_delete(radio.card)
                radio.card = None
                await self.dj_delete(self.dj_status_message)
                self.dj_status_message = None
                radio.card = await channel.send(embed=embed, view=Controls(self, guild_id, radio.token, station=bool(info.get('station'))))
        except discord.HTTPException:
            log.warning('Could not send DJ track card')

    async def dj_empty_check(self, state):
        radio, vc = state.radio, state.voice
        if not vc or not vc.is_connected():
            return
        if self.listeners(state):
            radio.empty_since = None
            if radio.empty_paused and vc.is_paused():
                vc.resume()
            radio.empty_paused = False
            return
        if radio.empty_since is None:
            radio.empty_since = time.monotonic()
        if vc.is_playing():
            vc.pause()
            radio.empty_paused = True
        if time.monotonic() - radio.empty_since >= 300:
            await self.dj_transport(state, vc, 'stop')

    async def dj_watch(self):
        while True:
            await asyncio.sleep(2)
            for state in list(self.states.values()):
                if state.voice:
                    try:
                        await self.dj_empty_check(state)
                    except Exception:
                        log.exception('Radio empty-channel check failed')
