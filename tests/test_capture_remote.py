"""Resample capture (item 1.1) in the Remote Script, against a fake Live Object Model.

The fake LOM plays the Arrangement in beats as the test clock advances, records
an armed Session slot fired with record_length, honours count-in, and can apply
property writes only on the next tick ("async" mode) to exercise the verified
setup. The fake shape follows the tests of PR ahujasid/ableton-mcp#143 (Erik
Jacobs, MIT), extended for this fork's job model. No Ableton, no network.
"""
import json
import math
import types

import pytest

from tests.test_remote_script_bridge import _load_script_module, make_instance, start_request, finish_request

TICK = 0.1
SR = 48000


# ---------------------------------------------------------------- fake LOM

class Recorded(object):
    """Logs every attribute write after construction; listed fields can land one tick late."""
    ASYNC = ()
    QUIET = ("undo_depth", "undo_max", "undo_steps", "pending", "veto")  # test bookkeeping, not host state

    def __setattr__(self, name, value):
        song = self.__dict__.get("_song")
        if song is not None and self.__dict__.get("_ready") and not name.startswith("_") and name not in self.QUIET:
            song.log.append(("set", type(self).__name__, name, value))
            if name in song.fail_set.get(type(self).__name__, ()):
                raise RuntimeError("host refused " + name)
            if name in song.ignore_set.get(type(self).__name__, ()) or (song.veto and song.veto(self, name, value)):
                return
            if song.async_writes and name in self.ASYNC:
                song.pending.append((self, name, value))
                return
        object.__setattr__(self, name, value)


class Param(Recorded):
    def __init__(self, song, value=0.85):
        self._song = song
        self.value, self.min, self.max = value, 0.0, 1.0
        self._ready = True

    def str_for_value(self, value):
        if value <= self.min:
            return "-inf dB"
        return "%.1f dB" % (20 * math.log10(value / 0.85))


class Routing(object):
    def __init__(self, name):
        self.display_name = name


class Mixer(object):
    def __init__(self, song):
        self.volume = Param(song)
        self.panning = Param(song, 0.0)


class Clip(Recorded):
    def __init__(self, song, path):
        self._song = song
        self.name = ""
        self.is_recording = True
        self.file_path = path
        self.sample_rate = float(SR)
        self.sample_length = 0
        self.length = 0.0
        self._ready = True


class Slot(Recorded):
    def __init__(self, song, track):
        self._song, self._track = song, track
        self.clip = None
        self._pending_length = None
        self._recorded = 0.0
        self._ready = True

    @property
    def has_clip(self):
        return self.clip is not None

    @property
    def is_recording(self):
        return self.clip is not None and self.clip.is_recording

    @property
    def will_record_on_start(self):
        # As in Live 12.2.2: False on an idle slot, even on an armed track.
        return False

    def fire(self, record_length=None, launch_quantization=None, force_legato=False):
        song = self._song
        song.log.append(("fire", record_length, launch_quantization, force_legato))
        song.fires.append((record_length, launch_quantization, force_legato))
        if song.dead_fire or self.clip is not None or not self._track.arm:
            return
        self._pending_length = record_length
        song.begin_recording(self)

    def delete_clip(self):
        self.clip = None


class Track(Recorded):
    ASYNC = ("arm",)

    def __init__(self, song, name, kind="midi", arm=False, implicit_arm=False, monitoring=1,
                 input_name=None, clips_end=None):
        self._song = song
        self.name = name
        self.kind = kind
        self.has_audio_input = kind == "audio"
        self.has_midi_input = kind == "midi"
        self.can_be_armed = True
        self.arm = arm
        self.implicit_arm = implicit_arm
        self.current_monitoring_state = monitoring
        options = (["Ext. In", "Resampling"] if kind == "audio" else ["All Ins"]) + ["No Input"]
        if kind == "audio" and song.no_resampling:
            options.remove("Resampling")
        self.available_input_routing_types = [Routing(n) for n in options]
        self.input_routing_type = self.available_input_routing_types[0] if input_name is None else next(
            r for r in self.available_input_routing_types if r.display_name == input_name)
        self.mixer_device = Mixer(song)
        self.mute = self.solo = False
        self.back_to_arranger = False
        self.is_grouped = False
        self.playing_slot_index = -1
        self.clip_slots = [Slot(song, self) for _ in song.scenes]
        self.arrangement_clips = [types.SimpleNamespace(end_time=clips_end)] if clips_end else []
        self.devices = []
        self._ready = True


class View(Recorded):
    def __init__(self, song):
        self._song = song
        self._selected_track = None
        self.selected_scene = None
        self.detail_clip = None
        self._ready = True

    @property
    def selected_track(self):
        return self._selected_track

    @selected_track.setter
    def selected_track(self, track):
        self._selected_track = track
        self._song.update_auto_arm()


