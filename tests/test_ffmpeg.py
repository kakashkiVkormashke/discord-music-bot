"""Optional smoke tests: pip install imageio-ffmpeg; no Discord login needed."""
import asyncio
import math
import struct
import wave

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


async def test_ffmpeg_encodes_non_opus_input_and_releases_process(tmp_path):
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
            assert source.is_opus()
            assert len(packets) >= 3
            assert source.last_frame > 0
        finally:
            await asyncio.to_thread(source.cleanup)
        assert process.poll() is not None
