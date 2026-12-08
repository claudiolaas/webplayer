from hashlib import sha256
from html import unescape
import json
from math import isfinite
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

MAX_SUBTITLE_BYTES = 1024 * 1024
MAX_OFFSET_MS = 30_000
TIMESTAMP = r'(?:\d{1,4}:)?[0-5]\d:[0-5]\d[.,]\d{3}'
CUE_TIMING = re.compile(rf'^({TIMESTAMP})\s+-->\s+({TIMESTAMP})(?:\s|$)')
AUDIO_NAME = re.compile(r'audio-[0-9a-f]{24}--?\d{1,5}\.mp4')


def media_folder(root, route):
    return root / '.playback' / sha256(route.encode('utf-8')).hexdigest()


def write_subtitles(path, payload):
    if payload.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = payload.decode('utf-16')
    else:
        try:
            text = payload.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = payload.decode('cp1252')
    cues = []
    for block in re.split(r'\n[ \t]*\n', text.replace('\r\n', '\n').replace('\r', '\n').strip()):
        lines = block.splitlines()
        if not lines or re.match(r'^(WEBVTT|NOTE|STYLE|REGION)(?:\s|$)', lines[0]):
            continue
        for index, line in enumerate(lines[:2]):
            timing = CUE_TIMING.match(line.strip())
            if timing:
                break
        else:
            continue
        start, end = map(timestamp_seconds, timing.groups())
        cue = '\n'.join(lines[index + 1:]).strip()
        cue = unescape(re.sub(r'<[^<>]*>|\{\\[^}]*\}', '', cue))
        if end > start and cue:
            cues.append([start, end, cue])
    if not cues:
        raise ValueError('Keine lesbaren Untertitel gefunden. Wähle eine SRT- oder VTT-Datei.')
    cues.sort(key=lambda cue: cue[0])
    write_json(path, cues)
    return cues


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_watch_state(folder):
    try:
        state = json.loads((folder / 'watch.json').read_text(encoding='utf-8'))
        if isinstance(state, dict):
            return state
    except (FileNotFoundError, ValueError):
        pass
    return {}


def watch_update(data):
    if not isinstance(data, dict):
        raise ValueError('Ungültiger Wiedergabestand.')
    result = {}
    for key, maximum in (('position', 1_000_000), ('subtitle', MAX_OFFSET_MS), ('audio', MAX_OFFSET_MS)):
        if key not in data:
            continue
        value = data[key]
        minimum = 0 if key == 'position' else -maximum
        if type(value) not in (int, float) or not minimum <= value <= maximum or not isfinite(value):
            raise ValueError('Ungültiger Wiedergabestand.')
        result[key] = round(value, 2) if key == 'position' else round(value)
    if not result:
        raise ValueError('Kein Wiedergabestand angegeben.')
    return result


def timestamp_seconds(text):
    parts = text.replace(',', '.').split(':')
    return sum(float(part) * 60 ** place for place, part in enumerate(reversed(parts)))


def source_stamp(source):
    metadata = source.stat()
    key = f'{metadata.st_ino}:{metadata.st_size}:{metadata.st_mtime_ns}'
    return sha256(key.encode('ascii')).hexdigest()[:24]


def audio_filename(source, offset):
    return f'audio-{source_stamp(source)}-{offset}.mp4'


def audio_copy(source, folder, offset):
    stamp = source_stamp(source)
    output = folder / f'audio-{stamp}-{offset}.mp4'
    if output.is_file():
        return output

    folder.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(prefix='.audio-', suffix='.mp4', dir=folder, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        shift = f'adelay={offset}:all=1' if offset > 0 else (
            f'apad=pad_dur={-offset / 1000:.3f},atrim=start={-offset / 1000:.3f},asetpts=PTS-STARTPTS'
        )
        result = subprocess.run([
            'ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(source),
            '-map', '0:v:0', '-map', '0:a:0', '-c:v', 'copy',
            '-af', f'aresample=44100:async=1:first_pts=0,{shift},apad',
            '-c:a', 'aac', '-ac', '2', '-ar', '44100', '-b:a', '128k',
            '-shortest', '-movflags', '+faststart', str(temporary),
        ], capture_output=True, text=True, timeout=900)
        if result.returncode:
            if 'matches no streams' in result.stderr:
                raise ValueError('Dieses Video hat keine Tonspur.')
            raise OSError(result.stderr.strip() or 'FFmpeg konnte den Ton nicht verschieben.')
        if stamp != source_stamp(source):
            raise ValueError('Die Videodatei wurde aktualisiert. Bitte erneut versuchen.')
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    for previous in folder.glob('audio-*.mp4'):
        if previous != output and AUDIO_NAME.fullmatch(previous.name):
            previous.unlink(missing_ok=True)
    return output
