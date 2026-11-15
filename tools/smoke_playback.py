"""Resolve a public video and read actual FFmpeg audio packets, without Discord."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


async def main():
    resolver = bot.MediaResolver()
    audio = None
    try:
        info = await resolver.resolve(sys.argv[1])
        print('Resolved:', info.get('title'), flush=True)
        audio = bot.make_audio(info, executable=sys.argv[2] if len(sys.argv) > 2 else 'ffmpeg')
        def read_packets():
            return [len(audio.read()) for _ in range(5)]
        sizes = await asyncio.wait_for(asyncio.to_thread(read_packets), 25)
        print('Audio packet lengths:', sizes, flush=True)
        if not all(sizes):
            raise RuntimeError('FFmpeg returned empty audio')
    finally:
        if audio:
            await asyncio.to_thread(audio.cleanup)
        await resolver.close()


if __name__ == '__main__':
    asyncio.run(main())
