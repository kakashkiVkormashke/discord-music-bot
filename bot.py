import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import discord
import yt_dlp
from dotenv import load_dotenv

load_dotenv()
from dj import DJMixin, Radio, DJ_CHANNEL_ID, MediaProviderLogger, radio_allowed
from dj_store import track_key
from stations import STATIONS, station_info
from radio_audio import RadioMixer
from pult import PultMixin, BOT_ID as PULT_BOT_ID
DEFAULT_CHANNEL_ID = int(os.getenv('TEXT_CHANNEL_ID', '1429229290540503061'))
CHANNEL_CONFIG_PATH = Path(os.getenv('CHANNEL_CONFIG_PATH', 'channels.json'))
CHANNEL_NAME_SUFFIX = os.getenv('CHANNEL_NAME_SUFFIX', '_ms').strip().lower() or '_ms'
PLAYLIST_BATCH_SIZE = max(1, min(int(os.getenv('PLAYLIST_BATCH_SIZE', '25')), 50))
PLAYLIST_MAX_ITEMS = max(PLAYLIST_BATCH_SIZE, int(os.getenv('PLAYLIST_MAX_ITEMS', '300')))
QUEUE_MAX_SIZE = 50
log = logging.getLogger('music')
BUILD = 'pcm-dj-stations-20261212'
DAVEY_VERSION = version('davey')
try:
    EJS_VERSION = version('yt-dlp-ejs')
except PackageNotFoundError:
    EJS_VERSION = 'не установлен'


def safe_diagnostic(text):
    """Keep useful HTTP/codec errors while hiding signed media URLs."""
    return re.sub(r'https?://[^\s\'"<>]+', '<media-url>', str(text), flags=re.I)[-2000:]


class _PrivateTrackTitle(str):
    """Preserve the exact title while withholding private playback diagnostics."""


def _private_media_callback(callback):
    def finished(error):
        try:
            callback(error)
        except Exception as exc:
            # discord.py otherwise logs the callback exception with the full
            # original playback exception chained to it.
            log.warning('stage=media_callback_failed reason=%s', type(exc).__name__)
    return finished


class DiagnosticPCM(discord.FFmpegPCMAudio):
    """The existing PCM output with counters and captured FFmpeg stderr."""

    def __init__(self, url, *, playback_id, **kwargs):
        self._diagnostic_private = kwargs.pop('private_media', False)
        self.playback_id = playback_id
        self.frames = 0
        self.started = time.monotonic()
        self.last_frame = None
        self._diagnostic_closed = False
        self._diagnostic_lock = threading.Lock()
        self._diagnostic_errors = None
        try:
            self._diagnostic_errors = tempfile.TemporaryFile(mode='w+b')
        except OSError:
            if self._diagnostic_private:
                log.warning('Cannot capture private FFmpeg stderr; discarding it')
                self._diagnostic_errors = open(os.devnull, 'w+b')
            else:
                log.warning('Cannot capture FFmpeg stderr; using container stderr')
        try:
            super().__init__(url, stderr=self._diagnostic_errors, **kwargs)
        except BaseException:
            self.cleanup()
            raise
        log.info('audio_open id=%s pid=%s', playback_id, self._process.pid)

    def read(self):
        frame = super().read()
        if frame:
            self.frames += 1
            self.last_frame = time.monotonic()
            if self.frames == 1:
                log.info('audio_first_frame id=%s bytes=%s after=%.2fs',
                         self.playback_id, len(frame), self.last_frame - self.started)
        return frame

    def error_tail(self):
        errors = self._diagnostic_errors
        if errors is None or errors.closed:
            return ''
        # Called after the FFmpeg child has stopped.
        position = errors.tell()
        try:
            errors.seek(0, os.SEEK_END)
            size = errors.tell()
            if self._diagnostic_private:
                return 'stage=decoder_diagnostic reason=ffmpeg' if size else ''
            errors.seek(max(0, size - 2000))
            return safe_diagnostic(errors.read().decode('utf-8', errors='replace')).strip()
        finally:
            errors.seek(position)

    def cleanup(self):
        lock = getattr(self, '_diagnostic_lock', None)
        if lock is None or not lock.acquire(blocking=False):
            return
        try:
            if self._diagnostic_closed:
                return
            self._diagnostic_closed = True
            process = getattr(self, '_process', None)
            try:
                super().cleanup()
            except Exception as error:
                if not self._diagnostic_private:
                    raise
                log.warning('stage=decoder_cleanup_failed reason=%s', type(error).__name__)
            finally:
                tail = self.error_tail()
                code = process.poll() if hasattr(process, 'poll') else None
                log.info('audio_closed id=%s frames=%s returncode=%s elapsed=%.2fs',
                         self.playback_id, self.frames, code, time.monotonic() - self.started)
                if tail:
                    log.warning('ffmpeg_stderr id=%s: %s', self.playback_id, tail)
                if self._diagnostic_errors is not None:
                    self._diagnostic_errors.close()
        finally:
            lock.release()


