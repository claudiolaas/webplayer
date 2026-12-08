import fcntl
import os
from pathlib import Path
from queue import Queue
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread

from media_info import can_remux, duration, probe
from prepare import QUALITY_LIMITS, fingerprint, prepare_video


def valid_name(name):
    return isinstance(name, str) and name and not name.startswith('.') and '/' not in name and '\x00' not in name


class Inbox:
    def __init__(self, root, ready):
        self.folder = root / 'Inbox'
        self.lock_path = root / '.prepare.lock'
        self.ready = ready
        self.folder.mkdir(parents=True, exist_ok=True)
        self.ready.mkdir(parents=True, exist_ok=True)
        self.jobs = {}
        self.pending = Queue()
        self.lock = Lock()
        self.stopped = Event()
        self.worker = None

    def source(self, name):
        if not valid_name(name):
            raise ValueError('Ungültiger Dateiname.')
        path = self.folder / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f'Datei ist nicht mehr in Inbox: {name}')
        return path

    def list_files(self):
        with self.lock:
            jobs = {name: job.copy() for name, job in self.jobs.items()}
        files = []
        if not self.folder.is_dir():
            return files
        for path in sorted(self.folder.iterdir(), key=lambda item: item.name.casefold()):
            if not valid_name(path.name) or path.is_symlink() or not path.is_file():
                continue
            info = probe(path)
            try:
                size = path.stat().st_size
            except OSError:
                continue
            try:
                output = self.ready / path.name
                last = (output / '.source').read_text() if (output / 'video.mp4').is_file() else ''
                prepared = next((quality for quality in (*QUALITY_LIMITS, 'copy')
                                 if last and last == fingerprint(path, quality)), None)
            except OSError:
                prepared = None
            files.append({
                'name': path.name, 'size': size, 'duration': duration(info),
                'fast': can_remux(info), 'prepared': prepared, 'job': jobs.get(path.name),
            })
        return files

    def add_jobs(self, entries):
        if not isinstance(entries, list) or not 0 < len(entries) <= 100:
            raise ValueError('Wähle bis zu 100 Dateien aus.')
        validated = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError('Ungültiger Auftrag.')
            name, quality = entry.get('name'), entry.get('quality')
            path = self.source(name)
            if quality not in (*QUALITY_LIMITS, 'copy') or (quality == 'copy' and not can_remux(probe(path))):
                raise ValueError(f'Diese Einstellung ist für {name} nicht verfügbar.')
            validated[name] = quality

        with self.lock:
            if self.stopped.is_set():
                raise ValueError('Der Webplayer wird beendet.')
            for name, quality in validated.items():
                if self.jobs.get(name, {}).get('status') in ('queued', 'running'):
                    continue
                self.jobs[name] = {'status': 'queued', 'quality': quality}
                self.pending.put((name, quality))
            if self.worker is None:
                self.worker = Thread(target=self.run, daemon=True)
                self.worker.start()

    def upload(self, name, reader, length):
        if not valid_name(name):
            raise ValueError('Ungültiger Dateiname.')
        self.folder.mkdir(parents=True, exist_ok=True)
        target = self.folder / name
        if target.exists() or target.is_symlink():
            raise FileExistsError(name)
        with NamedTemporaryFile(prefix='.upload-', dir=self.folder, delete=False) as output:
            temporary = Path(output.name)
            try:
                while length:
                    data = reader.read(min(length, 1024 * 1024))
                    if not data:
                        raise ValueError('Upload wurde abgebrochen.')
                    output.write(data)
                    length -= len(data)
                output.flush()
                os.link(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)

    def run(self):
        while not self.stopped.is_set():
            job = self.pending.get()
            if job is None or self.stopped.is_set():
                return
            name, quality = job
            with self.lock:
                self.jobs[name].update(status='running', progress=0, eta=None)

            def report(processed, total, elapsed):
                if self.stopped.is_set():
                    raise InterruptedError('Webplayer beendet.')
                with self.lock:
                    state = self.jobs[name]
                    state['progress'] = min(99, int(100 * processed / total)) if total else None
                    state['eta'] = max(0, round((total - processed) * elapsed / processed)) if total and processed else None
                    state['processed'] = processed

            try:
                ffmpeg = shutil.which('ffmpeg')
                if not ffmpeg:
                    raise ValueError('FFmpeg wurde nicht gefunden.')
                with self.lock_path.open('a') as conversion_lock:
                    try:
                        fcntl.flock(conversion_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raise ValueError('Eine Konvertierung im Terminal läuft bereits.') from None
                    prepare_video(self.source(name), ffmpeg, quality, ready=self.ready, on_progress=report)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                message = 'FFmpeg konnte diese Datei nicht verarbeiten.' if isinstance(error, subprocess.CalledProcessError) else str(error)
                with self.lock:
                    self.jobs[name].update(status='error', error=message)
            else:
                with self.lock:
                    self.jobs[name].update(status='ready', progress=100, eta=None)

    def close(self):
        self.stopped.set()
        self.pending.put(None)
        if self.worker is not None:
            self.worker.join(timeout=5)
