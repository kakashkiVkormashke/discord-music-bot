import asyncio
import contextlib
import json
import logging
import os
import shlex
import shutil
import signal
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import discord
from dotenv import load_dotenv

load_dotenv()
DEFAULT_CHANNEL_ID = int(os.getenv('TEXT_CHANNEL_ID', '1429229290540503061'))
CHANNEL_CONFIG_PATH = Path(os.getenv('CHANNEL_CONFIG_PATH', 'channels.json'))
CHANNEL_NAME_SUFFIX = os.getenv('CHANNEL_NAME_SUFFIX', '_ms').strip().lower() or '_ms'
PLAYLIST_BATCH_SIZE = max(1, min(int(os.getenv('PLAYLIST_BATCH_SIZE', '25')), 50))
PLAYLIST_MAX_ITEMS = max(PLAYLIST_BATCH_SIZE, min(int(os.getenv('PLAYLIST_MAX_ITEMS', '300')), 1000))
EXTRACT_TIMEOUT = max(5, float(os.getenv('EXTRACT_TIMEOUT', '45')))
AUDIO_STALL_TIMEOUT = max(10, float(os.getenv('AUDIO_STALL_TIMEOUT', '30')))
VOICE_TIMEOUT = 20
STATUS_TIMEOUT = 5
QUEUE_MAX_SIZE = 50
WORKER_PATH = Path(__file__).with_name('extractor.py')
log = logging.getLogger('music')


def parse(text):
    text = text.strip()
    normalized = ' '.join(text.lower().replace('ё', 'е').split()).rstrip('!.?')
    commands = {
        'skip': {'следующий', 'включи следующий', 'следующий трек', 'пропусти', 'скип'},
        'stop': {'стоп', 'останови музыку', 'останови', 'выключи музыку'},
        'pause': {'пауза', 'поставь на паузу'},
        'resume': {'продолжи', 'продолжи музыку', 'сними с паузы'},
        'queue': {'очередь', 'покажи очередь'},
        'playlist_next': {'дальше', 'еще', 'следующие', 'следующая пачка', 'загрузи дальше', 'докинь плейлист'},
    }
    for action, phrases in commands.items():
        if normalized in phrases:
            return action, ''
    import re
    return 'play', re.sub(r'^(включи|поставь|найди)\s+', '', text, flags=re.I).strip()


class MediaResolver:
    """Bound memory/concurrency and terminate stuck extraction, including JS children."""

    def __init__(self, timeout=EXTRACT_TIMEOUT, concurrency=2):
        self.timeout = timeout
        self.slots = asyncio.Semaphore(concurrency)
        self.processes = set()

    async def terminate(self, process):
        try:
            if os.name == 'posix':
                os.killpg(process.pid, signal.SIGKILL)
            elif process.returncode is None:
                process.kill()
        except ProcessLookupError:
            pass
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.communicate(), 5)

    async def resolve(self, query, mode='auto'):
        process = None
        try:
            # Includes the wait for a free slot, so every request has a deadline.
            async with asyncio.timeout(self.timeout):
                async with self.slots:
                    options = {'start_new_session': True} if os.name == 'posix' else {}
                    process = await asyncio.create_subprocess_exec(
                        sys.executable, str(WORKER_PATH),
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL, **options,
                    )
                    self.processes.add(process)
                    request = json.dumps({'query': query, 'mode': mode, 'limit': PLAYLIST_MAX_ITEMS}).encode()
                    output, _ = await process.communicate(request)
                    if process.returncode != 0:
                        raise ValueError('Media extraction failed')
                    result = json.loads(output)
                    if result.get('kind') == 'error':
                        raise MediaError(result['code'])
                    return result
        finally:
            if process is not None:
                await self.terminate(process)
                self.processes.discard(process)

    async def close(self):
        await asyncio.gather(*(self.terminate(p) for p in list(self.processes)), return_exceptions=True)