class Song(Recorded):
    ASYNC = ("loop", "metronome", "start_time", "current_song_time")

    def __init__(self, async_writes=False):
        object.__setattr__(self, "_song", self)
        self.log, self.pending, self.fires = [], [], []
        self.fail_set, self.ignore_set = {}, {}
        self.veto = None
        self.async_writes = async_writes
        self.no_resampling = self.dead_fire = self.frozen = False
        self.bta_on_fire = self.session_on_fire = self.session_on_record = False
        self.pinned_implicit = []  # auto-armed regardless of the selection (another control surface)
        self.undo_depth = self.undo_max = self.undo_steps = 0
        self.scenes = [object(), object()]
        self.view = View(self)
        self.tempo = 120.0
        self.signature_numerator = self.signature_denominator = 4
        self.is_playing = False
        self.is_counting_in = False
        self.count_in_duration = 0
        self.record_mode = self.session_record = False
        self.back_to_arranger = False
        self.loop = True
        self.metronome = True
        self.start_time = 8.0
        self.current_song_time = 4.0
        self.song_length = 128.0
        self.file_path = "C:/Sets/Teste/Teste.als"
        self.can_undo = True
        self.can_redo = False
        self.master_track = types.SimpleNamespace(name="Main", mixer_device=Mixer(self), devices=[
            types.SimpleNamespace(name="Limiter", class_name="Limiter", is_active=True)])
        self.return_tracks = [types.SimpleNamespace(name="A-Reverb", mute=False, solo=False, mixer_device=Mixer(self))]
        self.tracks = [
            Track(self, "Drums", clips_end=32.0),
            Track(self, "Guitar", kind="audio", arm=True, input_name="Ext. In"),
            Track(self, "Piano"),
        ]
        self.view.selected_track = self.tracks[2]  # Launchkey Auto-Arm: the selected MIDI track is armed
        self._recording_slot = None
        self._count_left = 0.0
        self._ready = True
        del self.log[:]  # construction is not host activity

    def update_auto_arm(self):
        for track in self.__dict__.get("tracks", []):
            implicit = track in self.pinned_implicit or (track is self.view.selected_track and track.kind == "midi")
            object.__setattr__(track, "implicit_arm", implicit)

    # undo ------------------------------------------------------------------
    def begin_undo_step(self):
        self.undo_depth += 1
        self.undo_steps += 1
        self.undo_max = max(self.undo_max, self.undo_depth)

    def end_undo_step(self):
        self.undo_depth -= 1

    # structure ---------------------------------------------------------------
    def create_audio_track(self, index):
        self.log.append(("create_audio_track", index))
        track = Track(self, "Audio", kind="audio")
        self.tracks.append(track)
        self.view.selected_track = track  # Live selects a new track

    def delete_track(self, index):
        self.log.append(("delete_track", index))
        track = self.tracks.pop(index)
        if self.view.selected_track is track:
            self.view.selected_track = self.tracks[0]  # not the original selection: restore must act
        if self.view.detail_clip is not None and any(s.clip is self.view.detail_clip for s in track.clip_slots):
            self.view.detail_clip = None

    # transport ---------------------------------------------------------------
    def stop_playing(self):
        self.log.append(("stop_playing",))
        object.__setattr__(self, "is_playing", False)
        object.__setattr__(self, "is_counting_in", False)
        slot = self._recording_slot
        if slot is not None and slot.clip is not None and slot.clip.is_recording:
            self.close_clip(slot, slot._recorded)
        self._recording_slot = None

    def trigger_session_record(self, record_length=None):
        self.log.append(("trigger_session_record", record_length))
        scene = self.scenes.index(self.view.selected_scene)
        object.__setattr__(self, "session_record", True)
        for track in self.tracks:
            if (track.arm or track.implicit_arm) and track.clip_slots[scene].clip is None:
                track.clip_slots[scene]._pending_length = record_length
                self.begin_recording(track.clip_slots[scene])

    def begin_recording(self, slot):
        if not self.is_playing:
            object.__setattr__(self, "is_playing", True)
            object.__setattr__(self, "current_song_time", self.start_time)
            bars = {0: 0, 1: 1, 2: 2, 3: 4}[self.count_in_duration]
            if bars:
                object.__setattr__(self, "is_counting_in", True)
                self._count_left = bars * 4.0
        self._recording_slot = slot
        slot._recorded = 0.0
        if self.bta_on_fire:
            object.__setattr__(self, "back_to_arranger", True)
            object.__setattr__(slot._track, "back_to_arranger", True)
        if self.session_on_fire:
            object.__setattr__(self, "session_record", True)
        if not self.is_counting_in:
            self.open_clip(slot)

    def open_clip(self, slot):
        slot.clip = Clip(self, "C:/Sets/Teste/Samples/Recorded/%s 0001.wav" % slot._track.name)
        if self.session_on_record:  # Live 12.2.2: lit when the slot starts recording (after any count-in)
            object.__setattr__(self, "session_record", True)

    def close_clip(self, slot, beats):
        clip = slot.clip
        object.__setattr__(clip, "is_recording", False)
        clip.length = beats
        clip.sample_length = int(round(beats * 60.0 / self.tempo * SR))

    def tick(self, seconds):
        for owner, name, value in self.pending:
            object.__setattr__(owner, name, value)
        self.pending = []
        if not self.is_playing or self.frozen:
            return
        beats = seconds * self.tempo / 60.0
        slot = self._recording_slot
        if self.is_counting_in:
            self._count_left -= beats
            if self._count_left <= 1e-9:
                object.__setattr__(self, "is_counting_in", False)
                if slot is not None:
                    self.open_clip(slot)
            return
        object.__setattr__(self, "current_song_time", self.current_song_time + beats)
        if slot is not None and slot.clip is not None and slot.clip.is_recording:
            slot._recorded += beats
            if slot._pending_length is not None and slot._recorded >= slot._pending_length - 1e-9:
                self.close_clip(slot, slot._pending_length)
                self._recording_slot = None  # the clip plays on; the transport keeps running