class BufferedPCM(discord.AudioSource):
    """One verified PCM frame plus the already-open radio decoder."""
    def __init__(self, source, first_frame):
        self.source = source
        self.first_frame = first_frame
        self.frames = 0
        self.last_frame = None

    def read(self):
        if self.first_frame:
            frame, self.first_frame = self.first_frame, None
        else:
            frame = self.source.read()
        if frame:
            self.frames += 1
            self.last_frame = time.monotonic()
        return frame

    def is_opus(self):
        return False

    def cleanup(self):
        self.source.cleanup()


def parse(text):
    text = text.strip()
    normalized = ' '.join(text.lower().replace('ё', 'е').split()).rstrip('!.?')
    commands = {
        'skip': {'следующий', 'включи следующий', 'следующий трек', 'пропусти', 'скип'},
        'stop': {'стоп', 'останови музыку', 'останови', 'выключи музыку'},
        'pause': {'пауза', 'поставь на паузу'},
        'resume': {'продолжи', 'продолжи музыку', 'сними с паузы'},
        'queue': {'очередь', 'покажи очередь'},
        'diagnostics': {'диагностика', 'статус бота'},
        'playlist_next': {'дальше', 'еще', 'ещё', 'следующие', 'следующая пачка', 'загрузи дальше', 'докинь плейлист'},
    }
    for action, phrases in commands.items():
        if normalized in phrases:
            return action, ''
    query = re.sub(r'^(включи|поставь|найди)\s+', '', text, flags=re.I).strip()
    return 'play', query


def is_url(text):
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    return parsed.scheme in {'http', 'https'} and bool(parsed.netloc)


def should_probe_playlist(query):
    if not is_url(query):
        return False
    parsed = urlparse(query)
    if 'list' in parse_qs(parsed.query, keep_blank_values=True):
        return True
    host = (parsed.hostname or '').lower()
    if host in {'youtu.be', 'www.youtu.be'} and parsed.path.strip('/'):
        return False
    if host in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'}:
        if parsed.path == '/watch' or parsed.path.startswith(('/shorts/', '/live/', '/embed/', '/v/')):
            return False
    # Keep playlists/collections from other sites and YouTube channels working.
    return True


def ydl_options(**extra):
    options = {
        'quiet': True,
        'logger': MediaProviderLogger(log),
        'socket_timeout': 20,
        'retries': 2,
        'extractor_retries': 2,
        'js_runtimes': {'deno': {}},
    }
    options.update(extra)
    return options


class UserMediaError(ValueError):
    """A message that can be shown directly to the requester."""


def unavailable_result(error):
    text = str(error).lower()
    return any(phrase in text for phrase in (
        'confirm your age', 'age-restricted', 'age restricted',
        'this video is not available', 'video unavailable', 'private video',
        'video has been removed', 'not made this video available in your country',
    ))


def extract_target(target):
    with yt_dlp.YoutubeDL(ydl_options(format='bestaudio/best', noplaylist=True)) as ydl:
        info = ydl.extract_info(target, download=False)
        if info and 'entries' in info:
            info = next((entry for entry in info['entries'] if entry), None)
        if not info or not info.get('url'):
            raise ValueError('Ничего не найдено. Попробуй другое название или ссылку.')
        return info


def search_alternatives(query):
    with yt_dlp.YoutubeDL(ydl_options(extract_flat=True, noplaylist=True, playlistend=3)) as ydl:
        info = ydl.extract_info('ytsearch3:' + query, download=False)
        return [entry for entry in ((info or {}).get('entries') or []) if entry][:3]


