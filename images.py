"""Generate a static widget, preserving the existing file if Trakt fails."""
import argparse
import json
from datetime import datetime, timezone
from html import escape
import os
from pathlib import Path
import sys
import tempfile
import time
import re
from urllib.parse import quote
import requests
from dotenv import load_dotenv

TIMEOUT = (4, 12)


class FetchError(Exception):
    pass


class AuthError(FetchError):
    pass


def fetch_last_watched(kind, headers, session=requests, username='me'):
    for attempt in range(3):
        delay = 2 ** (attempt + 1)
        try:
            response = session.get(f'https://api.trakt.tv/users/{quote(username, safe="")}/history/{kind}',
                                   headers=headers, params={'limit': 1}, timeout=TIMEOUT,
                                   allow_redirects=False)
            if response.status_code not in (408, 429) and response.status_code < 500:
                break
            reason = f'HTTP {response.status_code}'
            wait = response.headers.get('Retry-After')
            if isinstance(wait, str) and wait.isdecimal() and len(wait) < 6:
                delay = int(wait)
            elif response.status_code == 429:
                delay = 15
        except requests.RequestException:
            reason = 'network error or timeout'
        if attempt == 2 or delay > 20:
            raise FetchError(f'Trakt {kind}: {reason}. Retry next run; preserving history.')
        print(f'::warning::Trakt {kind}: {reason}. Retrying in {delay}s.')
        time.sleep(delay)
    try:
        if response.status_code == 401:
            if username != 'me':
                raise AuthError('Trakt HTTP 401: check TRAKT_CLIENT_ID and public access.')
            raise AuthError('Trakt HTTP 401: check OAuth authorization.')
        if response.status_code != 200:
            raise FetchError(f'Trakt history failed (HTTP {response.status_code}).')
        data = response.json()
        if not isinstance(data, list):
            raise FetchError('Invalid Trakt history response.')
        if not data:
            return None
        item = data[0]
        media = 'movie' if kind == 'movies' else 'show'
        if not isinstance(item, dict) or not isinstance(item.get(media), dict):
            raise FetchError('Incomplete Trakt history item.')
        title = item[media].get('title')
        if not isinstance(title, str) or not title.strip() or not item.get('watched_at'):
            raise FetchError('Missing title or watch date.')
        if kind == 'episodes' and not isinstance(item.get('episode'), dict):
            raise FetchError('Missing episode details.')
        if kind == 'episodes':
            title = item['episode'].get('title')
            if not isinstance(title, str) or not title.strip():
                raise FetchError('Missing episode title.')
        watch_date(item['watched_at'])
        return item
    except (requests.RequestException, ValueError) as exc:
        raise FetchError('Unable to read Trakt history; existing output preserved.') from exc


def get_tmdb_image(media, kind, token, session=requests):
    tmdb_id = (media.get('ids') or {}).get('tmdb')
    if not token or not isinstance(tmdb_id, int) or tmdb_id <= 0:
        return None
    try:
        response = session.get(f'https://api.themoviedb.org/3/{kind}/{tmdb_id}',
                               headers={'Authorization': f'Bearer {token}'}, timeout=TIMEOUT)
        if response.status_code == 200:
            path = response.json().get('poster_path')
            if isinstance(path, str) and re.fullmatch(r'/[A-Za-z0-9_-]+[.](jpg|png|webp)', path):
                return 'https://image.tmdb.org/t/p/w200' + path
    except (requests.RequestException, ValueError, AttributeError):
        pass
    return None


def watch_date(value, day_only=False):
    try:
        raw_date = value + 'T00:00:00+00:00' if day_only else value
        watched = datetime.fromisoformat(raw_date.replace('Z', '+00:00'))
        if watched.tzinfo is None:
            raise ValueError('Missing timezone')
        return watched.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError) as exc:
        raise FetchError('Invalid watch date; existing output preserved.') from exc


def render_card(item, kind, poster=None):
    label = 'Episode' if kind == 'episodes' else 'Movie'
    if item is None:
        return f'<article class="card empty"><span class="label">{label}</span><p>No watch history yet.</p></article>'
    media = item['show' if kind == 'episodes' else 'movie']
    details = str(media.get('year') or '')
    if kind == 'episodes':
        episode = item['episode']
        season, number = episode.get('season'), episode.get('number')
        code = f'S{season:02d}E{number:02d}' if isinstance(season, int) and isinstance(number, int) else ''
        details = ' · '.join(p for p in [code, str(episode.get('title') or '')] if p)
    day_only = item.get('date_precision') == 'day'
    watched = watch_date(item['watched_at'], day_only)
    art = (f'<img class="poster" src="{escape(poster, quote=True)}" alt="" loading="lazy" width="80" height="120">'
           if poster else '<div class="poster placeholder" aria-hidden="true">▶</div>')
    date_label = watched.strftime('%d %b %Y' if day_only else '%d %b %Y · %H:%M UTC')
    date_value = item['watched_at'] if day_only else watched.isoformat()
    return (f'<article class="card">{art}<div class="details"><span class="label">{label}</span>'
            f'<h2>{escape(str(media["title"]))}</h2><p>{escape(details)}</p>'
            f'<time datetime="{date_value}">Watched {date_label}</time></div></article>')