def state_of(song):
    """Everything the capture may touch and must give back."""
    view = song.view
    return {
        "tracks": list(song.tracks),
        "arms": [t.arm for t in song.tracks],
        "implicit_arms": [t.implicit_arm for t in song.tracks],
        "monitoring": [t.current_monitoring_state for t in song.tracks],
        "loop": song.loop, "metronome": song.metronome,
        "start_time": song.start_time, "current_song_time": song.current_song_time,
        "selected_track": view.selected_track, "selected_scene": view.selected_scene,
        "detail_clip": view.detail_clip,
        "back_to_arranger": song.back_to_arranger, "record_mode": song.record_mode,
        "session_record": song.session_record, "is_playing": song.is_playing,
    }


class Clock(object):
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Rig(object):
    """Mirrors update_display(): advance the host, then the capture job, then the request."""

    def __init__(self, rs, inst, song, clock):
        self.rs, self.inst, self.song, self.clock = rs, inst, song, clock
        self.states = []

    def tick(self, dt=TICK):
        self.clock.t += dt
        self.song.tick(dt)
        self.inst._advance_capture_job()
        job = self.inst._capture_job
        if job is not None and (not self.states or self.states[-1] != job.state):
            self.states.append(job.state)

    def command(self, command_type, **params):
        return self.inst._execute_command({"type": command_type, "params": params})

    def settle(self, operation, max_ticks=200):
        """Poll a DeferredOperation like _advance_operation, returning (result, error)."""
        for _ in range(max_ticks):
            self.tick()
            try:
                result = operation.poll()
            except Exception as error:
                operation.close(failed=True)
                return None, error
            if result is not self.rs._WAIT_FOR_TICK:
                operation.close()
                return result, None
        raise AssertionError("operation never settled")

    def start(self, **params):
        response = self.command("start_capture", **params)
        assert isinstance(response, self.rs.DeferredOperation), response
        return self.settle(response)

    def run_out(self, max_ticks=3000, each=None):
        for _ in range(max_ticks):
            job = self.inst._capture_job
            if not job.active:
                return job
            if each:
                each(self)
            self.tick()
        raise AssertionError("capture never ended")


@pytest.fixture
def rs(monkeypatch, tmp_path):
    policy = tmp_path / "safety.json"
    policy.write_text("{}")
    monkeypatch.setenv("ABLETON_MCP_SAFETY_CONFIG", str(policy))
    module = _load_script_module()
    clock = Clock()
    monkeypatch.setattr(module, "_command_clock", clock)
    module.test_clock = clock
    return module


def make_rig(rs, async_writes=False, app=None):
    song = Song(async_writes=async_writes)
    inst = make_instance(rs, application=app or types.SimpleNamespace(average_process_usage=0.2,
                                                                       peak_process_usage=0.4))
    inst._song = song
    return Rig(rs, inst, song, rs.test_clock)


# ---------------------------------------------------------------- happy path

