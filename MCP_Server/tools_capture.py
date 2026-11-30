"""MCP tools for hearing the mix on Windows: resample capture (1.1), mix analysis (1.2), reference (1.3).

Live's API cannot render audio. ``capture_audio`` asks the Remote Script to
record Live's Main output inside Live (a temporary "MCP Resample" track with
input Resampling records one Session slot while the Arrangement plays), then
copies the WAV into ``%LOCALAPPDATA%\\ableton-mcp-jj\\capturas\\`` (see
``capture.py``). ``analyze_mix`` and ``compare_to_reference`` run the ``ears``
analysis on that copy.

Tool shape (start/status/cancel) inspired by PR ahujasid/ableton-mcp#143
(Erik Jacobs, MIT); the flow follows docs/design-captura.md.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Callable

from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError

from . import capture
from .integration_tools import _error_text

POLL_S = 0.5
STATUS_MISSES = 3
WAIT_MARGIN_S = 30.0
DEFAULT_TARGETS = {"lufs": -14.0, "true_peak": -1.0, "lufs_tolerance": 1.0}
_finalized: dict[str, dict] = {}
_finalize_lock = threading.Lock()


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False, default=str)


def _default_connection():
    from .server import get_ableton_connection
    return get_ableton_connection()


def _finalize_once(status: dict) -> dict:
    """Copy a finished capture once per job, whoever asks first (wait loop or status call)."""
    job_id = status.get("job_id")
    with _finalize_lock:
        if job_id in _finalized:
            return _finalized[job_id]
        result = capture.finalize(status)
        _finalized[job_id] = result
        while len(_finalized) > 32:
            _finalized.pop(next(iter(_finalized)))
        try:
            capture.write_job_file(job_id, {"status": status, "capture": result})
        except OSError:
            pass
        return result


def _capture_error(error: capture.CaptureError) -> ToolError:
    text = str(error)
    if error.details:
        text += "\nDetails: " + _dumps(error.details)
    return ToolError(text)


def _failure_text(status: dict) -> str:
    error = status.get("error") or {}
    restore = status.get("restore") or {}
    complete = restore.get("rollback_complete")
    text = "Capture %s (%s): %s. Set restored: %s." % (
        status.get("state"), error.get("code", "?"), error.get("message", "no details"),
        "yes" if complete else "NOT VERIFIED, check the set" if complete is None else "INCOMPLETE, check the set")
    file = status.get("file") or {}
    if file.get("path"):
        text += " Live kept the%s recording at %s." % (" partial" if status.get("partial") else "", file["path"])
    details = {k: status.get(k) for k in ("job_id", "restore", "warnings", "partial", "tainted") if status.get(k) is not None}
    return text + "\nDetails: " + _dumps(details)


def _targets(raw: dict | None) -> dict:
    targets = dict(DEFAULT_TARGETS)
    if raw is None:
        return targets
    if not isinstance(raw, dict) or set(raw) - set(DEFAULT_TARGETS):
        raise ToolError("targets accepts only lufs, true_peak and lufs_tolerance")
    try:
        if "lufs" in raw:
            targets["lufs"] = capture.finite(raw["lufs"], "targets.lufs", -70, 0)
        if "true_peak" in raw:
            targets["true_peak"] = capture.finite(raw["true_peak"], "targets.true_peak", -30, 3)
        if "lufs_tolerance" in raw:
            targets["lufs_tolerance"] = capture.finite(raw["lufs_tolerance"], "targets.lufs_tolerance", 0, 10)
    except ValueError as error:
        raise ToolError(str(error)) from error
    return targets


def evaluate_targets(loudness: dict, targets: dict) -> list[dict]:
    """Integrated loudness and true peak against the targets, one verdict each."""
    out = []
    lufs, peak = loudness.get("integrated_lufs"), loudness.get("true_peak_dbtp")
    if lufs is None:
        out.append({"metric": "lufs", "target": targets["lufs"], "value": None, "status": "silent",
                    "message": "The capture is silent (below the -70 LUFS gate); nothing to compare."})
    else:
        delta = round(lufs - targets["lufs"], 2)
        ok = abs(delta) <= targets["lufs_tolerance"]
        out.append({"metric": "lufs", "target": targets["lufs"], "value": lufs, "delta": delta,
                    "status": "ok" if ok else "above" if delta > 0 else "below",
                    "message": "Integrated loudness %.1f LUFS is %s the %g LUFS target%s." % (
                        lufs, "within %g LU of" % targets["lufs_tolerance"] if ok else
                        "%.1f LU %s" % (abs(delta), "above" if delta > 0 else "below"), targets["lufs"],
                        "" if ok else " (tolerance %g LU)" % targets["lufs_tolerance"])})
    if peak is not None:
        over = round(peak - targets["true_peak"], 2)
        out.append({"metric": "true_peak", "target": targets["true_peak"], "value": peak, "delta": over,
                    "status": "ok" if over <= 0 else "above",
                    "message": "True peak %+.1f dBTP %s the %g dBTP ceiling%s." % (
                        peak, "is under" if over <= 0 else "exceeds", targets["true_peak"],
                        "" if over <= 0 else " by %.1f dB" % over)})
    return out


def _ears():
    try:
        from . import ears
    except ImportError as error:
        raise ToolError("Install ableton-mcp-jj[analysis] (numpy, scipy, soundfile) to analyse captures") from error
    return ears


def _capture_summary(meta: dict) -> dict:
    keys = ("job_id", "wav_path", "json_path", "original_path", "sample_rate", "channels", "frames", "duration_s",
            "start_beat", "end_beat", "tempo", "signature", "beat_offset_s", "master", "partial", "tainted")
    return {k: meta.get(k) for k in keys}


def register(mcp, get_connection: Callable[[], Any] | None = None) -> None:
    connection_for = get_connection or _default_connection

    async def send(command: str, params: dict) -> dict:
        from .script_handshake import require_capability
        connection = await asyncio.to_thread(connection_for)
        missing = require_capability(command)
        if missing:
            raise ToolError(missing)
        try:
            return await asyncio.to_thread(connection.send_command, command, params)
        except Exception as error:
            raise ToolError(_error_text(error, detailed=True)) from error

    async def cancel_quietly(job_id: str) -> None:
        """Ask Live to stop and restore, even while this tool call is being cancelled."""
        async def request():
            connection = await asyncio.to_thread(connection_for)
            await asyncio.to_thread(connection.send_command, "cancel_capture", {"job_id": job_id})
        task = asyncio.ensure_future(request())
        try:
            await asyncio.shield(task)
        except BaseException:
            pass

    async def report(ctx: Context, status: dict) -> None:
        try:
            await ctx.report_progress(float(status.get("progress") or 0.0), 1.0,
                                      "%s, beat %s of %s" % (status.get("state"), status.get("current_beat"),
                                                             status.get("end_beat")))
        except Exception:
            pass

    async def wait_for(ctx: Context, started: dict) -> dict:
        job_id = started["job_id"]
        budget = (float(started.get("estimated_seconds") or 0.0) * 1.5
                  + float(started.get("count_in_bars") or 0) * 8.0 + WAIT_MARGIN_S)
        give_up = time.monotonic() + budget
        status, misses = started, 0
        try:
            await report(ctx, status)
            while status.get("state") not in capture.TERMINAL_STATES:
                await asyncio.sleep(POLL_S)
                try:
                    connection = await asyncio.to_thread(connection_for)
                    status = await asyncio.to_thread(connection.send_command, "get_capture_status", {"job_id": job_id})
                    misses = 0
                except Exception as error:
                    misses += 1
                    if misses >= STATUS_MISSES:
                        raise ToolError("Live stopped answering during capture %s (%s). A modal dialog in Live "
                                        "freezes the Remote Script: ask the user to dismiss it. The capture keeps "
                                        "running inside Live and restores the set itself; call get_capture_status "
                                        "later." % (job_id, error)) from error
                    continue
                await report(ctx, status)
                if time.monotonic() > give_up and status.get("state") not in capture.TERMINAL_STATES:
                    raise ToolError("Capture %s is taking far longer than its %.1f s estimate (state %s). Call "
                                    "get_capture_status, or cancel_capture to stop it." % (
                                        job_id, float(started.get("estimated_seconds") or 0), status.get("state")))
        except asyncio.CancelledError:
            await cancel_quietly(job_id)
            raise
        return status

    async def start(start_beat, end_beat, tail_beats, return_to_arrangement, method) -> dict:
        params: dict[str, Any] = {"start_beat": start_beat, "tail_beats": tail_beats,
                                  "return_to_arrangement": return_to_arrangement, "method": method}
        if end_beat is not None:
            params["end_beat"] = end_beat
        started = await send("start_capture", params)
        try:
            await asyncio.to_thread(capture.write_job_file, started.get("job_id"), {"params": params, "start": started})
        except OSError:
            pass
        return started

    async def capture_finished(ctx: Context, start_beat, end_beat, tail_beats, return_to_arrangement, method) -> dict:
        started = await start(start_beat, end_beat, tail_beats, return_to_arrangement, method)
        status = await wait_for(ctx, started)
        if status.get("state") != "done":
            raise ToolError(_failure_text(status))
        try:
            return await asyncio.to_thread(_finalize_once, status)
        except capture.CaptureError as error:
            raise _capture_error(error) from error

    @mcp.tool(name="capture_audio")
    async def capture_audio(ctx: Context, start_beat: float, end_beat: float | None = None, tail_beats: float = 0.0,
                            return_to_arrangement: bool = False, wait: bool = True, method: str = "slot") -> str:
        """Record what the Arrangement plays (Live's Main output) between two beats into a WAV, in real time.

        Live has no offline render, so this records inside Live: a temporary audio track
        "MCP Resample <id>" with input Resampling (monitoring Off, fader at -inf) records
        one Session slot for exactly end_beat - start_beat beats while the transport plays
        the Arrangement from start_beat. Arrangement Record is never switched on, so no
        other track (armed or auto-armed) records. For the duration: other tracks are
        disarmed, loop and metronome are off, and every other write command is refused.
        Afterwards the track is deleted and every changed setting is restored if it still
        has the value the capture wrote (changes made in Live meanwhile win; see restore).

        Refused unless the transport is stopped, nothing is recording or counting in,
        Back to Arrangement is off (or return_to_arrangement=true presses it; that press
        cannot be undone) and no "MCP Resample" track is left in the set. At most 60 s
        per capture (the analysis reads about 62 s of 48 kHz stereo).

        The WAV Live wrote stays in the set's Samples/Recorded folder (or Live's
        temporary folder for an unsaved set); a copy plus a .json of metadata goes to
        %LOCALAPPDATA%/ableton-mcp-jj/capturas/. Do not use the stock AbletonMCP
        (port 9877) at the same time. Never press Undo afterwards: it brings the
        temporary track back.

        Parameters:
        - start_beat: first beat (Arrangement position, quarter notes)
        - end_beat: last beat; default = end of the last Arrangement clip
        - tail_beats: extra beats after end_beat for reverb/delay tails (default 0)
        - return_to_arrangement: press Back to Arrangement first if it is lit
        - wait: true (default) waits, reporting progress, and returns the copied file;
          false returns the job_id at once (poll get_capture_status)
        - method: "slot" (default) or "session_record" (fallback through
          Song.trigger_session_record; refused while any other track is armed or auto-armed)
        """
        if not wait:
            started = await start(start_beat, end_beat, tail_beats, return_to_arrangement, method)
            keys = ("job_id", "state", "track_name", "start_beat", "end_beat", "estimated_seconds", "count_in_bars",
                    "warnings", "notes", "restore_plan", "undo_note")
            result = {k: started.get(k) for k in keys}
            result["next"] = "Poll get_capture_status(job_id) until state is done; it then copies the WAV."
            return _dumps(result)
        meta = await capture_finished(ctx, start_beat, end_beat, tail_beats, return_to_arrangement, method)
        return _dumps(dict(meta))

    @mcp.tool(name="get_capture_status")
    async def get_capture_status(ctx: Context, job_id: str | None = None) -> str:
        """State of the latest resample capture: preparing, armed, counting_in, recording,
        finishing, restoring, then done, failed, cancelled or aborted. Reports progress,
        warnings, the restore result and, once done, copies the WAV (first call only) and
        returns its path under "capture". Without job_id, reports the latest capture.
        """
        status = await send("get_capture_status", {"job_id": job_id} if job_id else {})
        if status.get("state") == "done":
            try:
                status["capture"] = _capture_summary(await asyncio.to_thread(_finalize_once, status))
            except capture.CaptureError as error:
                status["capture_error"] = {"code": error.code, "message": str(error), "details": error.details}
        return _dumps(status)

    @mcp.tool(name="cancel_capture")
    async def cancel_capture(ctx: Context, job_id: str | None = None) -> str:
        """Stop a running resample capture: Live stops the transport, deletes the temporary
        track and restores the setup. Answers after the teardown. Safe to repeat; on a
        finished capture it only reports. Without job_id, acts on the latest capture.
        """
        return _dumps(await send("cancel_capture", {"job_id": job_id} if job_id else {}))

    @mcp.tool(name="analyze_mix")
    async def analyze_mix(ctx: Context, start_beat: float, end_beat: float | None = None, tail_beats: float = 0.0,
                          targets: dict[str, float] | None = None, return_to_arrangement: bool = False,
                          full_report: bool = False) -> str:
        """Capture a range of the Arrangement (as capture_audio) and measure it: integrated and
        short-term max LUFS (BS.1770-4), loudness range, true peak (dBTP), PLR, crest,
        spectrum bands, stereo correlation and width, checked against targets.

        targets: {"lufs": -14, "true_peak": -1, "lufs_tolerance": 1} by default (streaming).
        The capture is taken after the Main fader and the Main devices, so a Limiter there
        is part of the measurement (see warnings). Ranges up to 60 s. full_report adds the
        complete analysis (octave bands, rhythm, tonality).
        """
        wanted = _targets(targets)
        ears = _ears()
        meta = await capture_finished(ctx, start_beat, end_beat, tail_beats, return_to_arrangement, "slot")
        problem = capture.analysis_limit_problem(meta)
        if problem:
            raise ToolError(problem + " The capture was kept at " + str(meta["wav_path"]))
        tempo = meta.get("tempo")
        bpm = tempo if isinstance(tempo, (int, float)) and 20 <= tempo <= 400 else None
        try:
            report = await asyncio.to_thread(ears.analyze, meta["wav_path"], bpm=bpm,
                                             beat_offset_s=float(meta.get("beat_offset_s") or 0.0))
        except ValueError as error:
            raise ToolError(f"Analysis failed: {error}. The capture was kept at {meta['wav_path']}") from error
        loudness = dict(report["loudness"])
        if loudness.get("true_peak_dbtp") is not None and loudness.get("integrated_lufs") is not None:
            loudness["plr_db"] = round(loudness["true_peak_dbtp"] - loudness["integrated_lufs"], 2)
        spectrum = report.get("spectrum") or {}
        result = {
            "capture": _capture_summary(meta),
            "loudness": loudness,
            "targets": evaluate_targets(loudness, wanted),
            "spectrum": {"bands": [{"name": b["name"], "db": b["db"]} for b in spectrum.get("bands", [])],
                         "tilt_db_per_oct": spectrum.get("tilt_db_per_oct"), "centroid_hz": spectrum.get("centroid_hz")},
            "stereo": {k: v for k, v in (report.get("stereo") or {}).items()
                       if k in ("correlation", "low_correlation", "width_db", "low_width_db", "mono_compat_ok")},
            "warnings": meta.get("warnings", []),
            "analysis_warnings": report.get("warnings", []),
            "notes": meta.get("notes", []),
        }
        if full_report:
            result["report"] = report
        return _dumps(result)

    @mcp.tool(name="compare_to_reference")
    async def compare_to_reference(ctx: Context, ref_wav: str, start_beat: float | None = None,
                                   end_beat: float | None = None, tail_beats: float = 0.0,
                                   capture_wav: str | None = None, ref_start_s: float | None = None,
                                   ref_end_s: float | None = None, return_to_arrangement: bool = False) -> str:
        """Compare the mix with a reference track: loudness offset, spectral balance (band
        levels are relative to each file's own energy, so loudness-matched), crest, LRA,
        stereo width and swing, with one actionable sentence per notable difference.

        The mix is either captured now (start_beat/end_beat, as capture_audio) or an earlier
        capture (capture_wav). ref_wav: a WAV/AIFF/FLAC of the reference, optionally trimmed
        with ref_start_s/ref_end_s (at most ~62 s of 48 kHz stereo is analysed).
        """
        ears = _ears()
        if capture_wav is None and start_beat is None:
            raise ToolError("Give start_beat (to capture now) or capture_wav (an earlier capture)")
        try:
            reference = await asyncio.to_thread(ears.analyze, ref_wav, start_s=ref_start_s, end_s=ref_end_s)
        except ValueError as error:
            raise ToolError(f"Reference: {error}") from error
        meta, bpm, offset = None, None, 0.0
        if capture_wav is None:
            meta = await capture_finished(ctx, start_beat, end_beat, tail_beats, return_to_arrangement, "slot")
            problem = capture.analysis_limit_problem(meta)
            if problem:
                raise ToolError(problem + " The capture was kept at " + str(meta["wav_path"]))
            path, tempo = meta["wav_path"], meta.get("tempo")
            bpm = tempo if isinstance(tempo, (int, float)) and 20 <= tempo <= 400 else None
            offset = float(meta.get("beat_offset_s") or 0.0)
        else:
            path = capture_wav
        try:
            mix = await asyncio.to_thread(ears.analyze, path, bpm=bpm, beat_offset_s=offset)
        except ValueError as error:
            raise ToolError(f"Mix: {error}") from error
        result = {"mix": {"path": str(path), "loudness": mix["loudness"]},
                  "reference": {"path": ref_wav, "loudness": reference["loudness"]},
                  "comparison": ears.compare(mix, reference, labels=("mix", "reference"))}
        if meta is not None:
            result["capture"] = _capture_summary(meta)
            result["warnings"] = meta.get("warnings", [])
        return _dumps(result)
