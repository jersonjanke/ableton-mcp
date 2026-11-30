"""Server side of the resample capture: finalize/copy (capture.py) and the MCP tools (tools_capture.py).

Every WAV is synthesised here. Live is a scripted fake connection; nothing
touches Ableton, the network or the real %LOCALAPPDATA%.
"""
import asyncio
import datetime
import io
import json
import os

import pytest

np = pytest.importorskip("numpy")
sf = pytest.importorskip("soundfile")

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from MCP_Server import capture, tools_capture

SR = 48000
NOW = datetime.datetime(2026, 11, 30, 21, 5, 9)
JOB = "3d2eb6" + "0" * 26


@pytest.fixture(autouse=True)
def appdata(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(tools_capture, "POLL_S", 0)
    tools_capture._finalized.clear()
    return tmp_path / "appdata" / "ableton-mcp-jj" / "capturas"


def sine(seconds, amp=0.2, freq=997.0, channels=2):
    t = np.arange(int(round(seconds * SR))) / SR
    mono = amp * np.sin(2 * np.pi * freq * t)
    return np.repeat(mono[:, None], channels, axis=1)


def write_wav(path, data, subtype="PCM_24"):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), data, SR, subtype=subtype)
    return path


def done_status(path, frames, **extra):
    status = {
        "job_id": JOB, "state": "done", "start_beat": 16.0, "end_beat": 32.0, "tempo": 120.0,
        "signature": [4, 4], "beat_offset_s": 0.0, "rec_start_song_time": 16.2,
        "set": {"file_path": "C:/Sets/Numb Project/Numb.als", "name": None, "saved": True},
        "master": {"volume_db": 0.0, "devices": [{"name": "Limiter", "class_name": "Limiter", "active": True}]},
        "warnings": [{"code": "master_chain", "message": "Limiter"}], "notes": ["post fader"],
        "partial": False, "tainted": False, "progress": 1.0,
        "restore": {"restored": ["loop"], "skipped": [], "failures": [], "rollback_complete": True},
        "undo_note": "do not undo",
        "file": {"path": str(path), "sample_rate": float(SR), "sample_length": frames, "length_beats": 16.0},
    }
    status.update(extra)
    return status


# ---------------------------------------------------------------- finalize

def test_finalize_copies_with_metadata_and_manifest(tmp_path, appdata):
    original = write_wav(tmp_path / "Set" / "Samples" / "Recorded" / "MCP Resample 3d2eb6 0001.wav", sine(2.0))
    before = original.read_bytes()
    meta = capture.finalize(done_status(original, 2 * SR), now=NOW, sleep=lambda s: None)
    wav = appdata / "20261130-210509_Numb_b16-32.wav"
    assert meta["wav_path"] == str(wav) and wav.read_bytes() == before
    assert original.read_bytes() == before  # the original stays where Live wrote it
    assert meta["original_path"] == str(original)
    assert (meta["sample_rate"], meta["channels"], meta["frames"], meta["subtype"]) == (SR, 2, 2 * SR, "PCM_24")
    assert meta["duration_s"] == 2.0 and meta["beat_offset_s"] == 0.0 and meta["tempo"] == 120.0
    saved = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))
    assert saved == meta and saved["restore"]["rollback_complete"] is True
    assert [w["code"] for w in saved["warnings"]] == ["master_chain"]
    rows = [json.loads(line) for line in (appdata / "manifest.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows == [{k: meta[k] for k in ("job_id", "created_at", "wav_path", "original_path", "start_beat",
                                           "end_beat", "tempo", "duration_s")}]


def test_existing_names_are_never_overwritten(tmp_path, appdata):
    original = write_wav(tmp_path / "rec.wav", sine(1.0))
    appdata.mkdir(parents=True)
    taken = appdata / "20261130-210509_Numb_b16-32.wav"
    taken.write_bytes(b"someone else's file")
    (appdata / "20261130-210509_Numb_b16-32_2.json").write_text("{}")  # a lone .json also blocks its name
    meta = capture.finalize(done_status(original, SR), now=NOW, sleep=lambda s: None)
    assert meta["wav_path"] == str(appdata / "20261130-210509_Numb_b16-32_3.wav")
    assert taken.read_bytes() == b"someone else's file"
    assert (appdata / "20261130-210509_Numb_b16-32_2.json").read_text() == "{}"
    assert not (appdata / "20261130-210509_Numb_b16-32_2.wav").exists()


