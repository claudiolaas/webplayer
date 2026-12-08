from datetime import timedelta
import errno
import fcntl
from http.client import HTTPConnection, HTTPException
from math import ceil
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from time import monotonic

from media_info import can_remux, duration, probe

ROOT = Path(__file__).resolve().parent
READY = ROOT / 'Ready'
PORT = 8002
HEALTH = b'webplayer-library\n'
INBOX = ROOT / 'Inbox'
ENCODING_VERSION = 2
DEFAULT_QUALITY = '4K'
QUALITY_LIMITS = {
    '720p': (1280, 720),
    '1080p': (1920, 1080),
    '4K': (3840, 2160),
}


def choose_quality():
    choices = {'1': '720p', '2': '1080p', '3': '4K', '0': None, '': DEFAULT_QUALITY}
    print('\nMaximale Auflösung für alle Videos in Inbox')
    print('  1  720p')
    print('  2  1080p')
    print('  3  Originalauflösung bis 4K (Standard)')
    print('  0  Webplayer ohne Konvertierung öffnen')
    while True:
        try:
            choice = input('Auswahl [3]: ').strip()
        except EOFError:
            return None
        if choice in choices:
            return choices[choice]
        print('Bitte 0, 1, 2 oder 3 eingeben.')


def fingerprint(source, quality=DEFAULT_QUALITY):
    metadata = source.stat()
    resolution = '' if quality == DEFAULT_QUALITY else f':{quality}'
    return f'{ENCODING_VERSION}:{metadata.st_size}:{metadata.st_mtime_ns}{resolution}\n'


def video_duration(source):
    return duration(probe(source))


def progress_line(processed, duration, elapsed):
    position = timedelta(seconds=int(processed))
    if duration is None:
        return f'Verarbeitet {position}'
    percent = min(99, int(100 * processed / duration))
    filled = percent // 5
    bar = '#' * filled + '-' * (20 - filled)
    total = timedelta(seconds=ceil(duration))
    remaining = max(0, duration - processed)
    eta = timedelta(seconds=ceil(remaining * elapsed / processed)) if processed else '…'
    return f'[{bar}] {percent:2d}%  {position} / {total}  |  Restzeit ca. {eta}'


def run_conversion(command, source, on_progress=None):
    if on_progress is None and not sys.stdout.isatty():
        subprocess.run([command[0], '-stats', *command[1:]], check=True)
        return

    duration = video_duration(source)
    args = [command[0], '-nostats', '-stats_period', '1', '-progress', 'pipe:1', *command[1:]]
    started = monotonic()
    processed = 0.0
    with subprocess.Popen(args, stdout=subprocess.PIPE, text=True, errors='replace') as encoder:
        try:
            for line in encoder.stdout:
                key, _, value = line.strip().partition('=')
                if key == 'out_time_us':
                    try:
                        processed = max(processed, int(value) / 1_000_000)
                    except ValueError:
                        continue
                elif key == 'progress' and value == 'continue':
                    elapsed = monotonic() - started
                    if on_progress is None:
                        status = progress_line(processed, duration, elapsed)
                        print(f'\r{status}\x1b[K', end='', flush=True)
                    else:
                        on_progress(processed, duration, elapsed)
            returncode = encoder.wait()
        except (InterruptedError, KeyboardInterrupt):
            if encoder.poll() is None:
                encoder.terminate()
            raise
        finally:
            if on_progress is None:
                print(flush=True)

    if returncode:
        raise subprocess.CalledProcessError(returncode, args)
    if duration is not None and on_progress is None:
        print('[####################] 100%', flush=True)


