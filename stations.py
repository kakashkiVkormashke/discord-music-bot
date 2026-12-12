"""Curated public live stations. No cookies, accounts or website scripts."""
import time
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urlparse

STATIONS = {
    'evropa-plyus': ('Европа Плюс', 'https://hls-02-europaplus.emgsound.ru/11/playlist.m3u8'),
    'radio-shanson': ('Радио Шансон', 'https://chanson.hostingradio.ru:8041/chanson256.mp3'),
    'dorozhnoe-radio': ('Дорожное радио', 'https://hls-01-dorognoe.emgsound.ru/15/playlist.m3u8'),
    'record': ('Radio Record', 'https://radiorecord.hostingradio.ru/rr_main96.aacp'),
}
_CACHE = {}


class StationParser(HTMLParser):
    def __init__(self, slug):
        super().__init__()
        self.slug, self.stream = slug, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get('data-code') == self.slug and attrs.get('data-stream'):
            stream = attrs['data-stream']
            host = (urlparse(stream).hostname or '').lower()
            if stream.startswith('https://') and host.endswith(('.emgsound.ru','.hostingradio.ru')):
                self.stream = stream


def station_info(slug):
    title, fallback = STATIONS[slug]
    cached = _CACHE.get(slug)
    page = f'https://djmolotoff.com/radio/{slug}/'
    if cached and time.monotonic() - cached[0] < 3600:
        stream = cached[1]
    else:
        stream = fallback
        try:
            request = urllib.request.Request(page, headers={'User-Agent':'Mozilla/5.0'})
            with urllib.request.urlopen(request, timeout=8) as response:
                parser = StationParser(slug)
                parser.feed(response.read(2_000_000).decode('utf-8',errors='replace'))
                stream = parser.stream or fallback
        except (OSError,ValueError):
            pass
        _CACHE[slug] = time.monotonic(), stream
    return {'id':'station:'+slug, 'title':title, 'url':stream, 'webpage_url':page,
            'is_live':True, 'duration':None, 'station':slug}


def station_alias(text):
    text = ' '.join(text.lower().replace('ё','е').split()).strip().rstrip('!.?')
    aliases = {'европа плюс':'evropa-plyus','европу плюс':'evropa-plyus',
               'радио европа плюс':'evropa-plyus', 'радио дорожное':'dorozhnoe-radio',
               'шансон':'radio-shanson','радио шансон':'radio-shanson',
               'дорожное':'dorozhnoe-radio','дорожное радио':'dorozhnoe-radio',
               'record':'record','радио record':'record','рекорд':'record','радио рекорд':'record'}
    for prefix in ('включи станцию ', 'станция ', 'онлайн радио ', 'включи '):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if text.startswith('https://djmolotoff.com/radio/'):
        slug = urlparse(text).path.strip('/').split('/')[-1]
        return slug if slug in STATIONS else None
    return aliases.get(text)
