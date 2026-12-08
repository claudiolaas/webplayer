from functools import lru_cache
import json
from math import isfinite
import re
import subprocess


def probe(path):
    try:
        version = path.stat()
    except OSError:
        return {}
    return read_media(str(path), version.st_size, version.st_mtime_ns, version.st_ino)


@lru_cache(maxsize=128)
def read_media(path, size, modified, inode):
    try:
        result = subprocess.run([
            'ffprobe', '-v', 'error', '-show_entries',
            'format=duration:stream=codec_type,codec_name,profile,width,height,avg_frame_rate,'
            'pix_fmt,field_order,level,channels,sample_rate,sample_aspect_ratio:'
            'stream_disposition=attached_pic', '-of', 'json', path,
        ], check=True, capture_output=True, text=True, timeout=10)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def duration(info):
    try:
        seconds = float(info.get('format', {}).get('duration', 0))
    except (TypeError, ValueError):
        return None
    return seconds if isfinite(seconds) and seconds > 0 else None


def can_remux(info):
    streams = info.get('streams', [])
    video = next((track for track in streams if track.get('codec_type') == 'video'
                  and not track.get('disposition', {}).get('attached_pic')), {})
    audio = next((track for track in streams if track.get('codec_type') == 'audio'), None)
    frame_rate = re.fullmatch(r'(\d+)/(\d+)', video.get('avg_frame_rate', ''))
    return (
        video.get('codec_name') == 'h264'
        and video.get('profile') == 'Constrained Baseline'
        and 0 < video.get('level', 0) <= 51
        and video.get('pix_fmt') == 'yuv420p'
        and video.get('field_order') == 'progressive'
        and 0 < video.get('width', 0) <= 3840
        and 0 < video.get('height', 0) <= 2160
        and video.get('sample_aspect_ratio') in ('1:1', None)
        and frame_rate is not None and 0 < int(frame_rate[2])
        and 0 < int(frame_rate[1]) <= 25 * int(frame_rate[2])
        and (audio is None or (
            audio.get('codec_name') == 'aac' and audio.get('profile') == 'LC'
            and audio.get('channels') == 2 and audio.get('sample_rate') == '44100'
        ))
    )
