"""Manual metadata-only network check; never logs a signed stream URL."""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import MediaResolver


async def main():
    resolver = MediaResolver()
    started = time.monotonic()
    try:
        result = await resolver.resolve(sys.argv[1])
        print({'kind': result['kind'], 'title': result.get('title'),
               'items': len(result.get('items', [])), 'seconds': round(time.monotonic() - started, 2)})
    finally:
        await resolver.close()


if __name__ == '__main__':
    asyncio.run(main())
