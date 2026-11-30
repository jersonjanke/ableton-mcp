"""batch_commands, undo, redo and get_undo_state against a fake Live Object Model.

No Ableton and no network: the Remote Script class is instantiated without
__init__ (see test_remote_script_bridge) and driven through _execute_command or
the main-thread handoff (start_request + update_display).
"""
import asyncio
import json
import types

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from MCP_Server import integration_tools
from MCP_Server.server import AbletonCommandError
from tests.test_remote_script_bridge import (
    _load_script_module, make_instance, start_request, finish_request, FakeClient)


# ---------------------------------------------------------------- fake LOM

class Clip:
    is_midi_clip = True

    def __init__(self, log, length):
        self._log = log
        self._name = ""
        self.length = length
        self.notes = []

    @property
    def name(self):
        return self._name

    @name.setter
    def name(self, value):
        self._log.append(("name", value))
        self._name = value

    def set_notes(self, notes):
        self._log.append(("notes", len(notes)))
        self.notes.extend(notes)


class Slot:
    def __init__(self, log):
        self._log = log
        self.clip = None
        self.is_recording = False

    @property
    def has_clip(self):
        return self.clip is not None

    def create_clip(self, length):
        if self.clip is not None:
            raise RuntimeError("slot occupied")
        self._log.append(("create_clip", length))
        self.clip = Clip(self._log, length)

    def delete_clip(self):
        self._log.append(("delete_clip",))
        self.clip = None


class Track:
    def __init__(self, log, name):
        self._log = log
        self._name = name
        self.clip_slots = [Slot(log) for _ in range(8)]
        self.playing_slot_index = -1

    @property
    def name(self):
        return self._name

    @name.setter
    def name(self, value):
        self._log.append(("track_name", value))
        self._name = value


class Song:
    file_path = ""

    def __init__(self):
        self.log = []
        self.tracks = [Track(self.log, "Keys"), Track(self.log, "Bass")]
        self.scenes = [object()]
        self._tempo = 120.0
        self.metronome = False
        self.can_undo = True
        self.can_redo = False
        self.record_mode = False
        self.session_record = False

    @property
    def tempo(self):
        return self._tempo

    @tempo.setter
    def tempo(self, value):
        self.log.append(("tempo", value))
        self._tempo = value

    def begin_undo_step(self):
        self.log.append("begin")

    def end_undo_step(self):
        self.log.append("end")

    def create_midi_track(self, index):
        self.log.append(("create_midi_track", index))
        self.tracks.append(Track(self.log, "MIDI"))

    def undo(self):
        self.log.append("undo")
        self.can_redo = True

    def redo(self):
        self.log.append("redo")
        self.can_undo = True


@pytest.fixture
def rs(monkeypatch, tmp_path):
    policy = tmp_path / "safety.json"
    policy.write_text("{}")  # defaults: deletion off, everything else on
    monkeypatch.setenv("ABLETON_MCP_SAFETY_CONFIG", str(policy))
    return _load_script_module()


@pytest.fixture
def inst(rs):
    instance = make_instance(rs)
    instance._song = Song()
    return instance


def notes(count):
    return [{"pitch": 36 + i % 48, "start_time": i * 0.25, "duration": 0.25, "velocity": 100} for i in range(count)]


def batch(*commands, **params):
    params["commands"] = [{"type": t, "params": p} for t, p in commands]
    return {"type": "batch_commands", "params": params}


TICK_END = ("tick_end",)


def tick(inst):
    """One Live display tick: the callback, then the tick boundary."""
    inst.update_display()
    inst._song.log.append(TICK_END)


def undo_steps(log):
    """Undo steps as Live 12.2.2 was seen to form them.

    end_undo_step (back at depth 0) closes the open step, and so does the end
    of a display tick, even inside an unfinished begin/end pair.
    """
    steps, current, depth = [], [], 0
    for event in list(log) + [TICK_END]:
        if event == "begin":
            depth += 1
        elif event in ("end", TICK_END):
            depth = 0 if event == TICK_END else depth - 1
            if depth == 0 and current:
                steps.append(current)
                current = []
        else:
            current.append(event)
    return steps


def tick_of(log, marker):
    """Display tick (0-based) in which each marker ("begin"/"end") was logged."""
    ticks, number = [], 0
    for event in log:
        if event == TICK_END:
            number += 1
        elif event == marker:
            ticks.append(number)
    return ticks


def writes(song):
    return [event for event in song.log if event not in ("begin", "end", TICK_END)]


def details(response):
    return response["error"]["details"]


def test_fake_undo_model_splits_a_step_left_open_across_ticks():
    """The behaviour seen in Live: the old batch kept begin/end open over a tick and made two steps."""
    log = ["begin", ("create_midi_track", -1), TICK_END, ("notes", 500), ("name", "Riff"), "end"]
    assert undo_steps(log) == [[("create_midi_track", -1)], [("notes", 500), ("name", "Riff")]]
    assert undo_steps(["begin", "a", "b", "end", TICK_END]) == [["a", "b"]]


