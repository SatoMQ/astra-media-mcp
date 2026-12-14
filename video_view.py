"""Process-local, timestamped JPEG and PCM views of a local video."""

import io
import math
import secrets
import threading
import wave
from fractions import Fraction
from pathlib import Path

import av

from media import INPUT_OPTIONS

RATE = 16000
MAX_PIXELS = 8_000_000
MAX_JPEG_BYTES = 4 * 1024 * 1024
MAX_SECONDS = 30
# A 600-frame GOP plus one second of seek margin at 60 fps and the target.
MAX_SPARSE_DECODE = 661
_sources = {}
_cursors = {}
_lock = threading.Lock()


def _remember(cache, item, limit):
    token = secrets.token_urlsafe(24)
    with _lock:
        if len(cache) >= limit:
            del cache[next(iter(cache))]
        cache[token] = item
    return token


def _lookup(cache, key, name):
    with _lock:
        if not isinstance(key, str) or key not in cache:
            raise ValueError(f"Unknown or expired {name}")
        return cache[key]


def _open(path):
    return av.open(
        str(path), options={"protocol_whitelist": "file", "format_whitelist": INPUT_OPTIONS[-1]}
    )


def _identity(path):
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def get_metadata(path: str) -> dict:
    """Register a local file. Times are relative to the container start."""
    if not isinstance(path, str) or path.startswith(("//", "\\\\")):
        raise ValueError("Expected a local video path")
    file = Path(path).resolve()
    if not file.is_file():
        raise ValueError("Expected a local video file")
    identity = _identity(file)
    with _open(file) as source:
        if not source.streams.video or not source.duration or source.duration <= 0:
            raise ValueError("Expected video with a known duration")
        stream = source.streams.video[0]
        origin = Fraction(source.start_time or 0, av.time_base)
        meta = {
            "duration": source.duration / av.time_base,
            "width": stream.codec_context.width,
            "height": stream.codec_context.height,
            "fps": float(stream.average_rate) if stream.average_rate else None,
            "has_audio": bool(source.streams.audio),
            "time_base": str(stream.time_base),
            "origin_seconds": float(origin),
        }
        meta["source_fps"] = meta["fps"]
    ref = _remember(_sources, (file, identity, origin, meta), 256)
    return {**meta, "source_ref": ref}


def _seek(source, origin, start):
    if start > 1:
        source.seek(math.floor((origin + start - 1) * av.time_base))


def _wav(path, origin, start, end):
    # Quantize absolute endpoints once so adjacent pages share a sample boundary.
    first = round(start * RATE)
    count = round(end * RATE) - first
    pcm = bytearray(count * 2)
    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    expected = None

    def place(frame):
        nonlocal expected
        offset = round((frame.pts * frame.time_base - origin) * RATE) - first
        # Coarse container clocks round each packet independently. Keep contiguous
        # samples together within one source tick, respecting larger PTS gaps.
        if expected is not None and abs(offset - expected) <= tolerance:
            offset = expected
        expected = offset + frame.samples
        lo, hi = max(0, offset), min(count, offset + frame.samples)
        if hi > lo:
            pcm[2 * lo : 2 * hi] = bytes(frame.planes[0])[2 * (lo - offset) : 2 * (hi - offset)]

    with _open(path) as source:
        tolerance = math.ceil(source.streams.audio[0].time_base * RATE) + 1
        _seek(source, origin, start)
        for frame in source.decode(audio=0):
            if frame.pts is None:
                raise ValueError("Missing audio presentation timestamp")
            if frame.pts * frame.time_base >= origin + end:
                break
            for output in resampler.resample(frame):
                place(output)
        for output in resampler.resample(None):
            place(output)
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, RATE, count, "NONE", ""))
        wav.writeframes(pcm)
    return data.getvalue()


