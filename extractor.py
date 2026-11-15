"""Short-lived yt-dlp worker. stdout is a JSON protocol, never a media download."""
import json
import sys
from urllib.parse import urlparse

import yt_dlp


def is_url(value):
    try:
        parsed = urlparse(value)
        return parsed.scheme in {'http', 'https'} and bool(parsed.hostname)
    except ValueError:
        return False


def track_info(info):
    if info and 'entries' in info:
        info = next((entry for entry in info['entries'] if entry), None)
    if not info or not info.get('url'):
        raise ValueError('No playable audio found')
    return {'kind': 'track', 'url': info['url'], 'title': info.get('title', 'Трек'),
            'http_headers': info.get('http_headers', {})}


def entry_query(entry):
    for key in ('webpage_url', 'url'):
        if is_url(entry.get(key, '')):
            return entry[key]
    if entry.get('ie_key') == 'Youtube' and entry.get('id'):
        return 'https://www.youtube.com/watch?v=' + entry['id']
    title = entry.get('title')
    if title:
        return ' '.join(filter(None, (entry.get('artist'), title)))
    return None


def resolve(query, mode='auto', limit=300):
    url = is_url(query)
    # in_playlist leaves playlist entries flat, but resolves ordinary videos once.
    options = {
        'format': 'bestaudio/best', 'quiet': True, 'no_warnings': True,
        'socket_timeout': 10, 'retries': 1, 'extractor_retries': 1,
        'cachedir': False, 'js_runtimes': {'deno': {}},
        'noplaylist': mode == 'track' or not url,
        'extract_flat': 'in_playlist' if mode == 'auto' and url else False,
        'playlistend': limit,
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(query if url else 'ytsearch1:' + query, download=False)
        if url and mode == 'auto' and info and 'entries' in info:
            items = []
            for entry in info['entries']:
                if entry:
                    target = entry_query(entry)
                    if target:
                        items.append((target, entry.get('title') or target))
                if len(items) >= limit:
                    break
            if not items:
                raise ValueError('Playlist is empty or unavailable')
            return {'kind': 'playlist', 'title': info.get('title') or 'Плейлист', 'items': items}
        return track_info(info)


def error_code(error):
    message = str(error).lower()
    if any(word in message for word in ('sign in', 'login required', 'authentication', 'cookies')):
        return 'authentication_required'
    if 'unsupported url' in message:
        return 'unsupported_url'
    if any(word in message for word in ('not available', 'unavailable', 'private', 'removed', 'empty')):
        return 'unavailable'
    if any(word in message for word in ('timed out', 'unable to download', 'connection', 'network')):
        return 'network_error'
    return 'extraction_failed'


if __name__ == '__main__':
    try:
        request = json.load(sys.stdin)
        result = resolve(request['query'], request.get('mode', 'auto'), request.get('limit', 300))
        print(json.dumps(result, ensure_ascii=False))
    except Exception as error:
        # Expose a safe category without logging signed URLs, cookies or queries.
        print(json.dumps({'kind': 'error', 'code': error_code(error)}))
