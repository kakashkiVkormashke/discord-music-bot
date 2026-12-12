"""Offline check of the actual language model, speaker and Discord frame format."""
import asyncio
import audioop
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_chat
from radio_audio import SpokenMusic


class Silence:
    def read(self):
        return bytes(3840)

    def cleanup(self):
        pass


async def main(output=None):
    start = time.monotonic()
    answer = await local_chat.generate(local_chat.prompt_for(
        'Придумай название для группы, где все играют только на нервах.', [], None))
    generated = time.monotonic()
    if not answer:
        raise RuntimeError('No Russian response')
    print(f'Generated in {generated - start:.2f}s: {answer}')
    pcm = await local_chat.speech(answer)
    mixed = SpokenMusic(Silence())
    if not mixed.offer(pcm):
        raise RuntimeError('Missing or invalid speech')
    stream = b''.join(mixed.read() for _ in range(2 * mixed.FADE + (len(pcm) + 3839) // 3840))
    if len(stream) % 3840 or audioop.rms(stream, 2) < 10:
        raise RuntimeError('Silent or truncated PCM')
    print(f'Voice ready in {time.monotonic() - generated:.2f}s, {len(pcm)/192000:.2f}s of speech')
    if output:
        with wave.open(str(output), 'wb') as file:
            file.setparams((2, 2, 48000, 0, 'NONE', 'uncompressed'))
            file.writeframes(stream)


if __name__ == '__main__':
    asyncio.run(main(*sys.argv[1:]))