@pytest.mark.parametrize("async_writes", [False, True])
def test_capture_records_the_range_and_gives_the_set_back(rs, async_writes):
    rig = make_rig(rs, async_writes)
    song = rig.song
    guitar, piano = song.tracks[1], song.tracks[2]
    song.view.detail_clip = detail = object()
    before = state_of(song)

    started, error = rig.start(start_beat=16.0, end_beat=32.0)
    assert error is None, error
    assert started["state"] == "recording" and started["record_length_beats"] == 16.0
    assert started["estimated_seconds"] == 8.0
    temp = song.tracks[-1]
    # Setup as designed: Resampling, monitoring Off, silent fader, others disarmed, loop/metronome off.
    assert temp.name == started["track_name"] and temp.name.startswith("MCP Resample ")
    assert temp.input_routing_type.display_name == "Resampling"
    assert temp.current_monitoring_state == 2 and temp.mixer_device.volume.value == 0.0 and temp.arm
    assert guitar.arm is False and song.loop is False and song.metronome is False
    assert piano.implicit_arm is False and song.view.selected_track is temp  # D8: Auto-Arm released
    assert song.record_mode is False and song.session_record is False
    assert song.fires == [(16.0, 0, False)]
    # The setup's undo step closed with the start request.
    assert song.undo_depth == 0

    job = rig.run_out()
    assert job.state == "done", job.error
    status = job.status()
    assert rig.states[rig.states.index("recording"):] == ["recording", "finishing", "restoring", "done"]
    assert status["rec_start_song_time"] == pytest.approx(16.2, abs=0.25)
    assert status["file"]["path"].endswith("Samples/Recorded/%s 0001.wav" % temp.name)
    assert status["file"]["sample_length"] == 8 * SR and status["file"]["sample_rate"] == SR
    assert status["progress"] == 1.0 and not status["partial"] and not status["tainted"]
    assert status["restore"]["rollback_complete"] is True and status["restore"]["skipped"] == []
    assert {"arm:1:Guitar", "loop", "metronome", "start_time", "current_song_time",
            "selected_track"} <= set(status["restore"]["restored"])
    # The set is exactly as before: same tracks, arms, transport flags, selection.
    after = state_of(song)
    assert after == before, {k: (before[k], after[k]) for k in before if before[k] != after[k]}
    assert song.view.detail_clip is detail and piano.implicit_arm  # Auto-Arm is back with the selection
    # Undo: setup and teardown each closed their own step, never nested.
    assert song.undo_depth == 0 and song.undo_max == 1 and song.undo_steps == 2
    codes = {w["code"] for w in status["warnings"]}
    assert {"implicit_armed", "master_chain"} <= codes and "unsaved_set" not in codes
    assert status["master"]["devices"][0]["name"] == "Limiter" and status["master"]["volume_db"] == 0.0
    assert status["beat_offset_s"] == 0.0 and status["signature"] == [4, 4]
    json.dumps(status, allow_nan=False)


def test_capture_through_the_main_thread_dispatcher(rs):
    rig = make_rig(rs)
    worker, replies = start_request(rig.inst, {"type": "start_capture", "params": {"start_beat": 0.0, "end_beat": 8.0}})
    for _ in range(20):
        rig.clock.t += TICK
        rig.song.tick(TICK)
        rig.inst.update_display()
        if replies:
            break
    started = finish_request(worker, replies)
    assert started["status"] == "success" and started["result"]["state"] == "recording"
    job_id = started["result"]["job_id"]
    for _ in range(200):
        rig.clock.t += TICK
        rig.song.tick(TICK)
        rig.inst.update_display()
    worker, replies = start_request(rig.inst, {"type": "get_capture_status", "params": {"job_id": job_id}})
    rig.inst.update_display()
    status = finish_request(worker, replies)["result"]
    assert status["state"] == "done" and status["restore"]["rollback_complete"]
    assert len(rig.song.tracks) == 3


def test_default_end_is_the_last_arrangement_clip_plus_tail(rs):
    rig = make_rig(rs)
    started, error = rig.start(start_beat=24.0, tail_beats=4.0)
    assert error is None and started["end_beat"] == 36.0


def test_count_in_is_waited_for_and_reported(rs):
    rig = make_rig(rs)
    rig.song.count_in_duration = 1  # one bar
    started, _ = rig.start(start_beat=0.0, end_beat=8.0)
    assert started["state"] == "counting_in" and started["count_in_bars"] == 1
    job = rig.run_out()
    assert job.state == "done" and rig.states.index("counting_in") < rig.states.index("recording")
    assert job.status()["file"]["sample_length"] == 4 * SR


def test_back_to_arrangement_lit_only_by_the_capture_is_switched_off(rs):
    rig = make_rig(rs)
    rig.song.bta_on_fire = True
    rig.start(start_beat=0.0, end_beat=4.0)
    assert rig.song.back_to_arranger is True
    job = rig.run_out()
    assert rig.song.back_to_arranger is False and "back_to_arranger" in job.restore["restored"]


def test_back_to_arrangement_is_left_lit_when_a_user_track_left_the_arrangement(rs):
    rig = make_rig(rs)
    rig.song.bta_on_fire = True
    rig.start(start_beat=0.0, end_beat=4.0)
    object.__setattr__(rig.song.tracks[0], "back_to_arranger", True)  # user launched a clip
    job = rig.run_out()
    assert rig.song.back_to_arranger is True
    assert any(s["field"] == "back_to_arranger" for s in job.restore["skipped"])
    assert "arrangement_detached_by_user" in {w["code"] for w in job.warnings}


def test_slot_fire_lighting_session_record_is_not_mistaken_for_the_user(rs):
    rig = make_rig(rs)
    rig.song.session_on_fire = True
    rig.start(start_beat=0.0, end_beat=4.0)
    job = rig.run_out()
    assert job.state == "done" and rig.song.session_record is False


@pytest.mark.parametrize("count_in", [0, 1])
def test_session_record_lit_when_recording_starts_is_not_the_user(rs, count_in):
    # Live 12.2.2 (30/11/2026): with a 1-bar count-in the Session Record button lights only when the
    # slot starts recording, after the count-in; the first real capture aborted on it.
    rig = make_rig(rs)
    rig.song.count_in_duration = count_in
    rig.song.session_on_record = True
    before = state_of(rig.song)
    started, error = rig.start(start_beat=0.0, end_beat=8.0)
    assert error is None, error
    job = rig.run_out()
    assert job.state == "done" and job.error is None, job.error
    assert rig.song.session_record is False
    assert state_of(rig.song) == before


