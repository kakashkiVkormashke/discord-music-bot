"""Short-lived, offline text and voice inference. Never runs on the audio thread."""
import asyncio
import logging
import os
import random
import re
import sys
import tempfile
import time
from pathlib import Path

log = logging.getLogger('music.chat')
ROOT = Path(os.getenv('MUZON_ASSETS', '/opt/muzon'))
EXE = ROOT / ('llama-completion.exe' if os.name == 'nt' else 'llama-completion')
MODEL = ROOT / 'chat.gguf'
VOICE = ROOT / 'ru_RU-dmitri-medium.onnx'


def addressed(text, bot_id):
    match = re.match(rf'^(?:музон\b|muzon\b|<@!?{bot_id}>)[\s,.:;!?—-]*', text.strip(), re.I)
    if match:
        return text.strip()[match.end():].strip() or 'Привет!'


def clean(text, limit):
    text = re.sub(r'https?://\S+|<[^>]*>', '', text, flags=re.I)
    return ' '.join(text.translate(str.maketrans('', '', '<>|[]')).split())[:limit]


def prompt_for(question, history, title, *, comment=False):
    system = ('Ты Музон, диджей в чате друзей. Отвечай на вопрос по-русски, кратко и с юмором. '
              'Одна фраза без эмодзи. Не обещай включать музыку.')
    track = clean(title or '', 80)
    if comment:
        question = f'Пошути про песню «{track}»'
        history = [('Пошути про песню «Сплин — Выхода нет»', 'А мы только зашли!'),
                   ('Пошути про песню «Земфира — Искала»', 'Судя по названию, кто-то опять потерял наушники.')]
    elif track and re.search(r'играет|слушаем|эт[ауио].{0,6}(песн|трек|музык)|звучит|композиц', question, re.I):
        question += f' (Сейчас играет «{track}».)'
    parts = [f'<|im_start|>system\n{system}<|im_end|>\n']
    for user, reply in history[-2:]:
        parts.append(f'<|im_start|>user\n{clean(user, 90)}<|im_end|>\n')
        parts.append(f'<|im_start|>assistant\n{clean(reply, 120)}<|im_end|>\n')
    parts.append(f'<|im_start|>user\n{clean(question, 250)}<|im_end|>\n')
    parts.append('<|im_start|>assistant\n<think>\n\n</think>\n\n')
    return ''.join(parts)


def command(exe, model, prompt_path):
    return [str(exe), '-m', str(model), '-f', str(prompt_path), '--offline',
            '--no-repack', '--no-escape', '--no-warmup', '--no-display-prompt',
            '--no-conversation', '--simple-io', '--color', 'off',
            '-t', '2', '-tb', '2', '-c', '1024', '-b', '128', '-ub', '128', '-n', '64',
            '--temp', '0.45', '--top-k', '20', '--top-p', '0.85', '--repeat-penalty', '1.05']


def has_headroom(required_mib, root=Path('/sys/fs/cgroup')):
    """Linux cgroup limits. File cache can be reclaimed between mmap runs."""
    for folder, limit, usage, cached in (
        (root, 'memory.max', 'memory.current', 'inactive_file'),
        (root / 'memory', 'memory.limit_in_bytes', 'memory.usage_in_bytes', 'total_inactive_file'),
    ):
        try:
            free = int((folder / limit).read_text()) - int((folder / usage).read_text())
        except (OSError, ValueError):
            continue
        try:
            stats = dict(line.split() for line in (folder / 'memory.stat').read_text().splitlines())
            free += int(stats.get(cached, 0))
        except (OSError, ValueError):
            pass
        return free >= required_mib * 1024**2
    return True


def plain_answer(output):
    text = output.decode('utf-8', errors='ignore').split('[end of text]', 1)[0]
    text = text.rsplit('</think>', 1)[-1].split('<think>', 1)[0].split('<|', 1)[0]
    text = clean(text, 400).replace('@', '').strip(' *#"')
    if not re.search('[а-яёА-ЯЁ]', text) or len(text) < 3:
        return ''
    if len(text) > 160:
        end = max(text.rfind(mark, 0, 161) for mark in '!.?')
        text = text[:end+1] if end > 12 else text[:155].rsplit(' ', 1)[0] + '…'
    return text


async def run_worker(args, data=b'', *, timeout):
    # Never pass Discord credentials, chat text in argv, or a shell to the workers.
    env = {k: os.environ[k] for k in ('PATH', 'SystemRoot', 'SYSTEMROOT', 'TEMP', 'TMP',
                                     'HOME', 'LANG', 'LD_LIBRARY_PATH', 'PYTHONPATH') if k in os.environ}
    env.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='2')
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=env)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), timeout)
        if proc.returncode:
            raise RuntimeError(f'worker exit {proc.returncode}')
        return out
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()


async def generate(prompt):
    if not has_headroom(900):
        raise MemoryError('chat')
    with tempfile.TemporaryDirectory(prefix='muzon-') as folder:
        path = Path(folder) / 'prompt.txt'
        path.write_bytes(prompt.encode('utf-8'))
        return plain_answer(await run_worker(command(EXE, MODEL, path), timeout=18))


