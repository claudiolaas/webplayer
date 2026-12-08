from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
from string import Template
from subprocess import TimeoutExpired
from threading import Lock
from time import time
from urllib.parse import parse_qs, quote, unquote

from inbox import Inbox
from media_info import duration, probe
from playback import (
    AUDIO_NAME, MAX_OFFSET_MS, MAX_SUBTITLE_BYTES, audio_copy, audio_filename,
    media_folder, read_watch_state, source_stamp, watch_update, write_json, write_subtitles,
)
from prepare import HEALTH, PORT, READY, ROOT, tv_address

FILM_PATH = ROOT / 'Stromberg-TV-Film.mp4'
STEREO_PATH = ROOT / 'Stromberg-TV-Stereo.mp4'
AUDIO_LOCK = Lock()
WATCH_LOCK = Lock()


def library():
    videos = {}
    if FILM_PATH.is_file():
        videos['/film.mp4'] = 'Stromberg: Wieder alles wie immer'
    for folder in sorted(READY.glob('*'), key=lambda path: path.name.casefold()):
        if ready_video(folder.name):
            videos[f'/videos/{quote(folder.name, safe="")}/video.mp4'] = folder.name
    return videos


def ready_video(name):
    if not name or name in ('.', '..') or '/' in name or '\x00' in name:
        return None
    folder = READY / name
    video = folder / 'video.mp4'
    if not folder.is_symlink() and not video.is_symlink() and video.is_file():
        return video
    return None


def library_video(route):
    if route == '/film.mp4' and FILM_PATH.is_file():
        return FILM_PATH
    if route.startswith('/videos/') and route.endswith('/video.mp4'):
        return ready_video(unquote(route[len('/videos/'):-len('/video.mp4')]))
    return None


def clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02}:{seconds:02}' if hours else f'{minutes}:{seconds:02}'


def adjusted_url(video, name):
    return '/audio-sync?video=' + quote(video, safe='') + '&file=' + name