def prepare_video(source, ffmpeg, quality=DEFAULT_QUALITY, *, ready=None, on_progress=None):
    folder = (READY if ready is None else ready) / source.name
    if folder.is_symlink():
        raise OSError('Der Zielordner ist ein symbolischer Link.')
    folder.mkdir(exist_ok=True)
    output = folder / 'video.mp4'
    state = folder / '.source'
    version = fingerprint(source, quality)
    if output.is_file() and state.is_file() and state.read_text() == version:
        print(f'Bereits fertig: {source.name}', flush=True)
        return

    if quality == 'copy':
        if not can_remux(probe(source)):
            raise ValueError('Die Datei ist nicht für den Schnellimport geeignet.')
        encoding = ['-c', 'copy']
    else:
        width, height = QUALITY_LIMITS[quality]
        encoding = [
            '-vf', f"scale='min({width},iw)':'min({height},ih)':force_original_aspect_ratio=decrease:"
            'force_divisible_by=2:reset_sar=1,fps=25',
            '-c:v', 'libx264', '-preset', 'veryfast', '-profile:v', 'baseline', '-level:v', '5.1',
            '-pix_fmt', 'yuv420p', '-crf', '21', '-maxrate', '16M', '-bufsize', '32M',
            '-c:a', 'aac', '-ac', '2', '-ar', '44100', '-b:a', '128k',
        ]

    print(f'Konvertiere ({quality}): {source.name}', flush=True)
    with NamedTemporaryFile(prefix='.converting-', suffix='.mp4', dir=folder, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        run_conversion([
            ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'warning', '-xerror', '-y',
            '-i', str(source), '-map', '0:V:0', '-map', '0:a:0?',
            *encoding,
            '-map_metadata', '-1', '-map_chapters', '-1', '-movflags', '+faststart',
            str(temporary),
        ], source, on_progress)
        if fingerprint(source, quality) != version:
            raise OSError('Die Quelldatei wurde beim Lesen verändert. Bitte erneut starten.')
        state.unlink(missing_ok=True)
        temporary.replace(output)
        state.write_text(version)
    finally:
        temporary.unlink(missing_ok=True)
    print(f'Fertig: {source.name}', flush=True)


def prepare_inbox(ask_quality=False):
    INBOX.mkdir(exist_ok=True)
    READY.mkdir(exist_ok=True)
    with (ROOT / '.prepare.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Ein anderes Fenster bereitet bereits Videos vor.', flush=True)
            return False

        sources = sorted(
            (path for path in INBOX.iterdir() if not path.name.startswith('.')
             and not path.is_symlink() and path.is_file()),
            key=lambda path: path.name.casefold(),
        )
        if not sources:
            print(f'Inbox ist leer: {INBOX}', flush=True)
            return True
        quality = choose_quality() if ask_quality else DEFAULT_QUALITY
        if quality is None:
            return True
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            print('FFmpeg wurde nicht gefunden. Neue Videos können nicht vorbereitet werden.', flush=True)
            return True
        for source in sources:
            try:
                prepare_video(source, ffmpeg, quality)
            except (OSError, subprocess.CalledProcessError) as error:
                print(f'Fehler bei {source.name}: {error}', flush=True)
    return True


def tv_address():
    interfaces = subprocess.run(['/sbin/ifconfig'], capture_output=True, text=True, check=False)
    for section in re.split(r'(?m)(?=^\S+: flags=)', interfaces.stdout):
        if re.match(r'en\d+:', section):
            address = re.search(r'(?m)^\s+inet (\d+\.\d+\.\d+\.\d+) ', section)
            if address:
                return f'http://{address[1]}:{PORT}'
    return f'http://<IP-deines-Macs>:{PORT}'


def already_running(path='/health'):
    connection = HTTPConnection('127.0.0.1', PORT, timeout=1)
    try:
        connection.request('GET', path)
        response = connection.getresponse()
        return response.status == 200 and (path != '/health' or response.read(len(HEALTH) + 1) == HEALTH)
    except (OSError, HTTPException, ValueError):
        return False
    finally:
        connection.close()


def main():
    from server_full import make_server

    dashboard = '--dashboard' in sys.argv
    local_url = f'http://127.0.0.1:{PORT}/inbox'
    if not dashboard and not prepare_inbox(ask_quality=sys.stdin.isatty()):
        return 0
    address = tv_address()
    try:
        server = make_server(root=ROOT, ready=READY)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            if already_running():
                if dashboard:
                    if already_running('/inbox'):
                        open_dashboard(local_url)
                    else:
                        print('Der bisherige Webplayer läuft noch. Beende ihn mit Ctrl+C und öffne den Launcher erneut.', flush=True)
                print(f'Webplayer läuft bereits. Am Fernseher neu laden: {address}', flush=True)
                return 0
            print(f'Port {PORT} ist von einem anderen Dienst belegt.', flush=True)
            return 1
        raise

    print(f'Am Fernseher öffnen: {address}', flush=True)
    print('Dieses Fenster geöffnet lassen. Zum Stoppen Ctrl+C drücken.', flush=True)
    if dashboard:
        open_dashboard(local_url)
    with server:
        server.serve_forever()
    return 0


def open_dashboard(url):
    print(f'Inbox öffnen: {url}', flush=True)
    try:
        subprocess.Popen(['/usr/bin/open', url])
    except OSError:
        pass


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print('\nWebplayer beendet.', flush=True)