async def speech(text):
    line = re.sub(r'[^\w\s.,!?ёЁ—-]', '', clean(text, 160)).replace('_', ' ').strip()
    if not line or not has_headroom(400):
        return b''
    return await run_worker([sys.executable, str(Path(__file__).with_name('speak.py')), str(VOICE)],
                            line.encode('utf-8'), timeout=10)


class DJChat:
    """Only one configured DJ channel, so one inference slot across the bot."""
    def __init__(self):
        self.enabled = os.getenv('DJ_CHAT', '1') != '0'
        self.speaking = True
        self.busy = False
        self.history = {}
        self.next_reply = self.next_comment = 0
        self.task = None

    @property
    def available(self):
        return self.enabled and EXE.is_file() and MODEL.is_file()

    @staticmethod
    def listening(state, member):
        vc = state and state.voice
        return bool(vc and vc.is_playing() and
                    getattr(getattr(member, 'voice', None), 'channel', None) == vc.channel)

    async def speak(self, state, token, answer, member=None):
        def current():
            return (self.speaking and state and state.overlay and token and token == state.radio.token
                    and state.voice and state.voice.is_playing()
                    and (member is None or self.listening(state, member)))
        if not current() or not VOICE.is_file() or state.overlay.pcm:
            return
        try:
            pcm = await speech(answer)
            if pcm and current():
                state.overlay.offer(pcm)
        except (OSError, RuntimeError, asyncio.TimeoutError) as error:
            log.warning('Speech skipped: %s', type(error).__name__)

    async def reply(self, bot, message, question):
        state = bot.states.get(message.guild.id)
        member = message.author
        key = (message.guild.id, member.id)
        token = state.radio.token if state else ''
        channel = message.channel
        mode = question.casefold().rstrip('!.?')
        if mode in ('голос выкл', 'голос вкл', 'молчи', 'говори'):
            if not (state and state.voice and
                    getattr(getattr(member, 'voice', None), 'channel', None) == state.voice.channel):
                return await bot.say(channel, 'Настраивать голос можно из моего голосового канала.')
            self.speaking = mode in ('голос вкл', 'говори')
            if not self.speaking and state.overlay:
                state.overlay.clear()
            return await bot.say(channel, 'Голос включён.' if self.speaking else 'Отвечаю только текстом.')
        if mode == 'забудь':
            self.history.pop(key, None)
            return await bot.say(channel, 'Забыл наш разговор.')
        if not self.available:
            return await bot.say(channel, 'Локальная модель пока недоступна. Музыку можно заказывать как обычно.')
        now = time.monotonic()
        if self.busy or now < self.next_reply:
            return await bot.say(channel, 'Дай пару секунд, я ещё занят.')
        self.busy = True
        self.task = asyncio.current_task()
        self.next_reply = now + 5
        try:
            self.history = {k: v for k, v in self.history.items() if v[0] > now}
            if key not in self.history and len(self.history) >= 32:
                del self.history[min(self.history, key=lambda k: self.history[k][0])]
            history = self.history.setdefault(key, (now + 600, []))[1]
            title = state.current if token else None
            if re.fullmatch(r'что (?:сейчас )?(?:играет|звучит|слушаем)|что за (?:трек|песня)', mode):
                answer = 'Сейчас в эфире ' + clean(title, 120) if title else 'Пока тишина.'
            else:
                try:
                    answer = await generate(prompt_for(question, history, title))
                except (OSError, RuntimeError, MemoryError, asyncio.TimeoutError) as error:
                    log.warning('Chat skipped: %s', type(error).__name__)
                    answer = ''
            if not answer:
                return await bot.say(channel, 'Сейчас не получилось ответить. Попробуй чуть позже.')
            if self.history.get(key, (None, None))[1] is not history:
                return
            self.history[key] = (time.monotonic() + 600, (history + [(clean(question, 250), answer)])[-2:])
            log.info('chat_reply elapsed=%.2fs', time.monotonic() - now)
            await bot.say(channel, answer)
            await self.speak(state, token, answer, member)
        finally:
            self.busy = False
            self.task = None
            self.next_reply = max(self.next_reply, time.monotonic() + 2)

    def maybe_comment(self, bot, state, info, card, embed):
        if (not self.available or info.get('station') or info.get('is_live')
                or not info.get('title') or (info.get('duration') or 0) < 30
                or time.monotonic() < self.next_comment or random.random() >= 0.15):
            return
        token = state.radio.token

        def current():
            return (state.radio.token == token and state.radio.card is card and
                    state.voice and state.voice.is_playing() and bot.listeners(state))

        async def comment():
            await asyncio.sleep(8)
            now = time.monotonic()
            if (not current() or self.busy or now < max(self.next_comment, self.next_reply)
                    or state.manual_pending):
                return
            self.busy = True
            self.next_comment = now + 600
            try:
                try:
                    answer = await generate(prompt_for('', [], info['title'], comment=True))
                except (OSError, RuntimeError, MemoryError, asyncio.TimeoutError) as error:
                    log.warning('Comment skipped: %s', type(error).__name__)
                    return
                if answer and current():
                    await card.edit(embed=embed.copy().set_footer(text='Музон · ' + answer))
                    await self.speak(state, token, answer)
            finally:
                self.busy = False
        bot.dj_task(comment())