def extract(query):
    direct = is_url(query)
    target = query if direct else 'ytsearch1:' + query
    try:
        return extract_target(target)
    except yt_dlp.utils.DownloadError as error:
        if not unavailable_result(error):
            raise
        if direct:
            if any(word in str(error).lower() for word in ('confirm your age', 'age-restricted', 'age restricted')):
                raise UserMediaError('Этот ролик требует входа в аккаунт YouTube с подтверждённым возрастом. '
                                     'Напиши название трека — попробую другую доступную версию.') from error
            raise UserMediaError('Этот ролик недоступен. Напиши название трека для поиска другой версии.') from error
        match = re.search(r'\[youtube\]\s+([A-Za-z0-9_-]+):', str(error))
        failed_id = match.group(1) if match else None
    candidates = search_alternatives(query)
    seen = set()
    attempts = 0
    for index, entry in enumerate(candidates):
        if (failed_id is not None and entry.get('id') == failed_id) or (failed_id is None and index == 0):
            continue
        candidate = entry_to_query(entry)
        if not candidate or not is_url(candidate) or candidate in seen:
            continue
        seen.add(candidate)
        if entry.get('availability') in {'private', 'premium_only', 'subscriber_only'}:
            continue
        attempts += 1
        try:
            result = extract_target(candidate)
            log.info('search_alternative_selected attempt=%s', attempts)
            return result
        except yt_dlp.utils.DownloadError as error:
            if not unavailable_result(error):
                raise
        if attempts >= 2:
            break
    raise UserMediaError('Первые результаты поиска недоступны без авторизации. '
                         'Уточни исполнителя или пришли ссылку на другую версию трека.')


def entry_to_query(entry):
    webpage_url = entry.get('webpage_url')
    if webpage_url:
        return webpage_url
    url = entry.get('url')
    if url and is_url(url):
        return url
    if entry.get('ie_key') == 'Youtube' and entry.get('id'):
        return 'https://www.youtube.com/watch?v=' + entry['id']
    if url:
        return url
    title = entry.get('title')
    if title:
        return title
    return None


def extract_playlist(query):
    if not is_url(query):
        return None
    with yt_dlp.YoutubeDL(ydl_options(extract_flat=True, noplaylist=False, playlistend=PLAYLIST_MAX_ITEMS)) as ydl:
        info = ydl.extract_info(query, download=False)
    entries = [entry for entry in (info or {}).get('entries') or [] if entry]
    if not entries:
        return None
    items = []
    seen = set()
    for entry in entries[:PLAYLIST_MAX_ITEMS]:
        item_query = entry_to_query(entry)
        if not item_query or item_query in seen:
            continue
        seen.add(item_query)
        title = entry.get('title') or item_query
        items.append((item_query, title))
    if not items:
        return None
    title = (info or {}).get('title') or 'плейлист'
    return {'title': title, 'items': items}


def channel_config_candidates():
    candidates = [CHANNEL_CONFIG_PATH]
    if not CHANNEL_CONFIG_PATH.is_absolute():
        candidates.append(Path('/tmp') / CHANNEL_CONFIG_PATH.name)
    else:
        candidates.append(Path('/tmp/channels.json'))
    unique = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return unique


@dataclass
class PlaylistSession:
    title: str
    items: list[tuple[str, str]]
    offset: int = 0


@dataclass
class GuildState:
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=QUEUE_MAX_SIZE))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    request_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    manual_pending: int = 0
    voice: discord.VoiceClient | None = None
    worker: asyncio.Task | None = None
    generation: int = 0
    current: str | None = None
    playlist: PlaylistSession | None = None
    stage: str = 'ожидание'
    audio: DiagnosticPCM | None = None
    radio: Radio = field(default_factory=Radio)