def render_html(show, movie, posters=(None, None), fragment=False):
    style = Path(__file__).with_name('widget.css').read_text(encoding='utf-8')
    body = ('<style>' + style + '</style><section class="trakt-embed" aria-label="Recent watch history">'
            '<header><h1>Recently watched</h1><span class="badge">Trakt</span></header>'
            + render_card(show, 'episodes', posters[0]) + render_card(movie, 'movies', posters[1])
            + '<footer>Watch history from <a href="https://trakt.tv">Trakt</a>. '
            'Artwork from <a href="https://www.themoviedb.org">TMDB</a>.<br>'
            'This product uses the TMDB API but is not endorsed or certified by TMDB.</footer></section>')
    if fragment:
        return body + '\n'
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Recently watched · Trakt</title></head><body>' + body + '</body></html>\n')


def write_atomic(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as temp:
        name = temp.name
        temp.write(content)
    try:
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def main(argv=None):
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default='trakt_embed.html')
    parser.add_argument('--fragment', action='store_true', help='Generate an HTML fragment for Jekyll')
    parser.add_argument('--username', default=os.getenv('TRAKT_USERNAME', 'me'), help='Public Trakt username; me uses OAuth')
    parser.add_argument('--json-output', help='Also publish a minimal public JSON feed')
    parser.add_argument('--date-only', action='store_true', help='Publish UTC dates without watch times')
    args = parser.parse_args(argv)
    client, token = os.getenv('TRAKT_CLIENT_ID'), os.getenv('TRAKT_ACCESS_TOKEN')
    if not client or (args.username == 'me' and not token):
        print('Set TRAKT_CLIENT_ID, and TRAKT_ACCESS_TOKEN when using me.', file=sys.stderr)
        return 1
    headers = {'trakt-api-version': '2', 'trakt-api-key': client}
    if args.username == 'me':
        headers['Authorization'] = f'Bearer {token}'
    try:
        show = fetch_last_watched('episodes', headers, username=args.username)
        movie = fetch_last_watched('movies', headers, username=args.username)
        if args.date_only and args.json_output and (not show or not movie):
            raise FetchError('Expected both public histories; check profile visibility.')
        token = os.getenv('TMDB_ACCESS_TOKEN')
        posters = (get_tmdb_image(show['show'], 'tv', token) if show else None,
                   get_tmdb_image(movie['movie'], 'movie', token) if movie else None)
        if args.date_only:
            show, movie = (
                dict(item, watched_at=watch_date(item['watched_at']).date().isoformat(), date_precision='day')
                if item is not None else None for item in (show, movie)
            )
        html = render_html(show, movie, posters, args.fragment)
        feed = {'version': 1, 'items': []}
        for item, kind, poster in zip((show, movie), ('episodes', 'movies'), posters):
            if not item:
                continue
            media = item['show' if kind == 'episodes' else 'movie']
            episode = item.get('episode', {})
            feed['items'].append({'type': kind, 'title': media['title'], 'year': media.get('year'),
                                  'episode': episode.get('title'), 'season': episode.get('season'),
                                  'number': episode.get('number'), 'watched_at': item['watched_at'], 'poster': poster})
            if args.date_only:
                feed['items'][-1]['date_precision'] = 'day'
        serialized = json.dumps(feed, ensure_ascii=False, indent=2) + '\n'
        if args.date_only and args.json_output and Path(args.json_output).exists():
            try:
                prior = {i['type']: i for i in json.loads(Path(args.json_output).read_text())['items']}
            except (ValueError, TypeError, KeyError):
                prior = {}
            for item in feed['items']:
                old = prior.get(item['type'], {})
                same = all(old.get(k) == item[k] for k in ('title', 'episode', 'year', 'season', 'number'))
                if same and not item['poster'] and isinstance(old.get('poster'), str) and re.fullmatch(
                        r'https://image[.]tmdb[.]org/t/p/w200/[A-Za-z0-9_-]+[.](jpg|png|webp)', old['poster']):
                    item['poster'] = old['poster']
                print(item['type'], item['watched_at'], 'same title' if same else 'new title')
            serialized = json.dumps(feed, ensure_ascii=False, indent=2) + '\n'
            html = render_html(show, movie, [i['poster'] for i in feed['items']], args.fragment)
        write_atomic(args.output, html)
        if args.json_output:
            write_atomic(args.json_output, serialized)
    except AuthError as exc:
        print(str(exc), file=sys.stderr)
        return 10
    except (FetchError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f'Widget saved to {args.output}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
