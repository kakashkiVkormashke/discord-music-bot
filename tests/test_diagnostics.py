import asyncio
import logging
import time
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import imageio_ffmpeg
import pytest
import bot


def test_voice_dependencies_are_the_compatible_pair():
    assert bot.discord.__version__ == '2.7.1'
    assert bot.DAVEY_VERSION == '0.1.6'


def test_redaction():
    result = bot.safe_diagnostic('403 Forbidden https://media.example/audio?secret=123 and HTTPS://other.example/key')
    assert 'Forbidden' in result
    assert 'secret' not in result
    assert 'other.example' not in result


async def test_real_pcm_unchanged_and_logs_count(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='music')
    wav = tmp_path / 'tone.wav'
    with wave.open(str(wav), 'wb') as audio:
        audio.setparams((1, 2, 44100, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\x01\x00' * 4410)
    source = bot.DiagnosticPCM(str(wav), playback_id='test',
                               executable=imageio_ffmpeg.get_ffmpeg_exe(), options='-vn -loglevel warning')
    process = source._process

    def read_all():
        frames = []
        while frame := source.read():
            frames.append(frame)
        return frames

    try:
        frames = await asyncio.wait_for(asyncio.to_thread(read_all), 5)
        assert not source.is_opus()
        assert len(frames) >= 3
        assert all(len(frame) == 3840 for frame in frames)
        assert source.frames == len(frames)
        assert source.last_frame is not None
    finally:
        await asyncio.to_thread(source.cleanup)
    assert source._diagnostic_errors.closed
    assert process.poll() == 0
    assert 'audio_first_frame' in caplog.text
    assert 'audio_closed' in caplog.text
    source.cleanup()


async def test_actual_ffmpeg_failure_appears_in_log(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='music')
    source = bot.DiagnosticPCM(str(tmp_path / 'missing.wav'), playback_id='test-error',
                               executable=imageio_ffmpeg.get_ffmpeg_exe(), options='-vn -loglevel warning')
    try:
        assert await asyncio.wait_for(asyncio.to_thread(source.read), 5) == b''
    finally:
        await asyncio.to_thread(source.cleanup)
    assert source.frames == 0
    assert 'ffmpeg_stderr' in caplog.text
    assert 'missing.wav' in caplog.text


async def test_capture_failure_does_not_prevent_playback(tmp_path, monkeypatch):
    wav = tmp_path / 'tone.wav'
    with wave.open(str(wav), 'wb') as audio:
        audio.setparams((1, 2, 44100, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\x01\x00' * 4410)
    def unavailable(**kwargs):
        raise OSError('read only')
    monkeypatch.setattr(bot.tempfile, 'TemporaryFile', unavailable)
    source = bot.DiagnosticPCM(str(wav), playback_id='fallback',
                               executable=imageio_ffmpeg.get_ffmpeg_exe(), options='-vn -loglevel error')
    try:
        assert len(await asyncio.wait_for(asyncio.to_thread(source.read), 5)) == 3840
    finally:
        await asyncio.to_thread(source.cleanup)


async def test_status_shows_mute_and_frame_count(monkeypatch):
    monkeypatch.setattr(bot.MusicBot, 'load_channels', lambda self: {})
    client = bot.MusicBot()
    state = bot.GuildState()
    state.audio = SimpleNamespace(frames=10, last_frame=time.monotonic())
    client.state_for = lambda guild_id: state
    client.should_handle_channel = lambda channel: True
    client.say = AsyncMock()
    guild = SimpleNamespace(id=1, voice_client=None, me=SimpleNamespace(
        voice=SimpleNamespace(mute=True, self_mute=False, suppress=False)))
    message = SimpleNamespace(content='диагностика', author=SimpleNamespace(bot=False), guild=guild, channel=object())
    try:
        await client.on_message(message)
        output = client.say.await_args.args[1]
        assert 'Получено аудиокадров: 10' in output
        assert 'Сервер заглушил бота: True' in output
        assert bot.BUILD in output
    finally:
        await client.close()
