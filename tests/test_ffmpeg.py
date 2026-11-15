"""Optional smoke tests: pip install imageio-ffmpeg; no Discord login needed."""
import asyncio
import math
import struct
import wave
from types import SimpleNamespace, MethodType
from unittest.mock import AsyncMock

import pytest

import bot

imageio_ffmpeg = pytest.importorskip('imageio_ffmpeg')


def make_wav(path):
    with wave.open(str(path), 'wb') as audio:
        audio.setparams((1, 2, 44100, 0, 'NONE', 'not compressed'))
        audio.writeframes(b''.join(
            struct.pack('<h', int(1000 * math.sin(2 * math.pi * 440 * i / 44100)))
            for i in range(4410)
        ))


async def test_ffmpeg_pcm_frames_encode_and_decode_as_valid_voice_packets(tmp_path):
    audio = tmp_path / 'audio.wav'
    make_wav(audio)
    for _ in range(10):
        source = bot.make_audio({'url': str(audio)}, executable=imageio_ffmpeg.get_ffmpeg_exe())
        process = source.source._process

        def read_all():
            packets = []
            while packet := source.read():
                packets.append(packet)
            return packets

        try:
            packets = await asyncio.wait_for(asyncio.to_thread(read_all), 5)
            assert not source.is_opus()
            assert len(packets) >= 3
            assert all(len(packet) == 3840 for packet in packets)
            encoder = bot.discord.opus.Encoder()
            decoder = bot.discord.opus.Decoder()
            for frame in packets:
                encoded = encoder.encode(frame, encoder.SAMPLES_PER_FRAME)
                assert not encoded.startswith((b'OpusHead', b'OpusTags'))
                decoded = decoder.decode(encoded)
                assert len(decoded) == 3840
            assert source.last_frame > 0
        finally:
            await asyncio.to_thread(source.cleanup)
        assert process.poll() is not None


async def test_real_discord_audio_player_encodes_pcm_before_transport(tmp_path):
    audio = tmp_path / 'audio.wav'
    make_wav(audio)
    source = bot.make_audio({'url': str(audio)}, executable=imageio_ffmpeg.get_ffmpeg_exe())
    packets = []
    errors = []
    loop = asyncio.get_running_loop()
    voice = SimpleNamespace(
        encoder=bot.discord.opus.Encoder(), sequence=0, timestamp=0,
        _get_voice_packet=lambda packet: packet,
        _connection=SimpleNamespace(send_packet=packets.append),
        is_connected=lambda: True, timeout=5,
        client=SimpleNamespace(loop=loop), ws=SimpleNamespace(speak=AsyncMock()),
    )
    voice.checked_add = MethodType(bot.discord.VoiceClient.checked_add, voice)
    voice.send_audio_packet = MethodType(bot.discord.VoiceClient.send_audio_packet, voice)
    player = bot.discord.player.AudioPlayer(source, voice, after=errors.append)
    player.start()
    try:
        await asyncio.wait_for(asyncio.to_thread(player.join), 5)
        assert not player.is_alive()
        assert errors == [None]
        assert source.frames_read >= 3
        decoder = bot.discord.opus.Decoder()
        assert packets
        for packet in packets:
            assert not packet.startswith((b'OpusHead', b'OpusTags'))
            assert len(decoder.decode(packet)) == 3840
    finally:
        player.stop()
        await asyncio.to_thread(source.cleanup)