def test_short_take_with_default_clip_length_is_not_done(rs):
    # A one-bar capture cut short: Live may report the clip as 4 beats long while it holds a few frames.
    rig = make_rig(rs)
    song = rig.song
    rig.start(start_beat=0.0, end_beat=4.0)
    rig.tick()
    slot = song._recording_slot
    assert slot is not None and slot.clip.is_recording
    song.close_clip(slot, 0.05)
    slot.clip.length = 4.0
    song._recording_slot = None
    job = rig.run_out()
    assert job.state == "aborted" and job.error["code"] == "stopped_early", job.error


def test_session_record_switched_off_mid_capture_is_not_done(rs):
    # Switching Session Record off ends the take early while the transport keeps playing.
    rig = make_rig(rs)
    song = rig.song
    song.session_on_record = True
    rig.start(start_beat=0.0, end_beat=16.0)
    for _ in range(5):
        rig.tick()
    slot = song._recording_slot
    assert slot is not None and slot.clip.is_recording
    object.__setattr__(song, "session_record", False)
    song.close_clip(slot, slot._recorded)
    song._recording_slot = None
    job = rig.run_out()
    assert job.state == "aborted" and job.error["code"] == "stopped_early" and job.partial, job.error


# ---------------------------------------------------------------- preconditions

def lit_back_to_arrangement(song):
    song.back_to_arranger = True
    song.tracks[0].back_to_arranger = True


def recording_slot(song):
    track = song.tracks[0]
    track.playing_slot_index = 0
    track.clip_slots[0].clip = Clip(song, "x")


def leftover(song):
    song.tracks.append(Track(song, "MCP Resample 1a2b3c", kind="audio"))


@pytest.mark.parametrize("arrange,params,code", [
    (lambda s: setattr(s, "is_playing", True), {}, "transport_running"),
    (lambda s: setattr(s, "record_mode", True), {}, "recording_armed"),
    (lambda s: setattr(s, "session_record", True), {}, "recording_armed"),
    (recording_slot, {}, "recording_armed"),
    (lambda s: setattr(s, "is_counting_in", True), {}, "counting_in"),
    (lit_back_to_arrangement, {}, "arrangement_detached"),
    (leftover, {}, "leftover_capture_track"),
    (None, {"start_beat": 8.0, "end_beat": 8.0}, "empty_range"),
    (None, {"start_beat": 8.0, "end_beat": 4.0}, "empty_range"),
    (None, {"start_beat": -1.0}, "invalid_request"),
    (None, {"start_beat": float("nan")}, "invalid_request"),
    (None, {"start_beat": 0.0, "colour": 1}, "invalid_request"),
    (None, {"start_beat": 0.0, "method": "arrangement"}, "invalid_request"),
    (None, {"start_beat": 0.0, "end_beat": 121.0}, "capture_too_long"),
    (lambda s: setattr(s, "scenes", []), {}, "no_scene"),
])
def test_each_precondition_refuses_before_any_write(rs, arrange, params, code):
    rig = make_rig(rs)
    if arrange:
        arrange(rig.song)
    del rig.song.log[:]
    request = {"start_beat": 0.0, "end_beat": 8.0}
    request.update(params)
    if "start_beat" in params and "end_beat" not in params:
        request.pop("end_beat")
    response = rig.command("start_capture", **request)
    assert isinstance(response, dict) and response["status"] == "error", response
    assert response["error"]["code"] == code, response["message"]
    assert rig.song.log == [] and rig.inst._capture_job is None
    assert rig.song.undo_depth == 0


def test_detached_tracks_are_listed(rs):
    rig = make_rig(rs)
    lit_back_to_arrangement(rig.song)
    response = rig.command("start_capture", start_beat=0.0, end_beat=4.0)
    assert response["error"]["details"]["detached_tracks"] == [{"track_index": 0, "name": "Drums"}]


def test_return_to_arrangement_presses_the_button_on_request(rs):
    rig = make_rig(rs)
    lit_back_to_arrangement(rig.song)
    started, error = rig.start(start_beat=0.0, end_beat=4.0, return_to_arrangement=True)
    assert error is None and rig.song.back_to_arranger is False
    job = rig.run_out()
    assert job.state == "done" and rig.song.back_to_arranger is False  # not restored: it cannot be undone


@pytest.mark.parametrize("policy", [{"read_only": True}, {"allow": {"playback": False}}, {"allow": {"structure": False}},
                                    {"deny_commands": ["start_capture"]}])
def test_safety_policy_refuses_before_any_write(rs, tmp_path, monkeypatch, policy):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy))
    monkeypatch.setenv("ABLETON_MCP_SAFETY_CONFIG", str(path))
    rig = make_rig(rs)
    response = rig.command("start_capture", start_beat=0.0, end_beat=4.0)
    assert response["error"]["code"] == "safety_refused" and rig.song.log == []


# ---------------------------------------------------------------- the 60 s limit