def test_unsaved_set_and_fractional_beats_name_the_copy(tmp_path):
    status = done_status(tmp_path / "x.wav", SR, start_beat=0.5, end_beat=16.25,
                         set={"file_path": None, "name": None, "saved": False})
    assert capture.capture_stem(status, NOW) == "20261130-210509_unsaved_b0.5-16.25"


def test_waits_while_live_is_still_writing(tmp_path, appdata):
    buffer = io.BytesIO()
    sf.write(buffer, sine(1.0), SR, format="WAV", subtype="PCM_24")
    data = buffer.getvalue()
    path = tmp_path / "growing.wav"
    path.write_bytes(data[:1000])
    chunks = [data[i:i + 50000] for i in range(1000, len(data), 50000)]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if chunks:
            with open(path, "ab") as out:
                out.write(chunks.pop(0))

    meta = capture.finalize(done_status(path, SR), now=NOW, sleep=sleep, clock=lambda: 0.0)
    assert not chunks and len(sleeps) >= 6
    assert meta["frames"] == SR and sf.info(meta["wav_path"]).frames == SR
    assert "frame_count_mismatch" not in {w["code"] for w in meta["warnings"]}


def test_a_file_that_never_settles_is_not_copied(tmp_path, appdata):
    path = write_wav(tmp_path / "busy.wav", sine(0.5))
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds
        with open(path, "ab") as out:
            out.write(b"\0" * 4)

    with pytest.raises(capture.CaptureError) as raised:
        capture.finalize(done_status(path, SR // 2), now=NOW, sleep=sleep, clock=lambda: now[0])
    assert raised.value.code == "file_not_finalized" and str(path) in str(raised.value)
    assert not appdata.exists() or not list(appdata.glob("*.wav"))


def test_a_frame_count_that_never_matches_is_accepted_with_a_warning(tmp_path, appdata):
    path = write_wav(tmp_path / "rec.wav", sine(1.0))
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    meta = capture.finalize(done_status(path, SR + 10), now=NOW, sleep=sleep, clock=lambda: now[0])
    assert now[0] >= capture.READY_TIMEOUT_S
    warning = next(w for w in meta["warnings"] if w["code"] == "frame_count_mismatch")
    assert "48000 frames, Live reports 48010" in warning["message"]


def test_a_missing_file_is_reported(tmp_path):
    now = [0.0]
    with pytest.raises(capture.CaptureError) as raised:
        capture.finalize(done_status(tmp_path / "gone.wav", SR), sleep=lambda s: now.__setitem__(0, now[0] + s),
                         clock=lambda: now[0])
    assert raised.value.code == "file_not_finalized"
    with pytest.raises(capture.CaptureError, match="no recorded file"):
        capture.finalize(dict(done_status(tmp_path / "x.wav", SR), file={}))
    with pytest.raises(capture.CaptureError, match="not done"):
        capture.finalize(dict(done_status(tmp_path / "x.wav", SR), state="aborted"))


def test_permission_errors_while_live_holds_the_file_are_retried(tmp_path, appdata, monkeypatch):
    original = write_wav(tmp_path / "rec.wav", sine(1.0))
    real, calls, sleeps = capture._open_source, [], []

    def flaky(path):
        calls.append(path)
        if len(calls) <= 2:
            raise PermissionError("in use by Live")
        return real(path)

    monkeypatch.setattr(capture, "_open_source", flaky)
    meta = capture.finalize(done_status(original, SR), now=NOW, sleep=sleeps.append)
    assert len(calls) == 3 and capture.COPY_RETRY_S in sleeps
    assert open(meta["wav_path"], "rb").read() == original.read_bytes()


def test_a_copy_that_keeps_failing_leaves_nothing_behind(tmp_path, appdata, monkeypatch):
    original = write_wav(tmp_path / "rec.wav", sine(1.0))

    def locked(path):
        raise PermissionError("in use by Live")

    monkeypatch.setattr(capture, "_open_source", locked)
    with pytest.raises(capture.CaptureError) as raised:
        capture.finalize(done_status(original, SR), now=NOW, sleep=lambda s: None)
    assert raised.value.code == "copy_failed"
    assert list(appdata.glob("*.wav")) == [] and list(appdata.glob("*.json")) == []


def test_integer_files_at_full_scale_warn_about_cut_overs(tmp_path, appdata):
    loud = sine(1.0, amp=1.0, freq=250.0)
    clipped = write_wav(tmp_path / "int.wav", np.clip(loud * 1.5, -1, 1), subtype="PCM_24")
    meta = capture.finalize(done_status(clipped, SR), now=NOW, sleep=lambda s: None)
    assert "int_file_may_clip" in {w["code"] for w in meta["warnings"]}
    floating = write_wav(tmp_path / "float.wav", loud * 1.5, subtype="FLOAT")
    meta = capture.finalize(done_status(floating, SR, job_id="f" * 32), sleep=lambda s: None)
    assert "int_file_may_clip" not in {w["code"] for w in meta["warnings"]}


def test_analysis_refuses_more_than_the_ears_limit():
    fits = {"frames": 2_999_999, "sample_rate": SR, "channels": 2, "wav_path": "x"}
    assert capture.analysis_limit_problem(fits) is None
    message = capture.analysis_limit_problem(dict(fits, frames=3_100_000))
    assert "64.6 s" in message and "at most 62.5 s" in message
    assert "31.2 s" in capture.analysis_limit_problem(dict(fits, sample_rate=96000, frames=3_100_000))


def test_job_files_keep_the_restore_plan(appdata):
    path = capture.write_job_file(JOB, {"start": {"restore_plan": {"loop": True}}})
    assert json.loads(path.read_text(encoding="utf-8"))["start"]["restore_plan"] == {"loop": True}
    assert capture.write_job_file("../../evil", {}) is None


# ---------------------------------------------------------------- MCP tools

class ScriptedLive:
    """Answers start_capture / get_capture_status / cancel_capture like the Remote Script."""

    def __init__(self, statuses, start=None, error=None):
        self.sent = []
        self.statuses = list(statuses)
        self.start = start or {"job_id": JOB, "state": "recording", "estimated_seconds": 0.2, "progress": 0.0,
                               "count_in_bars": 0, "track_name": "MCP Resample 3d2eb6", "start_beat": 16.0,
                               "end_beat": 32.0, "warnings": [], "notes": [], "restore_plan": {"loop": True},
                               "undo_note": "x"}
        self.error = error

    def send_command(self, command, params=None):
        self.sent.append((command, params))
        if self.error and command == "start_capture":
            raise self.error
        if command == "start_capture":
            return dict(self.start)
        if command == "cancel_capture":
            return {"job_id": JOB, "state": "cancelled", "cancelled": True}
        if len(self.statuses) > 1:
            return self.statuses.pop(0)
        return self.statuses[0]


def tool_server(monkeypatch, live):
    import MCP_Server.script_handshake as handshake
    monkeypatch.setattr(handshake, "require_capability", lambda name: None)
    mcp = FastMCP("capture-test")
    tools_capture.register(mcp, lambda: live)
    return mcp


def call(mcp, name, **arguments):
    result = asyncio.run(mcp.call_tool(name, arguments))
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


def recording(progress):
    return {"job_id": JOB, "state": "recording", "progress": progress, "current_beat": 16 + 16 * progress, "end_beat": 32.0}


def test_capture_audio_waits_and_returns_the_copy(tmp_path, monkeypatch, appdata):
    original = write_wav(tmp_path / "rec.wav", sine(1.0))
    live = ScriptedLive([recording(0.5), done_status(original, SR)])
    mcp = tool_server(monkeypatch, live)
    meta = call(mcp, "capture_audio", start_beat=16.0, end_beat=32.0)
    assert os.path.isfile(meta["wav_path"]) and meta["original_path"] == str(original)
    assert [c for c, _ in live.sent] == ["start_capture", "get_capture_status", "get_capture_status"]
    assert live.sent[0][1] == {"start_beat": 16.0, "end_beat": 32.0, "tail_beats": 0.0,
                               "return_to_arrangement": False, "method": "slot"}
    assert live.sent[1][1] == {"job_id": JOB}
    job_file = json.loads((appdata / "jobs" / (JOB + ".json")).read_text(encoding="utf-8"))
    assert job_file["capture"]["wav_path"] == meta["wav_path"]


def test_capture_audio_without_waiting_returns_the_job(monkeypatch, appdata):
    live = ScriptedLive([recording(0.1)])
    result = call(tool_server(monkeypatch, live), "capture_audio", start_beat=0.0, wait=False)
    assert result["job_id"] == JOB and "get_capture_status" in result["next"]
    assert [c for c, _ in live.sent] == ["start_capture"] and "end_beat" not in live.sent[0][1]
    assert json.loads((appdata / "jobs" / (JOB + ".json")).read_text())["start"]["restore_plan"] == {"loop": True}


def test_a_refused_capture_is_a_tool_error(monkeypatch):
    from MCP_Server.server import AbletonCommandError
    error = AbletonCommandError("Stop playback first", {"code": "transport_running", "details": {}})
    with pytest.raises(ToolError, match="Stop playback first"):
        call(tool_server(monkeypatch, ScriptedLive([], error=error)), "capture_audio", start_beat=0.0)


def test_an_aborted_capture_reports_the_restore(monkeypatch):
    aborted = {"job_id": JOB, "state": "aborted", "partial": True,
               "error": {"code": "stopped_early", "message": "Playback stopped at beat 20"},
               "restore": {"restored": ["loop"], "skipped": [], "failures": [], "rollback_complete": True},
               "file": {"path": "C:/x/rec.wav"}}
    with pytest.raises(ToolError) as raised:
        call(tool_server(monkeypatch, ScriptedLive([aborted])), "capture_audio", start_beat=0.0)
    text = str(raised.value)
    assert "stopped_early" in text and "Set restored: yes" in text and "partial recording at C:/x/rec.wav" in text


def test_cancelling_the_tool_call_cancels_the_capture(monkeypatch):
    live = ScriptedLive([recording(0.3)])
    mcp = tool_server(monkeypatch, live)

    async def scenario():
        task = asyncio.ensure_future(mcp.call_tool("capture_audio", {"start_beat": 0.0}))
        while sum(1 for c, _ in live.sent if c == "get_capture_status") < 3:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert live.sent[-1] == ("cancel_capture", {"job_id": JOB})


def test_live_going_silent_is_reported_without_cancelling(monkeypatch):
    class Silent(ScriptedLive):
        def send_command(self, command, params=None):
            if command == "get_capture_status":
                self.sent.append((command, params))
                raise TimeoutError("Timeout waiting for Ableton response")
            return super().send_command(command, params)

    live = Silent([])
    with pytest.raises(ToolError, match="modal dialog"):
        call(tool_server(monkeypatch, live), "capture_audio", start_beat=0.0)
    assert [c for c, _ in live.sent].count("get_capture_status") == tools_capture.STATUS_MISSES


def test_status_finalizes_a_finished_capture_once(tmp_path, monkeypatch, appdata):
    original = write_wav(tmp_path / "rec.wav", sine(1.0))
    mcp = tool_server(monkeypatch, ScriptedLive([done_status(original, SR)]))
    first = call(mcp, "get_capture_status", job_id=JOB)
    second = call(mcp, "get_capture_status")
    assert first["capture"]["wav_path"] == second["capture"]["wav_path"]
    assert len(list(appdata.glob("*.wav"))) == 1


def test_status_reports_a_file_that_is_not_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "READY_TIMEOUT_S", 0.0)
    mcp = tool_server(monkeypatch, ScriptedLive([done_status(tmp_path / "nowhere.wav", SR)]))
    status = call(mcp, "get_capture_status")
    assert status["capture_error"]["code"] == "file_not_finalized" and "capture" not in status


def test_cancel_tool_passes_the_job(monkeypatch):
    live = ScriptedLive([])
    assert call(tool_server(monkeypatch, live), "cancel_capture", job_id=JOB)["cancelled"] is True
    assert live.sent == [("cancel_capture", {"job_id": JOB})]


def test_analyze_mix_measures_against_the_targets(tmp_path, monkeypatch):
    original = write_wav(tmp_path / "rec.wav", sine(4.0, amp=0.2))  # about -14 LUFS, -14 dBTP
    mcp = tool_server(monkeypatch, ScriptedLive([done_status(original, 4 * SR)]))
    result = call(mcp, "analyze_mix", start_beat=16.0, end_beat=32.0)
    loudness = result["loudness"]
    assert loudness["integrated_lufs"] == pytest.approx(-14.0, abs=0.2)
    assert loudness["true_peak_dbtp"] == pytest.approx(-14.0, abs=0.2) and "plr_db" in loudness
    verdicts = {v["metric"]: v for v in result["targets"]}
    assert verdicts["lufs"]["status"] == "ok" and verdicts["true_peak"]["status"] == "ok"
    assert result["capture"]["wav_path"].endswith(".wav") and result["stereo"]["correlation"] == pytest.approx(1.0)
    assert [w["code"] for w in result["warnings"]] == ["master_chain"] and "report" not in result


def test_analyze_mix_flags_targets_it_misses(tmp_path, monkeypatch):
    original = write_wav(tmp_path / "rec.wav", sine(4.0, amp=0.2))
    mcp = tool_server(monkeypatch, ScriptedLive([done_status(original, 4 * SR)]))
    result = call(mcp, "analyze_mix", start_beat=16.0, targets={"lufs": -23, "true_peak": -20}, full_report=True)
    verdicts = {v["metric"]: v for v in result["targets"]}
    assert verdicts["lufs"]["status"] == "above" and "9.0 LU above" in verdicts["lufs"]["message"]
    assert verdicts["true_peak"]["status"] == "above" and "exceeds" in verdicts["true_peak"]["message"]
    assert "tonal" in result["report"]


@pytest.mark.parametrize("targets", [{"lufs": "loud"}, {"peak": -1}, {"true_peak": 99}])
def test_targets_are_checked_before_capturing(monkeypatch, targets):
    live = ScriptedLive([])
    with pytest.raises(ToolError):
        call(tool_server(monkeypatch, live), "analyze_mix", start_beat=0.0, targets=targets)
    assert live.sent == []


def test_analyze_mix_refuses_a_capture_too_long_for_the_analysis(tmp_path, monkeypatch):
    original = write_wav(tmp_path / "rec.wav", sine(1.0))
    status = done_status(original, SR)
    monkeypatch.setattr(capture, "analysis_limit_problem", lambda meta: "The capture lasts 70.0 s.")
    with pytest.raises(ToolError, match="70.0 s.*kept at"):
        call(tool_server(monkeypatch, ScriptedLive([status])), "analyze_mix", start_beat=0.0)


def test_compare_to_reference_uses_an_existing_capture(tmp_path, monkeypatch):
    mix = write_wav(tmp_path / "mix.wav", sine(4.0, amp=0.1))
    reference = write_wav(tmp_path / "ref.wav", sine(4.0, amp=0.4))
    live = ScriptedLive([])
    result = call(tool_server(monkeypatch, live), "compare_to_reference", ref_wav=str(reference), capture_wav=str(mix))
    assert live.sent == []
    assert result["comparison"]["loudness_offset_db"] == pytest.approx(12.0, abs=0.2)
    assert any("quieter" in line for line in result["comparison"]["summary"])
    with pytest.raises(ToolError, match="start_beat"):
        call(tool_server(monkeypatch, live), "compare_to_reference", ref_wav=str(reference))


def test_compare_to_reference_can_capture_first(tmp_path, monkeypatch):
    mix = write_wav(tmp_path / "rec.wav", sine(4.0, amp=0.2))
    reference = write_wav(tmp_path / "ref.wav", sine(4.0, amp=0.2))
    live = ScriptedLive([done_status(mix, 4 * SR)])
    result = call(tool_server(monkeypatch, live), "compare_to_reference", ref_wav=str(reference), start_beat=16.0)
    assert live.sent[0][0] == "start_capture" and result["capture"]["original_path"] == str(mix)
    assert result["comparison"]["summary"] == []


def test_the_server_registers_the_capture_tools():
    from MCP_Server import server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"capture_audio", "get_capture_status", "cancel_capture", "analyze_mix", "compare_to_reference"} <= names
