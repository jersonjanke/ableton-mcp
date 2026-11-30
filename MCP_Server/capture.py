"""Server side of the resample capture (item 1.1): finalize, copy and describe the recorded file.

The Remote Script records Live's Main output into a temporary track and reports
the file Live wrote (``Clip.file_path``). This module runs on the same machine
as Live. It waits until Live has finished that file, copies it into
``%LOCALAPPDATA%\\ableton-mcp-jj\\capturas\\`` (never overwriting anything)
with a ``.json`` of metadata next to it, and appends a line to
``manifest.jsonl``. The original stays where Live wrote it: ``Samples\\Recorded``
of the set, or Live's temporary folder for an unsaved set.

Only the standard library is required; ``soundfile``/``numpy`` (the
``analysis`` extra) add frame-count checks and the clipping warning.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

TERMINAL_STATES = ("done", "failed", "cancelled", "aborted")
READY_TIMEOUT_S = 10.0
READY_POLL_S = 0.25
COPY_RETRIES = 10
COPY_RETRY_S = 0.2
MAX_NAME_ATTEMPTS = 999
CLIP_PEAK_DBFS = -0.01
_JOB_ID = re.compile(r"[0-9a-f]{32}\Z")


class CaptureError(Exception):
    """A capture could not be finalized; ``code`` is stable, ``details`` JSON-ready."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def captures_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / "AppData" / "Local"
    return root / "ableton-mcp-jj" / "capturas"


def _soundfile():
    try:
        import soundfile
    except ImportError:  # pragma: no cover - the analysis extra is not installed
        return None
    return soundfile


def audio_info(path: str | os.PathLike) -> dict | None:
    """frames/sample_rate/channels/subtype, or None without soundfile. Raises on unreadable files."""
    sf = _soundfile()
    if sf is None:
        return None
    info = sf.info(os.fspath(path))
    return {"frames": int(info.frames), "sample_rate": int(info.samplerate), "channels": int(info.channels),
            "subtype": str(info.subtype), "format": str(info.format)}


def _readiness(path: str, expected_frames, expected_rate) -> tuple[dict, str | None]:
    """(info, problem): problem is None once the file reads back as Live described it."""
    try:
        info = audio_info(path)
    except Exception as error:
        return {}, f"not readable yet ({error})"
    if info is None:
        return {}, None
    if expected_frames is not None and info["frames"] != int(expected_frames):
        return info, f"{info['frames']} frames, Live reports {int(expected_frames)}"
    if expected_rate is not None and abs(info["sample_rate"] - float(expected_rate)) > 0.5:
        return info, f"{info['sample_rate']} Hz, Live reports {float(expected_rate):g} Hz"
    return info, None


def wait_until_ready(path: str, expected_frames=None, expected_rate=None, *, timeout_s: float | None = None,
                     poll_s: float | None = None, clock: Callable[[], float] = time.monotonic,
                     sleep: Callable[[float], None] = time.sleep) -> dict:
    """Wait until Live has closed the recording.

    Ready means: the size is unchanged across two reads ``poll_s`` apart and
    the file reads back with Live's frame count and sample rate. A file whose
    size settled and reads fine but whose frame count never matches is
    accepted at the deadline with ``frame_count_mismatch``; anything else
    raises ``file_not_finalized``.
    """
    timeout_s = READY_TIMEOUT_S if timeout_s is None else timeout_s
    poll_s = READY_POLL_S if poll_s is None else poll_s
    deadline = clock() + timeout_s
    last_size = None
    settled = None
    problem = "not found"
    while True:
        try:
            size = os.path.getsize(path)
        except OSError:
            size, problem = None, "not found"
        if size is not None:
            if size == last_size and size > 0:
                info, problem = _readiness(path, expected_frames, expected_rate)
                if problem is None:
                    return dict(info, size=size, frame_count_mismatch=None)
                if info:
                    settled = dict(info, size=size, frame_count_mismatch=problem)
            else:
                problem = "size still changing" if last_size is not None else "first read"
                settled = None
        last_size = size
        if clock() >= deadline:
            if settled is not None:
                return settled
            raise CaptureError("file_not_finalized", f"Live has not finished writing {path} after {timeout_s:g} s "
                               f"({problem}). The recording stays there; call get_capture_status again later.",
                               {"original_path": path})
        sleep(poll_s)