def test_sixty_seconds_is_the_longest_capture(rs):
    rig = make_rig(rs)  # 120 BPM: 120 beats = 60 s
    response = rig.command("start_capture", start_beat=0.0, end_beat=120.5)
    assert response["error"]["code"] == "capture_too_long"
    assert "at most 60 s" in response["message"] and "up to beat 120" in response["message"]
    assert response["error"]["details"]["max_end_beat"] == 120.0
    response = rig.command("start_capture", start_beat=0.0, end_beat=118.0, tail_beats=4.0)
    assert response["error"]["code"] == "capture_too_long"
    assert rig.song.log == []
    started, error = rig.start(start_beat=0.0, end_beat=120.0)
    assert error is None and started["estimated_seconds"] == 60.0


def test_the_limit_follows_the_tempo(rs):
    rig = make_rig(rs)
    rig.song.tempo = 60.0
    assert rig.command("start_capture", start_beat=0.0, end_beat=61.0)["error"]["code"] == "capture_too_long"


# ---------------------------------------------------------------- failures during setup

def no_resampling(song):
    song.no_resampling = True


def arm_refused(song):
    # Only the temporary track refuses to arm; the others are still disarmed and re-armed.
    song.veto = lambda obj, name, value: name == "arm" and value is True and obj.name.startswith("MCP Resample")


def start_time_raises(song):
    song.fail_set["Song"] = ("start_time",)


def start_time_ignored(song):
    song.ignore_set["Song"] = ("start_time",)


@pytest.mark.parametrize("async_writes", [False, True])
@pytest.mark.parametrize("arrange,code", [
    (no_resampling, "resampling_unavailable"),
    (arm_refused, "arm_failed"),
    (start_time_raises, "capture_error"),
    (start_time_ignored, "start_position_mismatch"),
])
def test_setup_failure_rolls_everything_back(rs, arrange, code, async_writes):
    rig = make_rig(rs, async_writes)
    song = rig.song
    before = state_of(song)
    arrange(song)
    result, error = rig.start(start_beat=16.0, end_beat=24.0)
    assert result is None and isinstance(error, rs.CommandFailure)
    assert error.code == code, error
    assert error.details["rollback_complete"] is True, error.details
    assert "setup rolled back" in str(error)
    json.dumps(error.details, allow_nan=False)  # travels back over the socket
    job = rig.inst._capture_job
    assert job.state == "failed" and not job.fired and not job.partial
    after = state_of(song)
    assert after == before, {k: (before[k], after[k]) for k in before if before[k] != after[k]}
    assert song.fires == [] and song.undo_depth == 0 and song.undo_max == 1
    assert ("delete_track", 3) in song.log


def test_create_failure_leaves_nothing(rs):
    rig = make_rig(rs)
    def broken(index):
        rig.song.tracks.append(Track(rig.song, "half made", kind="audio"))
        raise RuntimeError("host failure")
    rig.song.create_audio_track = broken
    response = rig.command("start_capture", start_beat=0.0, end_beat=4.0)
    assert response["error"]["code"] == "create_failed"
    assert response["error"]["details"]["rollback_complete"] is True
    assert len(rig.song.tracks) == 3 and rig.inst._capture_job is None


# ---------------------------------------------------------------- interference during the capture

def test_user_reenabling_the_metronome_wins_and_taints_the_take(rs):
    rig = make_rig(rs)
    rig.start(start_beat=0.0, end_beat=8.0)
    rig.tick()
    rig.song.metronome = True          # the user clicks the metronome
    rig.song.tracks[1].arm = True      # and re-arms the guitar
    job = rig.run_out()
    assert job.state == "done" and job.tainted
    assert rig.song.metronome is True and rig.song.tracks[1].arm is True
    skipped = {s["field"] for s in job.restore["skipped"]}
    assert {"metronome", "arm:1:Guitar"} <= skipped
    assert rig.song.loop is True and job.restore["rollback_complete"] is True
    assert "metronome_reenabled" in {w["code"] for w in job.warnings}


def test_user_stopping_playback_marks_the_take_partial(rs):
    rig = make_rig(rs)
    rig.start(start_beat=0.0, end_beat=16.0)
    for _ in range(10):
        rig.tick()
    rig.song.stop_playing()
    job = rig.run_out()
    assert job.state == "aborted" and job.error["code"] == "stopped_early" and job.partial
    assert job.file["path"] and job.file["sample_length"] < 8 * SR
    assert job.restore["rollback_complete"] and len(rig.song.tracks) == 3 and rig.song.tracks[1].arm


def test_record_button_pressed_during_capture_aborts(rs):
    rig = make_rig(rs)
    rig.start(start_beat=0.0, end_beat=16.0)
    rig.tick()
    object.__setattr__(rig.song, "record_mode", True)
    job = rig.run_out()
    assert job.state == "aborted" and job.error["code"] == "user_started_recording"
    assert rig.song.is_playing is False and len(rig.song.tracks) == 3