class RequestQueue:
    """Small bounded deque; playlist expansion stays before later requests."""

    def __init__(self, maxsize=QUEUE_MAX_SIZE):
        self.maxsize = maxsize
        self.items = deque()
        self.ready = asyncio.Event()

    def qsize(self):
        return len(self.items)

    def full(self):
        return len(self.items) >= self.maxsize

    def put(self, item, front=False):
        if self.full():
            raise asyncio.QueueFull
        (self.items.appendleft if front else self.items.append)(item)
        self.ready.set()

    async def get(self):
        while not self.items:
            self.ready.clear()
            await self.ready.wait()
        return self.items.popleft()

    def clear(self):
        self.items.clear()
        self.ready.clear()


class MediaError(Exception):
    pass


@dataclass
class Request:
    channel: object
    voice_channel: object
    query: str
    label: str
    mode: str = 'auto'


@dataclass
class PlaylistSession:
    title: str
    items: list
    offset: int = 0


@dataclass
class GuildState:
    queue: RequestQueue = field(default_factory=RequestQueue)
    worker: asyncio.Task | None = None
    active: asyncio.Task | None = None
    voice: discord.VoiceClient | None = None
    current: str | None = None
    target: object = None
    playlist: PlaylistSession | None = None
    stopping: bool = False
    reconnecting: bool = False


class ProgressAudio(discord.AudioSource):
    def __init__(self, source):
        self.source = source
        self.last_frame = time.monotonic()
        self.cleaned = False
        self.frames_read = 0

    @property
    def _current_error(self):
        return getattr(self.source, '_current_error', None)

    def read(self):
        data = self.source.read()
        if data:
            self.last_frame = time.monotonic()
            self.frames_read += 1
        return data

    def is_opus(self):
        return self.source.is_opus()

    def cleanup(self):
        if not self.cleaned:
            self.cleaned = True
            self.source.cleanup()


def make_audio(info, executable='ffmpeg'):
    headers = ''.join(f'{k}: {v}\r\n' for k, v in info.get('http_headers', {}).items()
                      if '\r' not in k + str(v) and '\n' not in k + str(v))
    before = '-nostdin'
    if info['url'].startswith(('http://', 'https://')):
        before += ' -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 3 -rw_timeout 15000000'
    if headers:
        before += ' -headers ' + shlex.quote(headers)
    # discord.py expects a real file handle here, not subprocess.DEVNULL.
    with open(os.devnull, 'wb') as errors:
        return ProgressAudio(discord.FFmpegPCMAudio(
            info['url'], executable=executable, before_options=before,
            options='-vn -loglevel error', stderr=errors,
        ))


def channel_config_candidates():
    return list(dict.fromkeys((CHANNEL_CONFIG_PATH, Path(tempfile.gettempdir()) / 'channels.json')))


class MusicBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = intents.guild_messages = intents.voice_states = intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none(), max_messages=None)
        self.states = {}
        self.channels = self.load_channels()
        self.resolver = MediaResolver()
        self.config_lock = asyncio.Lock()
        self.closing = False
        self.supervisor = None

    async def setup_hook(self):
        self.supervisor = asyncio.create_task(self.supervise(), name='player-supervisor')

    async def supervise(self):
        while not self.closing:
            await asyncio.sleep(10)
            for guild_id in list(self.states):
                self.state_for(guild_id)

    def load_channels(self):
        for path in channel_config_candidates():
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    continue
                return {int(g): int(c) for g, c in data.items()}
            except (OSError, ValueError, TypeError):
                continue
        return {}

    def save_channels(self):
        data = json.dumps({str(g): c for g, c in self.channels.items()}, indent=2)
        last_error = None
        for path in channel_config_candidates():
            temporary = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
                    temporary = Path(file.name)
                    file.write(data)
                os.replace(temporary, path)
                return
            except OSError as error:
                last_error = error
            finally:
                if temporary:
                    with contextlib.suppress(OSError):
                        temporary.unlink(missing_ok=True)
        raise last_error or OSError('Channel config is not writable')

    def should_handle_channel(self, channel):
        if not isinstance(channel, discord.TextChannel):
            return False
        configured = self.channels.get(channel.guild.id)
        if configured is not None:
            return channel.id == configured
        return channel.name.lower().endswith(CHANNEL_NAME_SUFFIX) or channel.id == DEFAULT_CHANNEL_ID

    def state_for(self, guild_id):
        state = self.states.get(guild_id)
        if state is None:
            state = self.states[guild_id] = GuildState()
        if not state.worker or state.worker.done():
            if state.worker and not state.worker.cancelled() and state.worker.exception():
                log.error('Restarting failed player guild=%s', guild_id)
            state.worker = asyncio.create_task(self.player(guild_id, state), name=f'player-{guild_id}')
        return state

    async def say(self, channel, text):
        try:
            await asyncio.wait_for(channel.send(text[:1900]), STATUS_TIMEOUT)
        except (discord.HTTPException, TimeoutError, OSError):
            log.warning('Status message failed channel=%s', channel.id)

    async def on_ready(self):
        log.info('Connected as %s; guilds=%s; suffix=%s', self.user, len(self.guilds), CHANNEL_NAME_SUFFIX)

    async def configure_channel(self, message, parts):
        perms = message.author.guild_permissions
        if not (perms.manage_guild or perms.administrator):
            await self.say(message.channel, 'Настраивать канал может только участник с правом «Управлять сервером».')
            return
        if len(parts) == 2 and parts[1].lower() == 'auto':
            self.channels.pop(message.guild.id, None)
            response = f'Автовыбор включён: слушаю каналы с окончанием {CHANNEL_NAME_SUFFIX}.'
        elif len(parts) == 2 and parts[1].isdigit():
            channel_id = int(parts[1])
            if not isinstance(message.guild.get_channel(channel_id), discord.TextChannel):
                await self.say(message.channel, 'Не вижу текстовый канал с таким ID на этом сервере.')
                return
            self.channels[message.guild.id] = channel_id
            response = f'Готово. На этом сервере слушаю только <#{channel_id}>.'
        else:
            await self.say(message.channel, 'Формат: lool channel_id или lool auto')
            return
        async with self.config_lock:
            try:
                await asyncio.to_thread(self.save_channels)
            except OSError:
                response += ' Файл сохранить не удалось; ручная настройка действует до перезапуска.'
        await self.say(message.channel, response)

    async def disconnect_voice(self, voice):
        if voice:
            voice.stop()
            try:
                await asyncio.wait_for(voice.disconnect(force=True), VOICE_TIMEOUT)
            except (TimeoutError, discord.DiscordException):
                log.warning('Voice disconnect timed out or failed')
                voice.cleanup()

    def cancel_active(self, state):
        if state.active and not state.active.done():
            state.active.cancel()
        if state.voice:
            state.voice.stop()

    async def on_message(self, message):
        if self.closing or message.author.bot or not message.guild:
            return
        text = message.content.strip()
        if not text:
            return
        parts = text.split()
        if parts[0].lower() == 'lool':
            await self.configure_channel(message, parts)
            return
        if not self.should_handle_channel(message.channel):
            return
        state = self.state_for(message.guild.id)
        action, query = parse(text)
        member_voice = getattr(message.author, 'voice', None)
        target = member_voice.channel if member_voice else None
        if not isinstance(target, discord.VoiceChannel):
            await self.say(message.channel, 'Сначала зайди в обычный голосовой канал.')
            return
        vc = message.guild.voice_client
        active_target = vc.channel if vc else state.target
        if active_target and active_target != target and (vc or state.current or state.queue.qsize()):
            await self.say(message.channel, 'Зайди в мой голосовой канал, чтобы управлять музыкой.')
            return
        if state.stopping:
            await self.say(message.channel, 'Останавливаюсь. Повтори запрос через пару секунд.')
            return
        if action == 'queue':
            upcoming = [item.label for item in list(state.queue.items)[:15]]
            tail = ''
            if state.playlist:
                tail = f'\nВ плейлисте осталось: {len(state.playlist.items) - state.playlist.offset}. Напиши «дальше».'
            await self.say(message.channel, 'Сейчас: ' + (state.current or 'тишина') + '\nОчередь:\n' +
                           ('\n'.join(upcoming) or 'пуста') + tail)
            return
        if action == 'stop':
            state.stopping = True
            state.queue.clear()
            state.playlist = None
            self.cancel_active(state)
            try:
                if state.active:
                    await asyncio.gather(state.active, return_exceptions=True)
                await self.disconnect_voice(vc or state.voice)
                state.voice = state.target = None
            finally:
                state.stopping = False
            await self.say(message.channel, 'Остановлено, очередь очищена.')
            return
        if action == 'skip':
            if state.active and not state.active.done():
                self.cancel_active(state)
            elif state.queue.qsize():
                await state.queue.get()
            await self.say(message.channel, 'Перехожу к следующему треку.')
            return
        if action in {'pause', 'resume'}:
            if vc and action == 'pause' and vc.is_playing():
                vc.pause()
                response = 'Пауза.'
            elif vc and action == 'resume' and vc.is_paused():
                vc.resume()
                response = 'Продолжаю.'
            else:
                response = 'Сейчас нет трека для этого действия.'
            await self.say(message.channel, response)
            return
        if action == 'playlist_next':
            added, left = self.enqueue_playlist_batch(state, message.channel, target)
            if added:
                state.target = target
                response = f'Добавлено из плейлиста: {added}. Осталось: {left}.'
            else:
                response = 'Сначала скинь ссылку на плейлист.' if not state.playlist else (
                    'Плейлист закончился.' if not left else 'Очередь заполнена, попробуй позже.')
            await self.say(message.channel, response)
            return
        if not query or len(query) > 500:
            await self.say(message.channel, 'Напиши название или ссылку длиной до 500 символов.')
            return
        if state.queue.full():
            await self.say(message.channel, 'Очередь заполнена (50 запросов).')
            return
        state.target = target
        state.queue.put(Request(message.channel, target, query, query))
        await self.say(message.channel, 'Добавлено: ' + discord.utils.escape_markdown(query))

    def enqueue_playlist_batch(self, state, channel, target, front=False):
        session = state.playlist
        if not session:
            return 0, 0
        count = min(PLAYLIST_BATCH_SIZE, state.queue.maxsize - state.queue.qsize(),
                    len(session.items) - session.offset)
        batch = session.items[session.offset:session.offset + count]
        for query, title in reversed(batch) if front else batch:
            state.queue.put(Request(channel, target, query, title, 'track'), front=front)
        session.offset += count
        return count, len(session.items) - session.offset

    async def ensure_voice(self, request, state):
        vc = request.channel.guild.voice_client
        if vc and vc.is_connected():
            if vc.channel != request.voice_channel:
                raise ValueError('Voice channel changed')
            state.voice = vc
            return vc
        state.reconnecting = True
        try:
            if vc:
                await self.disconnect_voice(vc)
            state.voice = await asyncio.wait_for(
                request.voice_channel.connect(timeout=VOICE_TIMEOUT, reconnect=True, self_deaf=True),
                VOICE_TIMEOUT + 2,
            )
            return state.voice
        except BaseException:
            # connect() registers a voice client before the handshake has finished.
            await self.disconnect_voice(request.channel.guild.voice_client)
            raise
        finally:
            state.reconnecting = False

    async def wait_audio(self, voice, source, done, interval=1.0, stall_timeout=AUDIO_STALL_TIMEOUT):
        paused_at = None
        while True:
            try:
                error = await asyncio.wait_for(asyncio.shield(done), interval)
            except TimeoutError:
                pass
            else:
                if error:
                    raise error
                return
            if voice.is_paused():
                paused_at = paused_at or time.monotonic()
                continue
            if paused_at:
                source.last_frame = time.monotonic()
                paused_at = None
            if not voice.is_playing():
                # Handles a missing after callback, disconnect or an audio thread that died.
                return
            if time.monotonic() - source.last_frame > stall_timeout:
                raise TimeoutError('Audio stream stopped delivering frames')

    async def wait_audio_started(self, source, done, timeout=15):
        async with asyncio.timeout(timeout):
            while not source.frames_read:
                if done.done():
                    error = done.result() or source._current_error
                    if error:
                        raise error
                    raise MediaError('empty_audio')
                await asyncio.sleep(0.05)

    async def play_request(self, request, state):
        started = time.monotonic()
        info = await self.resolver.resolve(request.query, request.mode)
        log.info('Resolved guild=%s kind=%s seconds=%.2f', request.channel.guild.id, info['kind'],
                 time.monotonic() - started)
        if info['kind'] == 'playlist':
            state.playlist = PlaylistSession(info['title'], info['items'])
            added, left = self.enqueue_playlist_batch(state, request.channel, request.voice_channel, front=True)
            await self.say(request.channel, f'Плейлист: {discord.utils.escape_markdown(info["title"])}. '
                           f'Добавлено {added}, осталось {left}. Напиши «дальше» для следующей порции.')
            return
        voice = await self.ensure_voice(request, state)
        source = None
        done = asyncio.get_running_loop().create_future()
        loop = asyncio.get_running_loop()

        def finish(error):
            if not done.done():
                done.set_result(error)

        try:
            # Keep the proven PCM path; discord.py encodes complete 20 ms frames.
            source = make_audio(info)
            voice.play(source, after=lambda error: loop.call_soon_threadsafe(finish, error))
            await self.wait_audio_started(source, done)
            state.current = info.get('title') or request.label
            await self.say(request.channel, 'Играет: ' + discord.utils.escape_markdown(state.current))
            await self.wait_audio(voice, source, done)
        finally:
            voice.stop()
            if source:
                await asyncio.to_thread(source.cleanup)

    async def player(self, guild_id, state):
        while not self.closing:
            request = await state.queue.get()
            state.current = request.label
            state.active = asyncio.create_task(self.play_request(request, state))
            try:
                await state.active
            except asyncio.CancelledError:
                if self.closing or asyncio.current_task().cancelling():
                    raise
                # A skip cancels only this track, leaving the guild worker alive.
            except Exception as error:
                category = str(error) if isinstance(error, MediaError) else type(error).__name__
                log.warning('Playback failed guild=%s error=%s', guild_id, category)
                messages = {
                    'authentication_required': 'Сервис требует вход или cookies.',
                    'unsupported_url': 'yt-dlp не поддерживает эту ссылку.',
                    'unavailable': 'Трек или плейлист недоступен.',
                    'network_error': 'Сервис музыки не отвечает.',
                    'empty_audio': 'Не удалось получить звуковой поток: FFmpeg завершился без аудио.',
                    'TimeoutError': 'Превышено время ожидания поиска или аудиопотока.',
                }
                await self.say(request.channel, messages.get(category, 'Не удалось воспроизвести запрос.') +
                               ' Перехожу к следующему.')
            finally:
                state.active = None
                state.current = None

    async def on_voice_state_update(self, member, before, after):
        if not self.user or member.id != self.user.id or not before.channel or after.channel is not None:
            return
        state = self.states.get(before.channel.guild.id)
        if state and not state.reconnecting and not state.stopping:
            state.queue.clear()
            self.cancel_active(state)
            state.voice = state.target = None

    async def on_guild_remove(self, guild):
        state = self.states.pop(guild.id, None)
        if state:
            if state.worker:
                state.worker.cancel()
                await asyncio.gather(state.worker, return_exceptions=True)
            await self.disconnect_voice(state.voice)

    async def close(self):
        self.closing = True
        if self.supervisor:
            self.supervisor.cancel()
            await asyncio.gather(self.supervisor, return_exceptions=True)
        for state in self.states.values():
            if state.voice:
                state.voice.stop()
            if state.worker:
                state.worker.cancel()
        await asyncio.gather(*(s.worker for s in self.states.values() if s.worker), return_exceptions=True)
        await self.resolver.close()
        await asyncio.gather(*(self.disconnect_voice(v) for v in list(self.voice_clients)), return_exceptions=True)
        await super().close()


async def run_bot(token):
    async with MusicBot() as client:
        loop = asyncio.get_running_loop()
        if os.name == 'posix':
            loop.add_signal_handler(signal.SIGTERM, lambda: asyncio.create_task(client.close()))
        await client.start(token, reconnect=True)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    token = os.getenv('DISCORD_TOKEN', '').strip()
    if not token:
        raise SystemExit('Set DISCORD_TOKEN in environment or .env')
    for binary in ('ffmpeg', 'deno'):
        if not shutil.which(binary):
            raise SystemExit(f'Install {binary} and add it to PATH')
    try:
        asyncio.run(run_bot(token))
    except KeyboardInterrupt:
        pass
