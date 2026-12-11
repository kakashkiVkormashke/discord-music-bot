"""Optional live YouTube radio check, no Discord token or account required."""
import asyncio
import os
import sys
import subprocess
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot
import dj


async def main():
    import tempfile
    with tempfile.TemporaryDirectory(prefix='radio-smoke-') as directory:
        dj.DJ_DATA_PATH = Path(directory) / 'radio.sqlite3'
        client = bot.MusicBot()
        member = SimpleNamespace(id=1, bot=False, display_name='Smoke listener')
        state = bot.GuildState(voice=SimpleNamespace(channel=SimpleNamespace(members=[member])))
        state.radio.enabled = True
        state.radio.mode = 'night'
        client.say = lambda *args: asyncio.sleep(0)
        try:
            client.dj_prefetch(1, state)
            await asyncio.wait_for(state.radio.preparing, timeout=90)
            if not state.radio.prepared:
                raise RuntimeError('No playable radio candidate; inspect warnings above')
            item = state.radio.prepared
            audio = item['source']
            frames = []
            while len(frames) < 100:
                frame = await asyncio.to_thread(audio.read)
                if not frame:
                    break
                frames.append(frame)
            assert len(frames) == 100
            encoder = bot.discord.opus.Encoder()
            decoder = bot.discord.opus.Decoder()
            for frame in frames:
                assert len(decoder.decode(encoder.encode(frame, encoder.SAMPLES_PER_FRAME), fec=False)) == 3840
            print({'title':item['info']['title'], 'duration':item['info']['duration'],
                   'pcm_frames':len(frames), 'opus_roundtrip':'ok'}, flush=True)
            if '--measure' in sys.argv and os.name == 'nt':
                current = bot.DiagnosticPCM(item['info']['url'], playback_id='memory-current',
                    before_options='-nostdin -rw_timeout 15000000', options='-vn -loglevel error')
                try:
                    assert await asyncio.to_thread(current.read)
                    pids = ','.join(map(str, [os.getpid(), audio.source._process.pid, current._process.pid]))
                    script = ('$processes = Get-Process -Id ' + pids +
                              '; $processes | Select-Object ProcessName,Id,WorkingSet64; '
                              'Write-Output ("Total bytes: " + ($processes | Measure-Object WorkingSet64 -Sum).Sum)')
                    subprocess.run(['powershell.exe','-NoProfile','-Command',script],check=True)
                finally:
                    current.cleanup()
        finally:
            client.dj_invalidate(state)
            await client.close()


if __name__ == '__main__':
    asyncio.run(main())