def test_deleting_the_capture_track_aborts_and_restores_the_rest(rs):
    rig = make_rig(rs)
    before = state_of(rig.song)
    rig.start(start_beat=0.0, end_beat=16.0)
    rig.song.delete_track(3)  # moves the selection, which the capture cannot tell from a click
    job = rig.run_out()
    assert job.state == "aborted" and job.error["code"] == "capture_track_deleted"
    after = state_of(rig.song)
    changed = {k for k in before if before[k] != after[k]}
    assert changed == {"selected_track", "implicit_arms"}  # Auto-Arm follows the moved selection
    assert {"field": "selected_track", "reason": "changed during the capture"} in job.restore["skipped"]
    assert job.restore["rollback_complete"] is True


def test_moving_the_playhead_aborts(rs):
    rig = make_rig(rs)
    rig.start(start_beat=0.0, end_beat=16.0)
    rig.tick()
    object.__setattr__(rig.song, "current_song_time", 40.0)
    job = rig.run_out()
    assert job.error["code"] == "playhead_moved"
    assert any(s["field"] == "current_song_time" for s in job.restore["skipped"])


def test_recording_that_never_starts_is_aborted(rs):
    rig = make_rig(rs)
    rig.song.dead_fire = True
    started, error = rig.start(start_beat=0.0, end_beat=8.0)
    assert error is None and started["state"] == "armed"
    job = rig.run_out()
    assert job.state == "aborted" and job.error["code"] == "recording_not_started"
    assert job.restore["rollback_complete"] and len(rig.song.tracks) == 3


def test_a_stalled_transport_is_aborted(rs):
    rig = make_rig(rs)
    rig.start(start_beat=0.0, end_beat=16.0)
    rig.song.frozen = True
    job = rig.run_out()
    assert job.error["code"] == "transport_stalled" and job.restore["rollback_complete"]


def test_disconnect_tears_down_synchronously(rs):
    rig = make_rig(rs)
    before = state_of(rig.song)
    rig.start(start_beat=0.0, end_beat=16.0)
    rig.tick()
    rig.inst._capture_disconnect()
    job = rig.inst._capture_job
    assert job.state == "aborted" and job.error["code"] == "disconnected"
    assert job.status()["restore"]["unverified"] is True
    after = state_of(rig.song)
    assert after == before, {k: (before[k], after[k]) for k in before if before[k] != after[k]}


def test_a_track_that_stays_auto_armed_is_reported(rs):
    rig = make_rig(rs)
    rig.song.pinned_implicit = [rig.song.tracks[0]]
    rig.song.update_auto_arm()
    rig.start(start_beat=0.0, end_beat=4.0)
    job = rig.run_out()
    assert job.state == "done"
    assert "Drums" in next(w["message"] for w in job.warnings if w["code"] == "implicit_arm_kept")


def test_cpu_peaks_are_reported(rs):
    rig = make_rig(rs, app=types.SimpleNamespace(average_process_usage=0.5, peak_process_usage=0.97))
    rig.start(start_beat=0.0, end_beat=4.0)
    job = rig.run_out()
    assert job.cpu == {"average_max": 0.5, "peak_max": 0.97}
    assert "possible_dropouts" in {w["code"] for w in job.warnings}


# ---------------------------------------------------------------- cancel

def test_cancel_stops_and_restores_and_is_idempotent(rs):
    rig = make_rig(rs)
    before = state_of(rig.song)
    started, _ = rig.start(start_beat=0.0, end_beat=16.0)
    for _ in range(5):
        rig.tick()
    operation = rig.command("cancel_capture", job_id=started["job_id"])
    assert isinstance(operation, rs.DeferredOperation) and operation.exclusive is False
    result, error = rig.settle(operation)
    assert error is None and result["cancelled"] is True and result["state"] == "cancelled"
    assert result["error"]["code"] == "cancelled" and result["partial"] is True
    after = state_of(rig.song)
    assert after == before, {k: (before[k], after[k]) for k in before if before[k] != after[k]}
    again = rig.command("cancel_capture")
    assert again["status"] == "success" and again["result"]["cancelled"] is False
    assert again["result"]["state"] == "cancelled"


def test_cancel_settles_a_playhead_that_runs_past_the_stop(rs):
    # Live 12.2.2 (30/11/2026): after a cancel the restored playhead read 16.0427 instead of 16.0, two
    # 512-sample buffers later, inside the 0.05-beat tolerance; the verify pass must put it back exactly.
    rig = make_rig(rs)
    song = rig.song
    before = state_of(song)
    rig.start(start_beat=0.0, end_beat=16.0)
    for _ in range(5):
        rig.tick()
    drift = {"left": 1}

    def veto(owner, name, value):
        if owner is song and name == "current_song_time" and ("stop_playing",) in song.log and drift["left"]:
            drift["left"] -= 1
            object.__setattr__(song, "current_song_time", value + 1024 / 48000.0 * song.tempo / 60.0)
            return True
        return False

    song.veto = veto
    result, error = rig.settle(rig.command("cancel_capture"))
    assert error is None and result["state"] == "cancelled" and drift["left"] == 0
    assert result["restore"]["rollback_complete"] is True
    assert song.current_song_time == before["current_song_time"]
    assert state_of(song) == before