class MusicBot(PultMixin, DJMixin, discord.Client):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.voice_states = True
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.states = {}
        self.channels = self.load_channels()
        self.init_dj()
        self.init_pult()

    async def setup_hook(self):
        self.dj_task(self.dj_watch())

    def load_channels(self):
        for path in channel_config_candidates():
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                log.info('Loaded channel config from %s', path)
                return {int(guild_id): int(channel_id) for guild_id, channel_id in data.items()}
            except (OSError, ValueError, TypeError):
                log.warning('Could not read %s; trying next channel config path', path)
        return {}

    def save_channels(self):
        data = {str(guild_id): channel_id for guild_id, channel_id in self.channels.items()}
        text = json.dumps(data, ensure_ascii=False, indent=2)
        last_error = None
        for path in channel_config_candidates():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding='utf-8')
                log.info('Saved channel config to %s', path)
                return path
            except OSError as error:
                last_error = error
                log.warning('Could not save channel config to %s: %s', path, error)
        raise last_error or OSError('Could not save channel config')

    def is_auto_music_channel(self, channel):
        return isinstance(channel, discord.TextChannel) and channel.name.lower().endswith(CHANNEL_NAME_SUFFIX)

    def should_handle_channel(self, channel):
        # _ms requests remain active even when lool configured another channel.
        if self.is_auto_music_channel(channel):
            return True
        configured = self.channels.get(channel.guild.id)
        if configured is not None:
            return channel.id == configured
        if self.is_auto_music_channel(channel):
            return True
        return channel.id == DEFAULT_CHANNEL_ID

    def state_for(self, guild_id):
        state = self.states.get(guild_id)
        if state is None:
            state = GuildState()
            state.worker = asyncio.create_task(self.player(guild_id, state))
            self.states[guild_id] = state
        return state

    async def say(self, channel, text):
        try:
            if getattr(channel, 'id', None) == DJ_CHANNEL_ID:
                await self.dj_status(channel, text)
            else:
                await channel.send(text[:1900])
        except discord.HTTPException:
            log.warning('Could not send status message')

    async def on_ready(self):
        log.info('build=%s Connected as %s; default_channel=%s; channel_suffix=%s; configured_guilds=%s; discord=%s; yt_dlp=%s; ejs=%s; davey=%s',
                 BUILD, self.user, DEFAULT_CHANNEL_ID, CHANNEL_NAME_SUFFIX, len(self.channels),
                 discord.__version__, yt_dlp.version.__version__, EJS_VERSION, DAVEY_VERSION)
        self.dj_task(self.dj_boot())

    def apply_skip(self, state, vc):
        """Apply the existing skip effect; callers hold state.lock."""
        state.generation += 1
        if vc:
            vc.stop()

    @staticmethod
    def private_track_title(query):
        return _PrivateTrackTitle(query)

    def queue_manual_track(self, state, channel, query):
        """Use the ordinary manual-track queue operation under state.lock."""
        state.queue.put_nowait((channel, query, query))
        # Manual requests can repeat freely and always precede the radio buffer.
        self.dj_invalidate(state)

    async def record_manual_request(self, guild_id, request_id, actor_id, query):
        await self.dj_db('request', guild_id, request_id, actor_id, query)

    async def acknowledge_manual_track(self, channel, query):
        await self.say(channel, 'Добавлено: ' + discord.utils.escape_markdown(query))

    def yield_live_station_for_relay(self, state, vc):
        """Yield an actual live station only after an admitted relay is queued."""
        if vc is None or state.voice is not vc or not state.radio.playing_station:
            return
        try:
            if vc.is_playing() or vc.is_paused():
                vc.stop()
                # Do not cancel unrelated in-flight playlist probes. Also avoid
                # a second stop by an ordinary request before the audio callback.
                state.radio.playing_station = False
        except Exception as error:
            log.warning('stage=station_yield_unconfirmed reason=%s', type(error).__name__)

    def clear_queue(self, state):
        while not state.queue.empty():
            state.queue.get_nowait()
            state.queue.task_done()

    def enqueue_playlist_batch(self, state, channel):
        if not state.playlist:
            return 0, 0
        free_slots = state.queue.maxsize - state.queue.qsize()
        if free_slots <= 0:
            return 0, len(state.playlist.items) - state.playlist.offset
        amount = min(PLAYLIST_BATCH_SIZE, free_slots, len(state.playlist.items) - state.playlist.offset)
        start = state.playlist.offset
        for item_query, title in state.playlist.items[start:start + amount]:
            state.queue.put_nowait((channel, item_query, title))
        state.playlist.offset += amount
        if amount:
            self.dj_invalidate(state)
        left = len(state.playlist.items) - state.playlist.offset
        return amount, left

    async def configure_channel(self, message, parts):
        perms = message.author.guild_permissions
        if not (perms.manage_guild or perms.administrator):
            await self.say(message.channel, 'Настраивать канал может только участник с Manage Server или Administrator.')
            return
        if len(parts) != 2 or not parts[1].isdigit():
            await self.say(message.channel, 'Формат: lool channel_id')
            return
        channel_id = int(parts[1])
        channel = message.guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            await self.say(message.channel, 'Не вижу текстовый канал с таким ID на этом сервере.')
            return
        self.channels[message.guild.id] = channel_id
        try:
            saved_to = self.save_channels()
        except OSError:
            await self.say(message.channel, f'Канал применён до перезапуска, но файл настройки сохранить не получилось. Можно не использовать lool: просто назови музыкальный канал с окончанием {CHANNEL_NAME_SUFFIX}.')
            return
        await self.say(message.channel, f'Готово. На этом сервере слушаю только <#{channel_id}>. Настройка сохранена в {saved_to}.')

    async def on_message(self, message):
        if (self.pult_enabled and message.guild and message.author.bot and
                getattr(message.author, 'id', None) == PULT_BOT_ID):
            return await self.handle_pult(message)
        if message.author.bot or not message.guild:
            return
        text = message.content.strip()
        if text.lower().startswith('lool'):
            return await self._on_message(message)
        is_dj = getattr(message.channel, 'id', None) == DJ_CHANNEL_ID
        if not is_dj and not self.should_handle_channel(message.channel):
            return
        from dj import parse_dj
        action, _ = parse(text)
        manual = action == 'play' and not (is_dj and parse_dj(text))
        if is_dj and not re.match(r'^поставь\s+', text, re.I):
            manual = False
        if not manual:
            return await self._on_message(message)
        state = self.state_for(message.guild.id)
        state.manual_pending += 1
        requester_channel = getattr(getattr(message.author, 'voice', None), 'channel', None)
        if (state.manual_pending == 1 and state.radio.playing_station and state.voice and
                requester_channel == state.voice.channel):
            state.generation += 1
            state.voice.stop()
        try:
            async with state.request_lock:
                await self._on_message(message)
        finally:
            state.manual_pending -= 1

    async def _on_message(self, message):
        if message.author.bot or not message.guild:
            return
        text = message.content.strip()
        if not text:
            return

        parts = text.split()
        if parts and parts[0].lower() == 'lool':
            await self.configure_channel(message, parts)
            return

        is_dj = getattr(message.channel, 'id', None) == DJ_CHANNEL_ID
        if not is_dj and not self.should_handle_channel(message.channel):
            return

        if is_dj and await self.dj_command(message):
            return

        state = self.state_for(message.guild.id)
        action, query = parse(text)
        if is_dj and action == 'play' and not re.match(r'^поставь\s+', text, re.I):
            return
        if action == 'diagnostics':
            vc = message.guild.voice_client
            voice = getattr(message.guild.me, 'voice', None)
            audio = state.audio
            frames = audio.frames if audio else 0
            age = time.monotonic() - audio.last_frame if audio and audio.last_frame else None
            stage = 'аудиокадры получены' if frames else state.stage
            await self.say(message.channel, f'Версия: {BUILD}\n'
                           f'discord.py: {discord.__version__}; davey: {DAVEY_VERSION}\n'
                           f'yt-dlp: {yt_dlp.version.__version__}; ejs: {EJS_VERSION}\n'
                           f'Этап: {stage}\n'
                           f'Голос подключён: {bool(vc and vc.is_connected())}\n'
                           f'Плеер запущен: {bool(vc and vc.is_playing())}\n'
                           f'Пауза: {bool(vc and vc.is_paused())}\n'
                           f'Получено аудиокадров: {frames}\n'
                           f'Последний кадр: {round(age, 1) if age is not None else "нет"} сек назад\n'
                           f'Сервер заглушил бота: {getattr(voice, "mute", None)}\n'
                           f'Микрофон бота выключен: {getattr(voice, "self_mute", None)}\n'
                           f'Говорить запрещено (suppress): {getattr(voice, "suppress", None)}')
            return
        log.info('request guild=%s action=%s', message.guild.id, action)
        request_generation = state.generation
        playlist = None
        if action == 'play' and query and should_probe_playlist(query):
            probe_started = time.monotonic()
            log.info('playlist_probe_start guild=%s', message.guild.id)
            try:
                playlist = await asyncio.to_thread(extract_playlist, query)
            except Exception as error:
                log.warning('Playlist extraction failed in guild %s: %s', message.guild.id, type(error).__name__)
            finally:
                log.info('playlist_probe_done guild=%s elapsed=%.2fs', message.guild.id,
                         time.monotonic() - probe_started)

        async with state.lock:
            if action == 'play' and request_generation != state.generation:
                await self.say(message.channel, 'Запрос отменён остановкой или переключением воспроизведения.')
                return
            member_voice = getattr(message.author, 'voice', None)
            target = member_voice.channel if member_voice else None
            if not isinstance(target, discord.VoiceChannel):
                await self.say(message.channel, 'Сначала зайди в обычный голосовой канал.')
                return
            vc = message.guild.voice_client
            if vc and vc.channel != target:
                await self.say(message.channel, 'Зайди в мой голосовой канал, чтобы заказать трек или управлять музыкой.')
                return
            state.voice = vc
            if action == 'queue':
                upcoming = [item[2] for item in list(state.queue._queue)]
                tail = ''
                if state.playlist:
                    left = len(state.playlist.items) - state.playlist.offset
                    tail = f'\nПлейлист: {state.playlist.title}, осталось не загружено: {left}'
                await self.say(message.channel, 'Сейчас: ' + (state.current or 'тишина') + '\nОчередь:\n' + ('\n'.join(upcoming[:15]) or 'пуста') + tail)
                return
            if action == 'stop':
                state.radio.enabled = False
                state.radio.station = None
                self.dj_invalidate(state)
                state.radio.forbidden.clear()
                state.radio.seed = state.radio.direction = state.radio.discovery = ''
                state.radio.mode = 'normal'
                state.generation += 1
                self.clear_queue(state)
                state.current = None
                state.playlist = None
                if vc:
                    vc.stop()
                    await vc.disconnect()
                state.voice = None
                await self.say(message.channel, 'Остановлено, очередь очищена.')
                return
            if action == 'skip':
                self.apply_skip(state, vc)
                await self.say(message.channel, 'Перехожу к следующему треку.')
                return
            if action == 'playlist_next':
                added, left = self.enqueue_playlist_batch(state, message.channel)
                if added:
                    await self.say(message.channel, f'Докинул из плейлиста: {added}. Осталось не загружено: {left}.')
                elif state.playlist:
                    await self.say(message.channel, 'Очередь заполнена или плейлист уже закончился.')
                else:
                    await self.say(message.channel, 'Сначала скинь ссылку на плейлист.')
                return
            if action in {'pause', 'resume'}:
                if vc and action == 'pause' and vc.is_playing():
                    vc.pause()
                    await self.say(message.channel, 'Пауза.')
                elif vc and action == 'resume' and vc.is_paused():
                    vc.resume()
                    await self.say(message.channel, 'Продолжаю.')
                else:
                    await self.say(message.channel, 'Сейчас нет трека для этого действия.')
                return
            if not query or len(query) > 500:
                await self.say(message.channel, 'Напиши название или ссылку длиной до 500 символов.')
                return
            if state.queue.full():
                await self.say(message.channel, f'Очередь заполнена ({QUEUE_MAX_SIZE} запросов).')
                return
            if not vc or not vc.is_connected():
                try:
                    state.voice = await target.connect(timeout=30, self_deaf=True)
                except (discord.DiscordException, asyncio.TimeoutError):
                    await self.say(message.channel, 'Не удалось подключиться. Проверь мои права Connect и Speak.')
                    return
            if playlist:
                state.playlist = PlaylistSession(playlist['title'], playlist['items'])
                added, left = self.enqueue_playlist_batch(state, message.channel)
                await self.say(message.channel, f'Плейлист найден: {discord.utils.escape_markdown(state.playlist.title)}. Добавил {added} треков, осталось не загружено: {left}. Напиши «дальше», чтобы докинуть следующую порцию.')
                return
            self.queue_manual_track(state, message.channel, query)
            try:
                await self.record_manual_request(message.guild.id, message.id, message.author.id, query)
            except Exception:
                log.exception('Could not save request seed; playback will continue')
            await self.acknowledge_manual_track(message.channel, query)

    async def player(self, guild_id, state):
        while True:
            automatic = False
            online = None
            continuing = False
            ready = None
            reason = 'Ручная заявка — приоритет перед радио.'
            transition = state.radio.transition
            can_continue = (state.radio.mixer and not state.radio.mixer.closed and transition and
                            transition['revision'] == state.radio.revision and state.radio.enabled and
                            state.queue.empty() and not state.manual_pending)
            if state.radio.mixer and not can_continue:
                if state.voice:
                    state.voice.stop()
                state.radio.mixer.cleanup()
                state.radio.mixer = None
                state.radio.transition = None
            # Radio never occupies the manual queue. A new _ms request wins even
            # while the next automatic track is being searched or prepared.
            if can_continue:
                ready = transition
                state.radio.transition = None
                automatic = continuing = True
                channel = state.radio.channel
                query = ready['info'].get('webpage_url') or ready['info']['title']
                label, reason = ready['info']['title'], ready['reason']
            elif not state.queue.empty():
                channel, query, label = state.queue.get_nowait()
            elif (state.radio.station and not state.manual_pending and self.listeners(state) and
                    time.monotonic() >= state.radio.retry_after):
                online = state.radio.station
                channel = state.radio.channel
                query = online
                label = STATIONS[online][0]
                reason = '📡 Прямой эфир станции. Ручные заявки прерывают эфир; после очереди он возобновится.'
            elif state.radio.enabled and not state.manual_pending:
                self.dj_prefetch(guild_id, state)
                if not state.radio.prepared or not self.listeners(state):
                    await asyncio.sleep(0.1)
                    continue
                ready = state.radio.prepared
                state.radio.prepared = None
                if ready['revision'] != state.radio.revision:
                    if ready.get('source'):
                        ready['source'].cleanup()
                    continue
                channel = state.radio.channel
                query = ready['info'].get('webpage_url') or ready['info']['title']
                label = ready['info']['title']
                reason = ready['reason']
                automatic = True
            else:
                await asyncio.sleep(0.1)
                continue
            version = state.generation
            vc = state.voice
            state.current = label
            source = ready.get('source') if ready and not continuing else None
            # DJ seeds can have come from the persisted relay history, where
            # the title is plain text. Treat derived decoder diagnostics likewise.
            private_media = automatic or isinstance(query, _PrivateTrackTitle)
            playback_id = f'{"media" if private_media else guild_id}-{time.monotonic_ns()}'
            started = time.monotonic()
            try:
                state.stage = 'поиск аудио'
                if ready and time.monotonic() - ready['at'] >= 600 and source:
                    source.cleanup()
                    source = None
                log.info('extract_start id=%s kind=%s', playback_id, 'url' if is_url(query) else 'search')
                if online:
                    info = await self.dj_io(station_info, online)
                else:
                    info = ready['info'] if ready and time.monotonic() - ready['at'] < 600 else await asyncio.to_thread(extract, query)
                if private_media:
                    log.info('extract_done id=%s elapsed=%.2fs', playback_id, time.monotonic() - started)
                else:
                    log.info('extract_done id=%s elapsed=%.2fs format=%s protocol=%s',
                             playback_id, time.monotonic() - started, info.get('format_id'), info.get('protocol'))
                async with state.lock:
                    if version != state.generation or vc is not state.voice or not vc or not vc.is_connected():
                        continue
                    if online and (state.radio.station != online or state.manual_pending or not state.queue.empty()):
                        continue
                    if automatic:
                        score = await self.dj_db('score', guild_id, track_key(info), state.radio.mode)
                        recent = await self.dj_db('recent', guild_id)
                        if (not state.queue.empty() or state.manual_pending or not state.radio.enabled or
                                ready['revision'] != state.radio.revision or
                                not radio_allowed(info, recent, score, state.radio.forbidden)):
                            continue
                    done = asyncio.get_running_loop().create_future()
                    loop = asyncio.get_running_loop()

                    def finish(error, future=done):
                        if not future.done():
                            future.set_result(error)

                    if continuing:
                        mixer = state.radio.mixer
                        mixer.set_future(done)
                        state.audio = mixer
                    else:
                        source = source or DiagnosticPCM(
                            info['url'], playback_id=playback_id, private_media=private_media,
                            before_options='-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -rw_timeout 15000000',
                            options='-vn -loglevel warning')
                        if automatic and (info.get('duration') or 0) > 6:
                            def transitioned(item, radio=state.radio):
                                radio.transition = item
                            mixer = RadioMixer(source, info, claim_next=lambda: self.dj_claim_audio(state),
                                               on_transition=transitioned, loop=loop)
                            mixer.set_future(done)
                            state.radio.mixer = mixer
                            state.audio = mixer
                            vc.play(mixer, after=_private_media_callback(mixer.audio_finished))
                        else:
                            state.audio = source
                            def after(error, callback=finish, event_loop=loop):
                                event_loop.call_soon_threadsafe(callback, error)
                            vc.play(source, after=_private_media_callback(after) if private_media else after)
                    state.stage = 'чтение аудиопотока'
                    source = None
                    state.current = info.get('title', label or query)
                    state.radio.playing_station = bool(online)
                try:
                    if not online:
                        await self.dj_db('remember', guild_id, info, played=True)
                    await self.dj_card(guild_id, state, info, automatic, reason)
                except Exception:
                    if private_media:
                        log.warning('stage=metadata_error reason=private_media')
                    else:
                        log.exception('DJ metadata/card failed; audio will continue')
                if automatic:
                    self.dj_prefetch(guild_id, state)
                if getattr(channel, 'id', None) != DJ_CHANNEL_ID:
                    await self.say(channel, 'Играет: ' + discord.utils.escape_markdown(state.current or query))
                error = await done
                if error:
                    detail = type(error).__name__ if private_media else safe_diagnostic(error)
                    log.warning('audio_error id=%s: %s', playback_id, detail)
                    await self.say(channel, 'Поток прервался. Перехожу к следующему запросу.')
            except asyncio.CancelledError:
                raise
            except Exception as error:
                detail = 'private_media' if private_media else safe_diagnostic(error)
                log.warning('Playback failed id=%s: %s: %s', playback_id, type(error).__name__, detail)
                if version == state.generation:
                    await self.say(channel, str(error) if isinstance(error, UserMediaError) else
                                   'Не удалось воспроизвести запрос. Попробуй другое название или ссылку; если повторяется — проверь журнал сервера и обнови yt-dlp.')
            finally:
                if source:
                    source.cleanup()
                state.current = None
                state.stage = 'ожидание'
                state.audio = None
                state.radio.current = None
                state.radio.token = ''
                state.radio.playing_station = False
                if online and state.radio.station == online and not state.manual_pending and state.queue.empty():
                    state.radio.retry_after = time.monotonic() + 3
                if not automatic and not online:
                    state.queue.task_done()

    async def on_voice_state_update(self, member, before, after):
        if self.user and member.id != self.user.id:
            guild = getattr(member, 'guild', None)
            state = self.states.get(guild.id) if guild else None
            if (state and state.voice and before.channel != after.channel and
                    state.voice.channel in (before.channel, after.channel)):
                self.dj_invalidate(state)
                await self.dj_empty_check(state)
            return
        if member.id != self.user.id or not before.channel or after.channel is not None:
            return
        state = self.states.get(before.channel.guild.id)
        if not state:
            return
        state.generation += 1
        state.radio.enabled = False
        state.radio.station = None
        self.dj_invalidate(state)
        self.clear_queue(state)
        if state.voice:
            state.voice.stop()
        state.voice = None

    async def close(self):
        for state in self.states.values():
            state.radio.enabled = False
            state.radio.station = None
            self.dj_invalidate(state)
            if state.radio.mixer:
                state.radio.mixer.cleanup()
        for task in list(self.dj_jobs):
            task.cancel()
        await asyncio.gather(*list(self.dj_jobs), return_exceptions=True)
        for state in self.states.values():
            if state.worker:
                state.worker.cancel()
        for vc in self.voice_clients:
            await vc.disconnect(force=True)
        await asyncio.gather(*(state.worker for state in self.states.values() if state.worker), return_exceptions=True)
        await super().close()
        if self._dj_store is not None:
            self._dj_store.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s', force=True)
    token = os.getenv('DISCORD_TOKEN', '').strip()
    if not token:
        raise SystemExit('Set DISCORD_TOKEN in environment or .env')
    for binary in ('ffmpeg', 'deno'):
        if not shutil.which(binary):
            raise SystemExit(f'Install {binary} and add it to PATH')
    MusicBot().run(token, log_handler=None)