def _samples(source, origin, start, begin, finish, rate, last):
    """Walk dense pages sequentially, seeking across large gaps between targets."""
    stream = source.streams.video[0]
    sparse = rate <= Fraction(1, 5) and finish - begin > MAX_SECONDS
    # Two rounded PTS can differ from the nominal period by up to one tick.
    # Only relax the next slot threshold, never the actual page bounds.
    tolerance = Fraction(0)
    tick_size = Fraction(stream.time_base.numerator, stream.time_base.denominator)
    if not sparse and stream.average_rate == rate and (1 / rate) % tick_size:
        tolerance = min(tick_size, 1 / (4 * rate))
    target = max(begin, start + (last + 1) / rate - tolerance)
    if not sparse:
        _seek(source, origin, begin)
    while target < finish:
        if sparse and target >= 1:
            # MP4 keyframe indexes can use DTS. Seek before the target so
            # reordered B-frames preceding the next keyframe remain visible.
            tick = math.floor((origin + target - 1) / stream.time_base)
            source.seek(tick, stream=stream, backward=True)
        for index, frame in enumerate(source.decode(video=0)):
            if sparse and index >= MAX_SPARSE_DECODE:
                raise ValueError(f"Sparse seek exceeded {MAX_SPARSE_DECODE} decoded frames")
            if frame.pts is None:
                raise ValueError("Missing video presentation timestamp")
            stamp = frame.pts * frame.time_base - origin
            if stamp >= finish:
                return
            if stamp < target:
                continue
            slot = max(last + 1, (stamp - start) * rate // 1)
            yield frame, stamp, slot
            # A gap in a VFR stream can skip several requested slots.
            last = slot
            target = start + (slot + 1) / rate - tolerance
            if target >= finish:
                return
            if sparse:
                break
        else:
            return


def video_view(
    source_ref: str,
    start: float = 0,
    end: float | None = None,
    fps: float = 1,
    *,
    max_width: int = 960,
    max_height: int = 540,
    crop: list[int] | None = None,
    include_audio: bool = True,
    include_frames: bool = True,
    max_frames: int = 12,
    cursor: str | None = None,
) -> tuple[dict, list[bytes], bytes | None]:
    """First actual frame per nonempty [start+i/fps,start+(i+1)/fps) slot.

    Crop in source pixels [x,y,width,height], then fit without upscaling.
    Omitted end selects up to 600 seconds. WAV pages cover at most 30 seconds.
    Disable both outputs to inspect the requested range without decoding.
    Repeat the original request with next_cursor to advance one page.
    """
    path, identity, origin, meta = _lookup(_sources, source_ref, "source_ref")
    if not path.is_file() or _identity(path) != identity:
        raise ValueError("Source changed. Request metadata again")
    if end is None and type(start) in (int, float):
        end = min(meta["duration"], start + 600)
    if any(
        type(x) not in (int, float) or (type(x) is float and not math.isfinite(x))
        for x in (start, end, fps)
    ):
        raise ValueError("Expected finite start, end and fps")
    if not 0 <= start < end <= meta["duration"] or not 0 < fps <= 60:
        raise ValueError("Expected 0 <= start < end <= duration and 0 < fps <= 60")
    for value, limit in ((max_width, 4096), (max_height, 4096), (max_frames, 24)):
        if type(value) is not int or not 1 <= value <= limit:
            raise ValueError(f"Expected an integer in 1..{limit}")
    if type(include_audio) is not bool or type(include_frames) is not bool:
        raise ValueError("Expected boolean include_audio and include_frames")
    if crop is None:
        crop = [0, 0, meta["width"], meta["height"]]
    if not isinstance(crop, list) or len(crop) != 4 or any(type(n) is not int for n in crop):
        raise ValueError("Expected crop [x,y,width,height] in source pixels")
    x, y, w, h = crop
    if min(x, y) < 0 or min(w, h) <= 0 or x + w > meta["width"] or y + h > meta["height"]:
        raise ValueError("Crop outside video")

    start, end, rate = (Fraction(str(n)) for n in (start, end, fps))
    request = (
        source_ref,
        start,
        end,
        rate,
        max_width,
        max_height,
        tuple(crop),
        include_audio,
        include_frames,
        max_frames,
    )
    begin, last = start, -1
    if cursor is not None:
        original, begin, last = _lookup(_cursors, cursor, "cursor")
        if original != request:
            raise ValueError("Cursor belongs to a different request")
    want_audio = include_audio and meta["has_audio"]
    finish = min(end, begin + MAX_SECONDS) if want_audio else end
    rows, images = [], []
    size = pixels = 0
    if include_frames:
        with _open(path) as source:
            for frame, stamp, slot in _samples(source, origin, start, begin, finish, rate, last):
                boundary = min(stamp, max(begin, start + slot / rate))
                if len(rows) == max_frames:
                    finish = boundary
                    break
                image = frame.to_image()
                if (x, y, w, h) != (0, 0, *image.size):
                    image = image.crop((x, y, x + w, y + h))
                image.thumbnail((max_width, max_height))
                buffer = io.BytesIO()
                image.save(buffer, "JPEG", quality=85)
                data = buffer.getvalue()
                size += len(data)
                pixels += image.width * image.height
                if size > MAX_JPEG_BYTES or pixels > MAX_PIXELS:
                    if not rows:
                        raise ValueError("Frame exceeds page budget. Reduce resolution")
                    finish = boundary
                    break
                last = slot
                rows.append(
                    {
                        "pts": frame.pts,
                        "seconds": float(stamp),
                        "width": image.width,
                        "height": image.height,
                        "bytes": len(data),
                    }
                )
                images.append(data)

    audio = _wav(path, origin, begin, finish) if want_audio else None
    token = _remember(_cursors, (request, finish, last), 1024) if finish < end else None
    manifest = {
        "source_ref": source_ref,
        "start": float(start),
        "end": float(end),
        "fps": float(rate),
        "source_fps": meta["source_fps"],
        "has_audio": meta["has_audio"],
        "page_start": float(begin),
        "page_end": float(finish),
        "next_cursor": token,
        "time_base": meta["time_base"],
        "origin_seconds": float(origin),
        "crop": crop,
        "frames": rows,
        "audio": {"sample_rate": RATE, "channels": 1, "bytes": len(audio)} if audio else None,
    }
    return manifest, images, audio