@pytest.mark.parametrize("parked", [16.0, 30.0])
def test_restore_waits_for_the_playhead_to_rest_after_the_stop(rs, parked):
    # Live 12.2.2 (30/11/2026): is_playing turns False at once but the audio engine moves the playhead a few
    # buffers more. A 0-16 capture with the cursor parked at 16.0 skipped the restore ("close enough") and the
    # cursor then rested at 16.0853; restoring before the playhead rests would be undone the same way.
    rig = make_rig(rs)
    song = rig.song
    object.__setattr__(song, "current_song_time", parked)
    before = state_of(song)
    stop, tick = song.stop_playing, song.tick
    coast = {"ticks": 0}

    def coasting_stop():
        stop()
        coast["ticks"] = 4

    def coasting_tick(seconds):
        tick(seconds)
        if coast["ticks"]:
            coast["ticks"] -= 1
            object.__setattr__(song, "current_song_time", song.current_song_time + 0.03)

    object.__setattr__(song, "stop_playing", coasting_stop)
    object.__setattr__(song, "tick", coasting_tick)
    rig.start(start_beat=0.0, end_beat=16.0)
    job = rig.run_out()
    assert job.state == "done", job.error
    for _ in range(6):
        rig.tick()  # anything still coasting would show now
    assert job.restore["rollback_complete"] is True, job.restore
    assert song.current_song_time == parked
    assert state_of(song) == before


def test_cancel_during_count_in(rs):
    rig = make_rig(rs)
    rig.song.count_in_duration = 3  # four bars
    started, _ = rig.start(start_beat=0.0, end_beat=8.0)
    assert started["state"] == "counting_in"
    result, _ = rig.settle(rig.command("cancel_capture"))
    assert result["state"] == "cancelled" and result["file"] is None
    assert rig.song.is_playing is False and len(rig.song.tracks) == 3


def test_cancel_without_a_capture_or_with_a_wrong_id(rs):
    rig = make_rig(rs)
    assert rig.command("cancel_capture")["result"] == {"state": "idle", "active": False, "cancelled": False}
    assert rig.command("get_capture_status")["result"] == {"state": "idle", "active": False}
    rig.start(start_beat=0.0, end_beat=4.0)
    response = rig.command("cancel_capture", job_id="0" * 32)
    assert response["error"]["code"] == "unknown_job"
    assert rig.inst._capture_job.active


def test_a_failed_start_request_cancels_the_capture(rs):
    rig = make_rig(rs)
    rig.song.count_in_duration = 3
    operation = rig.command("start_capture", start_beat=0.0, end_beat=8.0)
    rig.tick()
    operation.close(failed=True)  # deadline passed or the client went away
    job = rig.run_out()
    assert job.state == "cancelled" and len(rig.song.tracks) == 3 and rig.song.undo_depth == 0


# ---------------------------------------------------------------- concurrent writes

def test_writes_are_refused_while_capturing_but_reads_and_cancel_pass(rs):
    rig = make_rig(rs)
    rig.start(start_beat=0.0, end_beat=8.0)
    rig.tick()
    song = rig.song
    for command, params in (("set_tempo", {"tempo": 90}), ("start_playback", {}),
                            ("batch_commands", {"commands": [{"type": "set_tempo", "params": {"tempo": 90}}]}),
                            ("undo", {}), ("start_capture", {"start_beat": 0.0, "end_beat": 4.0}),
                            ("edit_structure", {"action": "create_track"})):
        response = rig.command(command, **params)
        assert response["status"] == "error" and response["error"]["code"] == "capture_in_progress", command
    assert song.tempo == 120.0 and len(song.tracks) == 4
    assert rig.command("get_transport")["status"] == "success"
    assert rig.command("get_capture_status")["result"]["state"] == "recording"
    rig.run_out()
    operation = rig.command("set_tempo", tempo=90)
    rig.settle(operation)
    assert song.tempo == 90


# ---------------------------------------------------------------- plan B: Session Record

def test_session_record_fallback_records_only_the_capture_track(rs):
    rig = make_rig(rs)
    song = rig.song
    before = state_of(song)
    started, error = rig.start(start_beat=0.0, end_beat=8.0, method="session_record")
    assert error is None and started["method"] == "session_record"
    assert ("trigger_session_record", 8.0) in song.log
    job = rig.run_out()
    assert job.state == "done" and job.file["sample_length"] == 4 * SR
    assert [s.clip for t in song.tracks for s in t.clip_slots] == [None] * 6
    after = state_of(song)
    assert after == before, {k: (before[k], after[k]) for k in before if before[k] != after[k]}


def test_session_record_fallback_refuses_with_an_auto_armed_track(rs):
    rig = make_rig(rs)
    rig.song.pinned_implicit = [rig.song.tracks[0]]
    rig.song.update_auto_arm()
    before = state_of(rig.song)
    result, error = rig.start(start_beat=0.0, end_beat=8.0, method="session_record")
    assert error.code == "other_tracks_armed" and "Drums" in str(error)
    assert error.details["rollback_complete"] is True
    assert state_of(rig.song) == before and not any(e[0] == "trigger_session_record" for e in rig.song.log)