# ---------------------------------------------------------------- valid batches

def test_d7_batch_runs_in_one_undo_step_with_compact_results(inst):
    response = inst._execute_command(batch(
        ("create_clip", {"track_index": 0, "clip_index": 0, "length": 16.0}),
        ("add_notes_to_clip", {"track_index": 0, "clip_index": 0, "notes": notes(500)}),
        ("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "Riff"}),
    ))
    assert response["status"] == "success"
    report = response["result"]
    assert inst._song.log == ["begin", ("create_clip", 16.0), ("notes", 500), ("name", "Riff"), "end"]
    assert report["ok"] and report["applied"] == [0, 1, 2] and report["failed"] == [] == report["not_run"]
    assert report["single_tick"] is True and report["undo_grouped"] is True
    assert report["expected_undo_steps"] == 1 and "not verified" in report["undo"]
    assert "undo_reverts_batch" not in report
    assert [r["status"] for r in report["results"]] == ["ok"] * 3
    assert report["results"][1]["result"]["note_count"] == 500
    # The 500 notes are never echoed back.
    assert len(json.dumps(report)) < 2000
    assert inst._song.tracks[0].clip_slots[0].clip.name == "Riff"


def test_notes_are_validated_once_and_dropped_fields_still_reported(rs, inst, monkeypatch):
    calls = []
    real = rs.normalize_note_specs
    monkeypatch.setattr(rs, "normalize_note_specs", lambda n: calls.append(len(n)) or real(n))
    inst._song.tracks[0].clip_slots[0].create_clip(4.0)
    response = inst._execute_command(batch(
        ("add_notes_to_clip", {"track_index": 0, "clip_index": 0, "notes": [{"pitch": 60, "probability": 0.5}]}),
        ("add_notes_to_clip", {"track_index": 0, "clip_index": 0, "notes": notes(300)}),
    ))
    assert calls == [1, 300]
    first = response["result"]["results"][0]["result"]
    # The fake clip has only the legacy set_notes API, which cannot store probability.
    assert first["api_used"] == "set_notes" and first["ignored_fields_count"] == 1
    assert len(inst._song.tracks[0].clip_slots[0].clip.notes) == 301


def test_batch_runs_on_one_main_thread_tick_through_the_handoff(inst):
    worker, replies = start_request(inst, batch(
        ("create_midi_track", {}),
        ("set_track_name", {"track_index": 2, "name": "Drums"}),
        ("create_clip", {"track_index": 2, "clip_index": 0}),
    ))
    assert inst._song.log == []
    inst.update_display()
    response = finish_request(worker, replies)
    assert response["result"]["applied"] == [0, 1, 2]
    assert inst._song.tracks[2].name == "Drums"
    assert inst._song.log.count("begin") == inst._song.log.count("end") == 1


def test_create_track_notes_and_name_run_in_one_tick_and_one_undo_step(inst):
    """The batch that made two undo steps in Live 12.2.2: compound create_track, 500 notes, clip name."""
    worker, replies = start_request(inst, batch(
        ("edit_structure", {"action": "create_track", "kind": "midi", "name": "Lote", "clip_length": 16}),
        ("add_notes_to_clip", {"track_index": 2, "clip_index": 0, "notes": notes(500)}),
        ("set_clip_name", {"track_index": 2, "clip_index": 0, "name": "Riff"}),
    ))
    tick(inst)
    # Every change, and both ends of the undo pair, happened in the first tick;
    # the later entries saw the new track and its clip at once.
    assert inst._song.log == ["begin", ("create_midi_track", -1), ("track_name", "Lote"), ("create_clip", 16.0),
                              ("notes", 500), ("name", "Riff"), "end", TICK_END]
    assert not replies  # create_track's report is still waiting for its tick
    tick(inst)
    report = finish_request(worker, replies)["result"]
    assert tick_of(inst._song.log, "begin") == tick_of(inst._song.log, "end") == [0]
    assert len(undo_steps(inst._song.log)) == 1
    assert report["applied"] == [0, 1, 2] and report["ticks_waited"] == 1
    assert report["single_tick"] is True and report["expected_undo_steps"] == 1
    assert report["results"][0]["result"]["track_index"] == 2
    assert inst._song.tracks[2].clip_slots[0].clip.name == "Riff"


def test_verified_writes_apply_in_the_batch_tick_and_are_checked_later(inst):
    worker, replies = start_request(inst, batch(
        ("set_tempo", {"tempo": 90}),
        ("create_clip", {"track_index": 0, "clip_index": 1}),
        ("set_clip_name", {"track_index": 0, "clip_index": 1, "name": "A"}),
        ("set_song_settings", {"metronome": True}),
    ))
    tick(inst)
    assert inst._song.log == ["begin", ("tempo", 90.0), ("create_clip", 4.0), ("name", "A"), "end", TICK_END]
    assert inst._song.metronome is True and not replies
    tick(inst)
    report = finish_request(worker, replies)["result"]
    assert report["applied"] == [0, 1, 2, 3] and report["ticks_waited"] == 1
    assert report["results"][0]["result"] == {"tempo": 90.0}
    assert len(undo_steps(inst._song.log)) == 1 and report["expected_undo_steps"] == 1


def test_mcp_tool_alias_is_accepted(inst):
    clip_slot = inst._song.tracks[0].clip_slots[0]
    clip_slot.create_clip(4.0)
    inst._song.tracks[0].duplicate_clip_to_arrangement = lambda clip, time: inst._song.log.append(("dup", time))
    response = inst._execute_command(batch(
        ("duplicate_to_arrangement", {"track_index": 0, "clip_index": 0, "destination_time": 8.0})))
    assert response["result"]["results"][0]["type"] == "duplicate_session_clip_to_arrangement"
    assert ("dup", 8.0) in inst._song.log


# ---------------------------------------------------------------- preflight

@pytest.mark.parametrize("entry,match", [
    (("add_notes_to_clip", {"track_index": 0, "clip_index": 0, "notes": [{"pitch": 200}]}), "pitch must be in 0..127"),
    (("set_clip_name", {"track_index": 0, "name": "No slot"}), "Missing required field"),
    (("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "x", "colour": 3}), "Unknown field"),
    (("set_clip_name", {"track_index": True, "clip_index": 0, "name": "x"}), "nonnegative integer"),
    (("create_clip", {"track_index": 0, "clip_index": 0, "length": float("nan")}), "finite"),
    (("set_tempo", {"tempo": 5000}), "outside the supported range"),
    (("teleport", {}), "Unknown command"),
    (("get_track_info", {"track_index": 0}), "Read commands are not batchable"),
    (("fire_clip", {"track_index": 0, "clip_index": 0}), "not batchable"),
    (("load_browser_item", {"track_index": 0, "item_uri": "x"}), "not batchable"),
    (("clear_notes_from_clip", {"track_index": 0, "clip_index": 0}), "Safety policy refuses delete"),
    (("edit_structure", {"action": "delete_track", "target_id": "abc"}), "Safety policy refuses delete"),
    (("edit_structure", {"action": "rename_clip", "target_id": "abc"}), "requires clip_index, clip_id, name"),
    (("set_track_mixer", {"target_id": "abc", "volume": 0.5, "volume_db": -6}), "not both"),
    (("set_device_parameter_value", {"target_id": "a", "device_id": "b", "parameter_index": 0,
                                     "parameter_id": "c"}), "exactly one of value or display_value"),
    (("set_song_settings", {"signature_denominator": 3}), "Denominator"),
    (("modify_notes", {"target_id": "a", "location": "session", "clip_index": 0, "clip_id": "b",
                       "notes": [{"note_id": 1, "velocity": 300}]}), "Note edit 0: velocity"),
    (("modify_notes", {"target_id": "a", "location": "session", "clip_index": 0, "clip_id": "b",
                       "notes": [{"note_id": 1, "colour": 1}]}), "unknown note field"),
])
def test_one_invalid_entry_rejects_the_whole_batch(inst, entry, match):
    response = inst._execute_command(batch(
        ("create_clip", {"track_index": 0, "clip_index": 0}),
        entry,
        ("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "never"}),
    ))
    assert response["error"]["code"] == "batch_invalid"
    assert match in response["message"] and "nothing was executed" in response["message"]
    errors = details(response)["errors"]
    assert [e["index"] for e in errors] == [1] and details(response)["executed"] == 0
    assert writes(inst._song) == []
    assert not inst._song.tracks[0].clip_slots[0].has_clip


def test_every_invalid_entry_is_listed(inst):
    response = inst._execute_command(batch(
        ("set_tempo", {"tempo": "fast"}),
        ("create_clip", {"track_index": 0, "clip_index": 0}),
        ("redo", {}),
    ))
    assert [(e["index"], e["type"]) for e in details(response)["errors"]] == [(0, "set_tempo"), (2, "redo")]
    assert "+1 more" in response["message"]


def test_denied_command_and_read_only_policy_block_everything(rs, inst, tmp_path, monkeypatch):
    for policy, match in (({"deny_commands": ["set_clip_name"]}, "denied"), ({"read_only": True}, "refuses")):
        path = tmp_path / "policy.json"
        path.write_text(json.dumps(policy))
        monkeypatch.setenv("ABLETON_MCP_SAFETY_CONFIG", str(path))
        response = inst._execute_command(batch(
            ("create_clip", {"track_index": 0, "clip_index": 0}),
            ("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "x"})))
        assert response["error"]["code"] in ("batch_invalid", "safety_refused")
        assert match in response["message"]
    assert writes(inst._song) == []


def test_batches_cannot_nest_or_contain_undo(inst):
    inner = batch(("set_tempo", {"tempo": 100}))
    for entry in (("batch_commands", inner["params"]), ("undo", {}), ("redo", {})):
        response = inst._execute_command(batch(("set_tempo", {"tempo": 100}), entry))
        assert response["error"]["code"] == "batch_invalid"
        assert "cannot be nested" in response["message"] or "opens its own undo step" in response["message"]
    assert writes(inst._song) == []


def test_command_count_is_limited_to_64(rs, inst):
    assert rs.BATCH_MAX_COMMANDS == 64
    name = ("set_track_name", {"track_index": 0, "name": "n"})
    too_many = inst._execute_command(batch(*[name] * 65))
    assert too_many["status"] == "error" and "1..64" in too_many["message"]
    assert inst._execute_command(batch())["status"] == "error"
    assert writes(inst._song) == []
    response = inst._execute_command(batch(*[name] * 64))
    assert len(response["result"]["applied"]) == 64


@pytest.mark.parametrize("params", [
    {"commands": [], "extra": 1},
    {"commands": [{"type": "set_tempo", "params": {"tempo": 100}}], "stop_on_error": "no"},
    {"commands": [{"type": "set_tempo", "params": []}]},
    {"commands": [{"type": "set_tempo", "params": {"tempo": 100}, "why": "x"}]},
    {"commands": "set_tempo"},
])
def test_malformed_batch_envelope_executes_nothing(inst, params):
    response = inst._execute_command({"type": "batch_commands", "params": params})
    assert response["status"] == "error"
    assert writes(inst._song) == []


def test_total_notes_are_capped(rs, inst, monkeypatch):
    monkeypatch.setattr(rs, "BATCH_MAX_NOTES", 900)
    inst._song.tracks[0].clip_slots[0].create_clip(4.0)
    del inst._song.log[:]
    add = ("add_notes_to_clip", {"track_index": 0, "clip_index": 0, "notes": notes(500)})
    response = inst._execute_command(batch(add, add))
    assert response["error"]["code"] == "batch_invalid" and "1000 notes" in response["message"]
    assert writes(inst._song) == []


@pytest.mark.parametrize("first,second", [
    (("set_tempo", {"tempo": 90}), ("set_song_settings", {"tempo": 100, "metronome": True})),
    (("set_track_mixer", {"target_id": "t1", "mute": True}), ("set_track_mixer", {"target_id": "t1", "mute": False})),
    (("set_track_mixer", {"target_id": "t1", "volume": 0.5}), ("set_track_mixer", {"target_id": "t1", "volume_db": -6})),
    (("set_track_mixer", {"target_id": "t1", "sends": {"0": 0.2}}), ("set_track_mixer", {"target_id": "t1", "sends": {"0": 0.3}})),
    (("set_device_parameter_value", {"target_id": "t", "device_id": "d", "parameter_index": 0, "parameter_id": "p", "value": 1}),
     ("set_device_parameter_value", {"target_id": "t", "device_id": "d", "parameter_index": 0, "parameter_id": "p", "value": 2})),
    (("edit_structure", {"action": "rename_track", "target_id": "t1", "name": "A"}),
     ("edit_structure", {"action": "rename_track", "target_id": "t1", "name": "B"})),
    (("modify_notes", {"target_id": "t", "location": "session", "clip_index": 0, "clip_id": "c", "notes": [{"note_id": 3, "velocity": 90}]}),
     ("modify_notes", {"target_id": "t", "location": "session", "clip_index": 0, "clip_id": "c", "notes": [{"note_id": 3, "pitch": 61}]})),
])
def test_two_verified_writes_to_one_target_are_refused(inst, first, second):
    """Checks run after the whole batch, so the first write's check would see the second value."""
    response = inst._execute_command(batch(first, second))
    assert response["error"]["code"] == "batch_invalid"
    assert "already written by command 0" in response["message"]
    assert [e["index"] for e in details(response)["errors"]] == [1]
    assert writes(inst._song) == []


def test_disjoint_verified_targets_are_accepted(rs):
    mixer_a = rs.batch_verified_targets("set_track_mixer", {"target_id": "t1", "mute": True, "sends": {"1": 0.5}})
    mixer_b = rs.batch_verified_targets("set_track_mixer", {"target_id": "t1", "solo": True, "sends": {"0": 0.5}})
    rename = rs.batch_verified_targets("edit_structure", {"action": "rename_track", "target_id": "t1", "name": "x"})
    assert not set(mixer_a) & set(mixer_b) and not set(mixer_a) & set(rename)
    assert rs.batch_verified_targets("create_clip", {"track_index": 0, "clip_index": 0}) == []


def test_exclusive_solo_is_not_batchable(inst):
    response = inst._execute_command(batch(("set_track_mixer", {"target_id": "t1", "solo": True, "exclusive_solo": True})))
    assert response["error"]["code"] == "batch_invalid" and "exclusive_solo is not batchable" in response["message"]


# ---------------------------------------------------------------- failures while running

def test_failure_mid_batch_stops_and_reports_what_was_applied(inst):
    response = inst._execute_command(batch(
        ("create_clip", {"track_index": 0, "clip_index": 0}),
        ("add_notes_to_clip", {"track_index": 0, "clip_index": 5, "notes": notes(4)}),
        ("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "late"}),
    ))
    assert response["error"]["code"] == "batch_failed"
    report = details(response)
    assert (report["applied"], report["failed"], report["not_run"]) == ([0], [1], [2])
    assert report["results"][1]["error"]["message"] == "No clip in slot"
    assert report["results"][1]["error"]["phase"] == "apply"
    assert report["expected_undo_steps"] == 1 and report["single_tick"] is True
    assert "stopped at command 1 (add_notes_to_clip): No clip in slot" in response["message"]
    assert "Applied: 0" in response["message"] and "Expected one undo step" in response["message"]
    assert inst._song.log == ["begin", ("create_clip", 4.0), "end"]


def test_stop_on_error_false_continues_after_a_clean_failure(inst):
    response = inst._execute_command(batch(
        ("create_clip", {"track_index": 0, "clip_index": 0}),
        ("set_clip_name", {"track_index": 0, "clip_index": 7, "name": "missing"}),
        ("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "kept"}),
        stop_on_error=False,
    ))
    report = details(response)
    assert (report["applied"], report["failed"], report["not_run"]) == ([0, 2], [1], [])
    assert "finished with 1 failed command(s)" in response["message"]
    assert inst._song.tracks[0].clip_slots[0].clip.name == "kept"


def test_first_entry_failing_advises_against_undo(inst):
    response = inst._execute_command(batch(("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "x"})))
    report = details(response)
    assert report["applied"] == [] and report["expected_undo_steps"] == 0
    assert "do not call undo" in report["undo"]


def test_uncertain_failure_stops_even_without_stop_on_error(inst):
    class StuckTrackSong(Song):
        def create_midi_track(self, index):
            Song.create_midi_track(self, index)
            def refuse(length):
                raise RuntimeError("clip refused")
            self.tracks[-1].clip_slots[0].create_clip = refuse
        def delete_track(self, index):
            raise RuntimeError("cannot delete")
    inst._song = StuckTrackSong()
    response = inst._execute_command(batch(
        ("edit_structure", {"action": "create_track", "clip_length": 4}),
        ("set_track_name", {"track_index": 0, "name": "never"}),
        stop_on_error=False,
    ))
    report = details(response)
    assert report["results"][0]["error"]["rollback_complete"] is False
    assert (report["applied"], report["failed"], report["not_run"]) == ([], [0], [1])
    # The half-created track is inside the batch's one undo step.
    assert report["expected_undo_steps"] == 1 and "left partial changes" in report["undo"]
    assert ("track_name", "never") not in inst._song.log


class ClampedTempoSong(Song):
    """Live clamps the tempo it accepts; optionally refuses the restore too."""
    refuse_restore = False

    @property
    def tempo(self):
        return self._tempo

    @tempo.setter
    def tempo(self, value):
        if self.refuse_restore and value == 120.0:
            raise RuntimeError("host refused restore")
        self.log.append(("tempo", value))
        self._tempo = min(value, 200.0)


def run_ticks(inst, command, ticks):
    worker, replies = start_request(inst, command)
    for _ in range(ticks):
        inst.update_display()
    return finish_request(worker, replies)


def test_failed_check_rolls_back_on_a_later_tick_and_undo_layout_is_unknown(inst):
    inst._song = ClampedTempoSong()
    worker, replies = start_request(inst, batch(
        ("create_clip", {"track_index": 0, "clip_index": 0}),
        ("set_tempo", {"tempo": 250}),
        ("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "kept"}),
    ))
    for _ in range(3):
        tick(inst)
    report = details(finish_request(worker, replies))
    error = report["results"][1]["error"]
    assert (error["code"], error["phase"], error["rollback_complete"]) == ("mutation_failed", "verify", True)
    # The later entries had already run in the batch tick and stay applied.
    assert (report["applied"], report["failed"], report["not_run"]) == ([0, 2], [1], [])
    assert inst._song.tempo == 120.0 and inst._song.tracks[0].clip_slots[0].clip.name == "kept"
    # The restore ran a tick later: in Live that may be a second undo step, so nothing is promised.
    assert len(undo_steps(inst._song.log)) == 2
    assert report["single_tick"] is False and report["expected_undo_steps"] is None
    assert "rolled back on a later tick" in report["undo"]


def test_incomplete_rollback_after_the_batch_is_reported(inst):
    inst._song = ClampedTempoSong()
    inst._song.refuse_restore = True
    response = run_ticks(inst, batch(
        ("set_tempo", {"tempo": 250}),
        ("create_clip", {"track_index": 0, "clip_index": 0}),
        stop_on_error=False,
    ), 3)
    report = details(response)
    assert report["results"][0]["error"]["rollback_complete"] is False
    assert (report["applied"], report["failed"]) == ([1], [0])
    assert report["expected_undo_steps"] is None and "left partial changes" in report["undo"]


def test_cancelled_check_leaves_the_batch_applied_and_writes_nothing_late(inst):
    worker, replies = start_request(inst, batch(
        ("create_clip", {"track_index": 0, "clip_index": 0}),
        ("set_tempo", {"tempo": 90}),
        ("set_clip_name", {"track_index": 0, "clip_index": 0, "name": "kept"}),
    ))
    tick(inst)
    applied = list(inst._song.log)
    request, _ = inst._active_deferred
    request.cancel("deadline")
    assert "outcome unknown" in finish_request(worker, replies)["message"]
    tick(inst)
    # No rollback on the later tick: the batch stays one (unverified) undo step.
    assert inst._song.log == applied + [TICK_END]
    assert inst._song.tempo == 90.0 and inst._song.tracks[0].clip_slots[0].clip.name == "kept"
    assert len(undo_steps(inst._song.log)) == 1


def test_host_without_undo_grouping_says_so(inst):
    class Ungrouped(Song):
        begin_undo_step = None
    inst._song = Ungrouped()
    response = inst._execute_command(batch(("create_clip", {"track_index": 0, "clip_index": 0})))
    assert "begin" not in inst._song.log and "end" not in inst._song.log
    report = response["result"]
    assert report["undo_grouped"] is False and report["expected_undo_steps"] is None
    assert "no begin/end_undo_step" in report["undo"]


def test_failing_end_undo_step_is_reported(inst):
    def broken_end():
        raise RuntimeError("end refused")
    inst._song.end_undo_step = broken_end
    response = inst._execute_command(batch(("create_clip", {"track_index": 0, "clip_index": 0})))
    report = details(response)
    assert report["applied"] == [0] and report["ok"] is False and report["expected_undo_steps"] is None
    assert "closing its undo step failed: end refused" in response["message"]


def test_batch_gets_the_long_request_timeout(rs, inst):
    worker, replies = start_request(inst, batch(("set_tempo", {"tempo": 100})))
    request = inst._command_queue.queue[0]
    assert request.deadline - rs._command_clock() > rs.COMMAND_TIMEOUT
    inst.update_display()
    inst.update_display()
    finish_request(worker, replies)


# ---------------------------------------------------------------- undo / redo / state

def test_undo_state_reports_history_and_recording(inst):
    state = inst._execute_command({"type": "get_undo_state", "params": {}})["result"]
    assert state == {"can_undo": True, "can_redo": False, "record_mode": False, "session_record": False,
                     "recording_tracks": [], "recording": False}
    assert inst._song.log == []


def test_undo_runs_without_its_own_undo_step_and_reports_next_tick(inst):
    response = run_ticks(inst, {"type": "undo", "params": {}}, 2)
    assert response["result"] == {"action": "undo", "can_undo": True, "can_redo": True, "confirmed": True}
    assert inst._song.log == ["undo"]


def test_redo_requires_something_to_redo(inst):
    refused = inst._execute_command({"type": "redo", "params": {}})
    assert refused["error"]["code"] == "nothing_to_redo" and "Nothing to redo" in refused["message"]
    inst._song.can_redo = True
    assert run_ticks(inst, {"type": "redo", "params": {}}, 2)["result"]["action"] == "redo"
    assert inst._song.log == ["redo"]


def test_nothing_to_undo_is_refused(inst):
    inst._song.can_undo = False
    response = inst._execute_command({"type": "undo", "params": {}})
    assert response["error"]["code"] == "nothing_to_undo"
    assert inst._song.log == []


@pytest.mark.parametrize("recording", ["record_mode", "session_record", "slot"])
@pytest.mark.parametrize("command", ["undo", "redo"])
def test_undo_and_redo_are_refused_while_recording(inst, recording, command):
    inst._song.can_redo = True
    if recording == "slot":
        track = inst._song.tracks[1]
        track.playing_slot_index = 3
        track.clip_slots[3].is_recording = True
    else:
        setattr(inst._song, recording, True)
    response = inst._execute_command({"type": command, "params": {}})
    assert response["error"]["code"] == "recording_active"
    assert "while Live is recording" in response["message"]
    assert inst._song.log == []
    state = inst._execute_command({"type": "get_undo_state", "params": {}})["result"]
    assert state["recording"] is True
    if recording == "slot":
        assert state["recording_tracks"] == [1]


def test_unreadable_recording_state_fails_closed(inst):
    class NoRecordMode(Song):
        @property
        def record_mode(self):
            raise RuntimeError("unavailable")
        @record_mode.setter
        def record_mode(self, value):
            pass
    inst._song = NoRecordMode()
    response = inst._execute_command({"type": "undo", "params": {}})
    assert response["error"]["code"] == "recording_state_unknown"
    assert inst._song.log == []
    state = inst._execute_command({"type": "get_undo_state", "params": {}})["result"]
    assert state["recording"] is None and "record_mode" in state["unavailable"]


@pytest.mark.parametrize("can_undo", ["missing", "method"])
def test_missing_can_undo_is_refused_not_guessed(inst, can_undo):
    inst._song = types.SimpleNamespace(record_mode=False, session_record=False, tracks=[],
                                       undo=lambda: pytest.fail("undo without can_undo"))
    if can_undo == "method":
        inst._song.can_undo = lambda: True
    response = inst._execute_command({"type": "undo", "params": {}})
    assert response["error"]["code"] == "unsupported"


def test_recording_clip_is_found_when_slot_has_no_recording_flag(inst):
    class OldSlot:
        has_clip = True
        clip = types.SimpleNamespace(is_recording=True)
    track = inst._song.tracks[0]
    track.clip_slots = [OldSlot()]
    track.playing_slot_index = 0
    assert inst._execute_command({"type": "undo", "params": {}})["error"]["code"] == "recording_active"


def test_undo_policy_and_params_are_enforced(inst, tmp_path, monkeypatch):
    assert inst._execute_command({"type": "undo", "params": {"steps": 2}})["status"] == "error"
    path = tmp_path / "no-undo.json"
    path.write_text(json.dumps({"allow": {"undo": False}}))
    monkeypatch.setenv("ABLETON_MCP_SAFETY_CONFIG", str(path))
    response = inst._execute_command({"type": "undo", "params": {}})
    assert response["error"]["code"] == "safety_refused"
    assert inst._song.log == []


def test_new_commands_are_advertised(rs):
    caps = make_instance(rs)._get_script_info()["capabilities"]
    assert {"batch_commands", "undo", "redo", "get_undo_state"} <= set(caps)


# ---------------------------------------------------------------- shared tables

def test_batch_tables_cover_every_accepted_field(rs):
    assert set(rs.STRUCTURE_REQUIRED_FIELDS) == set(rs.STRUCTURE_ACTIONS)
    extra_checked = {"notes"} | set(rs.SONG_SETTING_FIELDS)
    for command, (required, accepted, extra) in rs.BATCH_COMMAND_SPECS.items():
        assert command in rs.SCRIPT_CAPABILITIES
        for field in set(required) | set(accepted):
            assert field in rs.BATCH_FIELD_CHECKS or field in extra_checked, (command, field)


def test_largest_note_batch_fits_the_socket_limit(rs):
    """BATCH_MAX_NOTES notes with all 8 fields, in 21 clip/notes/name triples, fit one request."""
    full = [dict(n, mute=False, probability=1.0, velocity_deviation=0.0, release_velocity=64.0)
            for n in notes(rs.BATCH_MAX_NOTES // 21 + 1)]
    commands = []
    for slot in range(21):
        commands += [{"type": "create_clip", "params": {"track_index": 0, "clip_index": slot, "length": 64.0}},
                     {"type": "add_notes_to_clip", "params": {"track_index": 0, "clip_index": slot, "notes": full}},
                     {"type": "set_clip_name", "params": {"track_index": 0, "clip_index": slot, "name": "Part"}}]
    payload = json.dumps({"type": "batch_commands", "params": {"commands": commands}}).encode("utf-8")
    assert len(commands) <= rs.BATCH_MAX_COMMANDS
    assert sum(len(c["params"].get("notes", ())) for c in commands) >= rs.BATCH_MAX_NOTES
    assert len(payload) < rs.MAX_REQUEST_BYTES


# ---------------------------------------------------------------- framing

def test_framing_parses_a_large_request_once(rs, monkeypatch):
    payload = json.dumps(batch(("add_notes_to_clip", {"track_index": 0, "clip_index": 0, "notes": notes(3000)})))
    payload = payload.encode("utf-8")
    chunks = [payload[i:i + 1000] for i in range(0, len(payload), 1000)]
    ends_with_brace = sum(1 for c in chunks if c.endswith(b"}"))
    calls = []
    real = rs.json

    def counting_loads(text):
        calls.append(len(text))
        return real.loads(text)

    monkeypatch.setattr(rs, "json", types.SimpleNamespace(loads=counting_loads, dumps=real.dumps))
    inst = make_instance(rs)
    inst.running = True
    received = []
    inst._process_command = lambda command, client=None: received.append(command) or {"status": "success", "result": {}}
    inst._handle_client(FakeClient(chunks))
    assert len(received) == 1 and received[0]["params"]["commands"][0]["type"] == "add_notes_to_clip"
    assert len(calls) <= ends_with_brace and len(calls) < len(chunks) // 10


def test_non_object_payload_still_gets_an_error_reply(rs):
    import threading
    inst = make_instance(rs)
    inst.running = True
    client = FakeClient([b"[1,", b" 2]"])
    worker = threading.Thread(target=inst._handle_client, args=(client,))  # a socket worker, as in Live
    worker.start()
    worker.join(2.0)
    replies = [json.loads(frame) for frame in client.sent]
    assert replies == [{"status": "error", "message": "Command must be an object"}]


@pytest.mark.parametrize("buffer,expected", [
    (b'{"type": "x"', False), (b'{"type": "x"}', True), (b'{"type": "x"}\n', True),
    (b"[1, 2", True), (b"", True), (b'  {"a": 1', False),
])
def test_request_may_be_complete(rs, buffer, expected):
    assert rs.request_may_be_complete(bytearray(buffer)) is expected


# ---------------------------------------------------------------- MCP tools

class FakeConnection:
    def __init__(self, result=None, error=None):
        self.sent = []
        self.result = result
        self.error = error

    def send_command(self, command, params=None):
        self.sent.append((command, params))
        if self.error:
            raise self.error
        return self.result


def tool_server(monkeypatch, connection):
    import MCP_Server.script_handshake as handshake
    monkeypatch.setattr(handshake, "require_capability", lambda name: None)
    mcp = FastMCP("batch-test")
    integration_tools.register_tools(mcp, lambda: connection)
    return mcp


def call(mcp, name, **arguments):
    result = asyncio.run(mcp.call_tool(name, arguments))
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


def test_tools_have_named_arguments(monkeypatch):
    mcp = tool_server(monkeypatch, FakeConnection())
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert set(tools["batch_commands"].inputSchema["properties"]) == {"commands", "stop_on_error"}
    for name in ("undo", "redo", "get_undo_state"):
        assert tools[name].inputSchema.get("properties", {}) == {}


def test_batch_tool_sends_one_command(monkeypatch):
    connection = FakeConnection(result={"ok": True, "applied": [0]})
    mcp = tool_server(monkeypatch, connection)
    commands = [{"type": "set_tempo", "params": {"tempo": 100}}]
    assert call(mcp, "batch_commands", commands=commands) == {"ok": True, "applied": [0]}
    assert connection.sent == [("batch_commands", {"commands": commands, "stop_on_error": True})]
    assert call(mcp, "undo") == {"ok": True, "applied": [0]}
    assert connection.sent[-1] == ("undo", {})


def test_batch_tool_failure_keeps_the_report(monkeypatch):
    report = {"applied": [0], "failed": [1], "undo": "One undo reverts this whole batch"}
    error = AbletonCommandError("Batch stopped at command 1", {"code": "batch_failed", "details": report})
    mcp = tool_server(monkeypatch, FakeConnection(error=error))
    with pytest.raises(ToolError) as raised:
        call(mcp, "batch_commands", commands=[{"type": "set_tempo", "params": {"tempo": 100}}])
    text = str(raised.value)
    assert "Batch stopped at command 1" in text and '"failed":[1]' in text


def test_oversized_or_empty_batch_is_refused_before_sending(monkeypatch):
    connection = FakeConnection(result={})
    mcp = tool_server(monkeypatch, connection)
    monkeypatch.setattr(integration_tools, "MAX_REQUEST_BYTES", 2000)
    big = [{"type": "add_notes_to_clip", "params": {"track_index": 0, "clip_index": 0, "notes": notes(100)}}]
    with pytest.raises(ToolError, match="Split it"):
        call(mcp, "batch_commands", commands=big)
    with pytest.raises(ToolError, match="1..64"):
        call(mcp, "batch_commands", commands=[])
    assert connection.sent == []


def test_server_limits_mirror_the_remote_script(rs):
    assert integration_tools.BATCH_MAX_COMMANDS == rs.BATCH_MAX_COMMANDS
    assert integration_tools.MAX_REQUEST_BYTES == rs.MAX_REQUEST_BYTES


def test_server_waits_long_enough_for_a_batch():
    from tests.test_connection import ResponseSocket, response_bytes
    from MCP_Server.server import AbletonConnection
    sock = ResponseSocket([response_bytes({"ok": True})])
    assert AbletonConnection("localhost", 9878, sock=sock).send_command("batch_commands", {}) == {"ok": True}
    assert sock.timeout == 65.0
