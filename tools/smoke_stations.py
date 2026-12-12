"""Live PCM check of the four selected stations; no Discord login."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import bot
from stations import STATIONS, station_info


def main():
    failures = []
    for slug in STATIONS:
        source = None
        try:
            info = station_info(slug)
            source = bot.DiagnosticPCM(info['url'], playback_id='station-smoke-'+slug,
                before_options='-nostdin -rw_timeout 15000000',options='-vn -loglevel warning')
            for _ in range(50):
                if len(source.read()) != 3840:
                    raise RuntimeError('No complete PCM frame')
            print({'station':slug,'pcm_frames':50,'result':'ok'},flush=True)
        except Exception as error:
            failures.append(slug)
            print({'station':slug,'error':str(error)},flush=True)
        finally:
            if source:
                source.cleanup()
    if failures:
        raise SystemExit('Failed: '+','.join(failures))


if __name__ == '__main__':
    main()