def render_home(selected, resume=False):
    videos = library()
    entries = []
    continuing = []
    selected_state = {}
    for url, title in videos.items():
        path = library_video(url)
        if path is None:
            continue
        folder = media_folder(ROOT, url)
        state = read_watch_state(folder)
        position = state.get('position', 0)
        runtime = duration(probe(path))
        if position <= 2 or (runtime and position >= runtime - min(15, runtime * .02)):
            position = 0
        try:
            added = path.stat().st_mtime
        except FileNotFoundError:
            continue
        current = ' aria-current="true"' if url == selected else ''
        target = '/?video=' + quote(url, safe='')
        label = f'<span>{escape(title)}</span>'
        length = f'<small>{clock(runtime)}</small>' if runtime else ''
        entries.append((added, f'<li><a href="{target}#player"{current}>{label}{length}</a></li>'))
        if position:
            hint = f'<small>Weiter ab {clock(position)}</small>'
            continuing.append((state.get('watched', 0), f'<li><a href="{target}&amp;resume=1#player">{label}{hint}</a></li>'))
        if url == selected:
            selected_state = dict(state, position=position)
    listing = '<ul>' + ''.join(item for _, item in sorted(entries, reverse=True)) + '</ul>' if entries else (
        '<p>Im Ordner Inbox kannst du Videos ablegen. '
        'Starte anschließend Start Webplayer.command auf dem Mac.</p>'
    )
    resume_list = ''
    if continuing:
        resume_list = '<section aria-labelledby="resume-title"><h2 id="resume-title">Weiterschauen</h2><ul>'
        resume_list += ''.join(item for _, item in sorted(continuing, reverse=True)) + '</ul></section>'
    player = ''
    if selected in videos:
        audio = selected_state.get('audio', 0)
        src = selected
        if audio:
            path = library_video(selected)
            name = audio_filename(path, audio) if path else ''
            if name and (media_folder(ROOT, selected) / name).is_file():
                src = adjusted_url(selected, name)
        preset = (
            f' data-original-src="{escape(selected, quote=True)}"'
            f' data-position="{selected_state.get("position", 0) if resume else 0}"'
            f' data-subtitle-offset="{selected_state.get("subtitle", 0)}"'
            f' data-audio-offset="{audio}" data-audio-applied="{audio if src != selected else 0}"'
        )
        player = (
            f'<section id="player"><h2>{escape(videos[selected])}</h2>'
            '<div class="video-stage">'
            f'<video id="video" src="{escape(src, quote=True)}"{preset} controls playsinline preload="none"></video>'
            '<button id="picture-toggle" type="button" tabindex="-1" aria-label="Wiedergabe starten" hidden></button>'
            '<div id="captions" hidden><span></span></div></div>'
            '<div class="actions"><button id="play" type="button">Wiedergabe starten</button>'
            f'<a href="{escape(selected, quote=True)}">Video direkt öffnen</a></div>'
            '<p id="status" role="status"></p></section>'
        )
    template = Template((ROOT / 'full.html').read_text(encoding='utf-8'))
    return template.substitute(library=listing, player=player + resume_list).encode('utf-8')


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        self.serve(send_body=True)

    def do_HEAD(self):
        self.serve(send_body=False)

    def do_POST(self):
        route, _, query = self.path.partition('?')
        if route in ('/inbox/queue', '/inbox/upload'):
            self.update_inbox(route, parse_qs(query))
            return
        if route in ('/subtitles', '/audio-sync', '/watch-state'):
            self.update_playback(route, parse_qs(query))
            return
        if self.path != '/status':
            self.send_error(404)
            return
        try:
            size = int(self.headers.get('Content-Length', 0))
        except ValueError:
            self.send_error(400)
            return
        if not 0 <= size <= 4096:
            self.send_error(413)
            return
        self.log_message('TV %s', self.rfile.read(size).decode('utf-8', 'replace'))
        self.respond(204, 'text/plain', b'', send_body=False)

    def respond_json(self, status, payload, send_body=True):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.respond(status, 'application/json; charset=utf-8', body, send_body)

    def is_local_dashboard(self):
        host = self.headers.get('Host', '').lower()
        port = self.server.server_port
        return self.client_address[0] == '127.0.0.1' and host in (f'127.0.0.1:{port}', f'localhost:{port}')

    def update_inbox(self, route, query):
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            length = 0
        if not self.is_local_dashboard() or self.headers.get('X-Webplayer-Request') != '1':
            self.close_connection = True
            self.respond_json(403, {'error': 'Inbox ist nur auf dem Mac verfügbar.'})
            return
        limit = 64 * 1024 if route == '/inbox/queue' else 100 * 1024**3
        if not 0 < length <= limit:
            self.close_connection = True
            self.respond_json(413, {'error': 'Ungültige Dateigröße.'})
            return
        try:
            if route == '/inbox/queue':
                self.server.inbox.add_jobs(json.loads(self.rfile.read(length)))
            else:
                self.server.inbox.upload(query.get('name', [''])[0], self.rfile, length)
            self.respond_json(200, {'ok': True})
        except FileExistsError:
            self.close_connection = True
            self.respond_json(409, {'error': 'Diese Datei liegt bereits in Inbox.'})
        except ValueError as error:
            self.close_connection = True
            self.respond_json(422, {'error': str(error)})
        except OSError as error:
            self.close_connection = True
            self.log_error('Inbox update: %s', error)
            self.respond_json(500, {'error': 'Die Datei konnte auf dem Mac nicht gespeichert werden.'})

    def update_playback(self, route, query):
        video = query.get('video', [''])[0]
        source = library_video(video)
        limit = {'/subtitles': MAX_SUBTITLE_BYTES, '/audio-sync': 16, '/watch-state': 256}[route]
        try:
            length = int(self.headers.get('Content-Length', 0))
        except ValueError:
            length = 0
        if self.headers.get('X-Webplayer-Request') != '1' or source is None or not 0 < length <= limit:
            self.close_connection = True
            self.respond_json(400, {'error': 'Ungültige Anfrage oder Datei zu groß.'})
            return

        body = self.rfile.read(length)
        folder = media_folder(ROOT, video)
        try:
            if route == '/watch-state':
                changes = watch_update(json.loads(body))
                with WATCH_LOCK:
                    state = read_watch_state(folder)
                    if 'position' in changes:
                        changes['watched'] = time()
                    state.update(changes)
                    write_json(folder / 'watch.json', state)
                self.respond_json(200, {'ok': True})
                return
            if route == '/subtitles':
                cues = write_subtitles(folder / 'subtitles.json', body)
                self.respond_json(200, cues)
                return
            if not re.fullmatch(rb'-?\d{1,5}', body) or abs(int(body)) > MAX_OFFSET_MS:
                raise ValueError('Der Tonversatz muss zwischen −30 und +30 Sekunden liegen.')
            offset = int(body)
            if offset == 0:
                self.respond_json(200, {'url': video})
                return
            if not AUDIO_LOCK.acquire(blocking=False):
                self.respond_json(409, {'error': 'Der Mac bearbeitet bereits eine Tonspur. Bitte gleich erneut versuchen.'})
                return
            try:
                output = audio_copy(source, folder, offset)
            finally:
                AUDIO_LOCK.release()
            url = adjusted_url(video, output.name)
            self.respond_json(200, {'url': url})
        except UnicodeDecodeError:
            self.respond_json(422, {'error': 'Untertitel konnten nicht gelesen werden. Speichere die Datei als UTF-8.'})
        except ValueError as error:
            self.respond_json(422, {'error': str(error)})
        except (OSError, TimeoutExpired) as error:
            self.log_error('Playback update: %s', error)
            self.respond_json(500, {'error': 'Die Änderung konnte auf dem Mac nicht gespeichert werden.'})

    def serve_playback(self, route, query, send_body):
        video = query.get('video', [''])[0]
        source = library_video(video)
        if source is None:
            self.send_error(404)
            return
        folder = media_folder(ROOT, video)
        if route == '/subtitles':
            subtitles = folder / 'subtitles.json'
            try:
                data = subtitles.read_bytes()
            except FileNotFoundError:
                data = b'[]'
            self.respond(200, 'application/json; charset=utf-8', data, send_body)
            return
        name = query.get('file', [''])[0]
        if not AUDIO_NAME.fullmatch(name) or not name.startswith('audio-' + source_stamp(source) + '-'):
            self.send_error(404)
            return
        self.serve_file(folder / name, send_body)

    def respond(self, status, content_type, payload, send_body):
        self.send_response(status)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        if send_body:
            self.wfile.write(payload)

    def serve(self, send_body):
        route, _, query = self.path.partition('?')
        if route in ('/inbox', '/inbox/state'):
            if not self.is_local_dashboard():
                self.send_error(403)
            elif route == '/inbox':
                self.respond(200, 'text/html; charset=utf-8', (ROOT / 'inbox.html').read_bytes(), send_body)
            else:
                self.respond_json(200, {'tvUrl': tv_address(), 'files': self.server.inbox.list_files()}, send_body)
            return
        if route == '/':
            options = parse_qs(query)
            selected = options.get('video', [''])[0]
            resume = options.get('resume') == ['1']
            self.respond(200, 'text/html; charset=utf-8', render_home(selected, resume), send_body)
            return
        if route == '/health':
            self.respond(200, 'text/plain', HEALTH, send_body)
            return
        if route in ('/subtitles', '/audio-sync'):
            self.serve_playback(route, parse_qs(query), send_body)
            return

        path = {'/test.mp4': FILM_PATH, '/stereo.mp4': STEREO_PATH}.get(route) or library_video(route)
        if re.fullmatch(r'/hls/(film\.m3u8|part[0-9]+\.ts)', route):
            path = ROOT / route.lstrip('/')
        if path is None:
            self.send_error(404)
            return
        self.serve_file(path, send_body)

    def serve_file(self, path, send_body):
        try:
            media = path.open('rb')
        except OSError:
            self.send_error(404, 'Video nicht gefunden')
            return
        with media:
            size = os.fstat(media.fileno()).st_size
            header = self.headers.get('Range')
            start, end = 0, size - 1
            if header:
                match = re.fullmatch(r'bytes=(\d*)-(\d*)', header.strip())
                if match and match[1]:
                    start = int(match[1])
                    if match[2]:
                        end = min(int(match[2]), end)
                elif match and match[2] and int(match[2]):
                    start = max(0, size - int(match[2]))
                else:
                    start = size
                if start > end:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{size}')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return

            content_type = {
                '.m3u8': 'application/vnd.apple.mpegurl',
                '.ts': 'video/mp2t',
            }.get(path.suffix, 'video/mp4')
            remaining = end - start + 1
            self.send_response(206 if header else 200)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Type', content_type)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Content-Length', str(remaining))
            if header:
                self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            self.end_headers()
            if send_body:
                media.seek(start)
                try:
                    while remaining:
                        chunk = media.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass


class WebplayerServer(ThreadingHTTPServer):
    def server_close(self):
        if hasattr(self, 'inbox'):
            self.inbox.close()
        super().server_close()


def make_server(address=('0.0.0.0', PORT), *, root=None, ready=None):
    server = WebplayerServer(address, Handler)
    server.inbox = Inbox(ROOT if root is None else root, READY if ready is None else ready)
    return server


if __name__ == '__main__':
    with make_server() as server:
        server.serve_forever()