def _slug(text: str | None, limit: int = 40) -> str:
    text = re.sub(r"\s+", "-", (text or "").strip())
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._-")
    return text[:limit] or "set"


def _beat(value) -> str:
    return ("%.3f" % float(value)).rstrip("0").rstrip(".")


def capture_stem(status: dict, now: datetime.datetime | None = None) -> str:
    """``<YYYYMMDD-HHMMSS>_<set>_b<start>-<end>``; an unsaved set is called "unsaved"."""
    now = now or datetime.datetime.now()
    live_set = status.get("set") or {}
    path = live_set.get("file_path")
    name = Path(path).stem if path else (live_set.get("name") or "unsaved")
    return f"{now:%Y%m%d-%H%M%S}_{_slug(name)}_b{_beat(status['start_beat'])}-{_beat(status['end_beat'])}"


def _open_source(path: str):
    return open(path, "rb")


def copy_capture(source: str, directory: Path, stem: str, *, retries: int = COPY_RETRIES,
                 retry_s: float = COPY_RETRY_S, sleep: Callable[[float], None] = time.sleep) -> Path:
    """Copy into ``directory`` under a name no file (WAV or .json) uses yet; never overwrites.

    The destination is created exclusively, so a concurrent writer cannot be
    clobbered either. Live may still hold the source open: PermissionError is
    retried ``retries`` times. A failed copy removes only the file it created.
    """
    directory.mkdir(parents=True, exist_ok=True)
    ext = (Path(source).suffix or ".wav").lower()
    for attempt in range(1, MAX_NAME_ATTEMPTS + 1):
        dest = directory / (f"{stem}{ext}" if attempt == 1 else f"{stem}_{attempt}{ext}")
        if dest.with_suffix(".json").exists():
            continue
        try:
            out = open(dest, "xb")
        except FileExistsError:
            continue
        break
    else:
        raise CaptureError("no_free_name", f"No free file name for {stem} in {directory}")
    try:
        with out:
            for retry in range(retries + 1):
                try:
                    with _open_source(source) as data:
                        shutil.copyfileobj(data, out, 1024 * 1024)
                    break
                except PermissionError:
                    if retry == retries:
                        raise
                    out.seek(0)
                    out.truncate()
                    sleep(retry_s)
        try:
            shutil.copystat(source, dest)
        except OSError:
            pass
    except BaseException as error:
        try:
            dest.unlink()
        except OSError:
            pass
        if isinstance(error, OSError):
            raise CaptureError("copy_failed", f"Could not copy {source}: {error}", {"original_path": source}) from error
        raise
    return dest


def _int_file_clips(path: Path, info: dict | None) -> bool:
    """True for an integer (PCM) file whose sample peak reaches -0.01 dBFS: overs were cut."""
    sf = _soundfile()
    if sf is None or not info or not str(info.get("subtype", "")).startswith("PCM"):
        return False
    try:
        import numpy as np
    except ImportError:  # pragma: no cover
        return False
    limit = 10 ** (CLIP_PEAK_DBFS / 20.0)
    for block in sf.blocks(os.fspath(path), blocksize=65536, dtype="float32", always_2d=True):
        if block.size and float(np.max(np.abs(block))) >= limit - 1e-6:
            return True
    return False


def _write_new_json(path: Path, payload: dict) -> None:
    with open(path, "x", encoding="utf-8") as out:
        json.dump(payload, out, ensure_ascii=False, indent=2, allow_nan=False)


def _append_manifest(directory: Path, row: dict) -> None:
    with open(directory / "manifest.jsonl", "a", encoding="utf-8") as out:
        out.write(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")


def finalize(status: dict, *, now: datetime.datetime | None = None, timeout_s: float | None = None,
             poll_s: float | None = None, clock: Callable[[], float] = time.monotonic,
             sleep: Callable[[float], None] = time.sleep) -> dict:
    """Wait for the WAV of a finished capture, copy it, write its .json and manifest line."""
    if status.get("state") != "done":
        raise CaptureError("not_done", f"Capture is {status.get('state')}, not done")
    file = status.get("file") or {}
    source = file.get("path")
    if not source:
        raise CaptureError("no_file", "Live reported no recorded file for this capture")
    if not os.path.isabs(source):
        raise CaptureError("no_file", f"Live reported a relative file path: {source}")
    ready = wait_until_ready(source, file.get("sample_length"), file.get("sample_rate"),
                             timeout_s=timeout_s, poll_s=poll_s, clock=clock, sleep=sleep)
    directory = captures_dir()
    dest = copy_capture(source, directory, capture_stem(status, now), sleep=sleep)
    copied = audio_info(dest)
    if dest.stat().st_size != ready["size"] or (copied and ready.get("frames") is not None and (
            copied["frames"] != ready["frames"] or copied["sample_rate"] != ready["sample_rate"])):
        dest.unlink()
        raise CaptureError("copy_mismatch", f"The copy of {source} does not match the original; nothing kept",
                           {"original_path": source})
    warnings = [dict(w) for w in status.get("warnings") or []]
    if ready.get("frame_count_mismatch"):
        warnings.append({"code": "frame_count_mismatch", "message": "The file does not match Live's clip length: "
                         + ready["frame_count_mismatch"]})
    if _int_file_clips(dest, copied):
        warnings.append({"code": "int_file_may_clip", "message": "The file is integer PCM and reaches 0 dBFS: Live "
                         "cut anything above it, so the true peak may be higher. Set Record Bit Depth to 32 (float) "
                         "to measure overs"})
    frames = (copied or {}).get("frames")
    rate = (copied or {}).get("sample_rate") or file.get("sample_rate")
    tempo = status.get("tempo")
    meta = {
        "job_id": status.get("job_id"), "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "wav_path": str(dest), "json_path": str(dest.with_suffix(".json")), "original_path": source,
        "sample_rate": rate, "channels": (copied or {}).get("channels"), "frames": frames,
        "subtype": (copied or {}).get("subtype"),
        "duration_s": round(frames / rate, 4) if frames is not None and rate else None,
        "start_beat": status.get("start_beat"), "end_beat": status.get("end_beat"),
        "tempo": tempo, "signature": status.get("signature"), "beat_offset_s": status.get("beat_offset_s"),
        "rec_start_song_time": status.get("rec_start_song_time"),
        "master": status.get("master"), "set": status.get("set"),
        "warnings": warnings, "notes": status.get("notes") or [],
        "partial": bool(status.get("partial")), "tainted": bool(status.get("tainted")),
        "restore": status.get("restore"), "undo_note": status.get("undo_note"),
    }
    try:
        _write_new_json(dest.with_suffix(".json"), meta)
    except FileExistsError:  # appeared after the name was picked: keep the WAV, report without a .json
        meta["json_path"] = None
    try:
        _append_manifest(directory, {k: meta[k] for k in ("job_id", "created_at", "wav_path", "original_path",
                                                          "start_beat", "end_beat", "tempo", "duration_s")})
    except OSError:
        pass
    return meta


def analysis_limit_problem(meta: dict) -> str | None:
    """Why ears cannot analyse this capture, or None (mirrors ears.audio's bounds)."""
    from .ears import audio as ears_audio

    frames, rate, channels = meta.get("frames"), meta.get("sample_rate"), meta.get("channels")
    if not frames or not rate or not channels:
        return None
    if frames * channels > ears_audio.MAX_SAMPLES or frames > ears_audio.MAX_SECONDS * rate:
        longest = min(ears_audio.MAX_SAMPLES / channels, ears_audio.MAX_SECONDS * rate) / rate
        return (f"The capture lasts {frames / rate:.1f} s at {rate:g} Hz with {channels} channel(s); the analysis "
                f"reads at most {longest:.1f} s of that. Capture a shorter range.")
    try:
        if os.path.getsize(meta["wav_path"]) > ears_audio.MAX_FILE_BYTES:
            return "The capture is larger than the 128 MiB the analysis reads. Capture a shorter range."
    except OSError:
        pass
    return None


def write_job_file(job_id: str, payload: dict) -> Path | None:
    """Keep the job's parameters and restore plan on disk (diagnosis after a crash)."""
    if not isinstance(job_id, str) or not _JOB_ID.match(job_id):
        return None
    directory = captures_dir() / "jobs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{job_id}.json"
    temporary = path.with_suffix(".tmp")
    with open(temporary, "w", encoding="utf-8") as out:
        json.dump(payload, out, ensure_ascii=False, indent=2, default=str)
    os.replace(temporary, path)
    return path


def finite(value, label: str, low: float | None = None, high: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    if (low is not None and value < low) or (high is not None and value > high):
        raise ValueError(f"{label} must be within {low:g}..{high:g}")
    return float(value)
