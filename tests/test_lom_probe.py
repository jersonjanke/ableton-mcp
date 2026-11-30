"""lom_probe / lom_check_apis: read-only Live Object Model introspection.

The fake LOM below logs every property read and every method call. Methods
also raise, so any accidental call fails loudly even where a probe catches
getter errors. The version getters are the only calls the probe may make.
"""

import json
import sys
import types

import pytest

from tests.test_remote_script_bridge import (_load_script_module, make_instance,
                                             start_request, finish_request)


def method(name, doc=None):
    def call(self, *args, **kwargs):
        self._log.append(("call", name))
        raise AssertionError("LOM method called: " + name)
    call.__name__ = name
    call.__doc__ = doc if doc is not None else "%s( (Fake)arg1) -> None : fake method" % name
    return call


def prop(name, value, doc=None):
    def read(self):
        self._log.append(("read", name))
        if isinstance(value, BaseException):
            raise value
        return value(self) if callable(value) else value
    return property(read, doc=doc)


# Fake text in the multi-line shape of a Boost.Python docstring.
FIRE_DOC = """
fire( (ClipSlot)arg1 [, (float)fake_length=None]) -> None :
    Fake docstring for tests.

    C++ signature :
        void fire(TFake)"""


class Quantization(int):
    """Live enums are int subclasses."""
    def __str__(self):
        return "q_bar"


class LomObject(object):
    def __init__(self, log, **state):
        self._log = log
        self._state = state


class PluginDevice(LomObject):
    name = prop("name", "Pro-Q 3")
    class_name = prop("class_name", "PluginDevice")
    can_have_chains = prop("can_have_chains", False)
    presets = prop("presets", ("Init", "Warm"))
    selected_preset_index = prop("selected_preset_index", 0)
    store_chosen_bank = method("store_chosen_bank")


class Utility(LomObject):
    name = prop("name", "Utility")
    can_have_chains = prop("can_have_chains", False)
    delete = method("delete")


class Chain(LomObject):
    devices = prop("devices", lambda self: tuple(self._state["devices"]))


class RackDevice(LomObject):
    name = prop("name", "Instrument Rack")
    can_have_chains = prop("can_have_chains", True)
    chains = prop("chains", lambda self: tuple(self._state["chains"]))
    insert_chain = method("insert_chain")
    copy_pad = method("copy_pad")


class Clip(LomObject):
    name = prop("name", "Verse")
    file_path = prop("file_path", RuntimeError("MIDI clips have no file"))
    sample_length = prop("sample_length", RuntimeError("MIDI clips have no sample"))
    is_recording = prop("is_recording", False)
    automation_envelope = method("automation_envelope")
    clear_envelope = method("clear_envelope")
    fire = method("fire")


class ClipSlot(LomObject):
    has_clip = prop("has_clip", lambda self: self._state.get("clip") is not None)
    clip = prop("clip", lambda self: self._state.get("clip"))
    is_recording = prop("is_recording", False)
    create_audio_clip = method("create_audio_clip")
    fire = method("fire", FIRE_DOC)


class RoutingType(LomObject):
    display_name = prop("display_name", lambda self: self._state["name"])


class TrackView(LomObject):
    device_insert_mode = prop("device_insert_mode", 0)
    select_instrument = method("select_instrument")


class Track(LomObject):
    View = TrackView
    name = prop("name", lambda self: self._state["name"])
    devices = prop("devices", lambda self: tuple(self._state.get("devices", ())))
    clip_slots = prop("clip_slots", lambda self: tuple(self._state.get("slots", ())))
    arrangement_clips = prop("arrangement_clips", lambda self: tuple(self._state.get("arrangement", ())))
    view = prop("view", lambda self: TrackView(self._log))
    arm = prop("arm", RuntimeError("Master and Return Tracks have no 'Arm' state!"))
    has_audio_input = prop("has_audio_input", lambda self: self._state.get("audio", False))
    is_foldable = prop("is_foldable", lambda self: self._state.get("group", False))
    available_input_routing_types = prop("available_input_routing_types",
                                         lambda self: tuple(self._state.get("inputs", ())))
    take_lanes = prop("take_lanes", ())
    delete_device = method("delete_device")
    create_midi_clip = method("create_midi_clip")


class SongView(LomObject):
    selected_track = prop("selected_track", None)
    select_device = method("select_device")


class Song(LomObject):
    View = SongView
    TEMPO_MAX = 999
    tempo = prop("tempo", 120.0)
    is_playing = prop("is_playing", False)
    meter = prop("meter", float("nan"))
    file_path = prop("file_path", "x" * 1000)
    clip_trigger_quantization = prop("clip_trigger_quantization", Quantization(4))
    broken = prop("broken", RuntimeError("getter failure"))
    can_undo = prop("can_undo", True)
    start_time = prop("start_time", 0.0)
    back_to_arranger = prop("back_to_arranger", False)
    record_mode = prop("record_mode", False, doc="Fake: get/set the record mode.")
    add_tempo_listener = method("add_tempo_listener")
    tracks = prop("tracks", lambda self: tuple(self._state["tracks"]))
    return_tracks = prop("return_tracks", lambda self: tuple(self._state.get("returns", ())))
    master_track = prop("master_track", lambda self: self._state["master"])
    view = prop("view", lambda self: SongView(self._log))
    move_device = method("move_device")
    capture_midi = method("capture_midi")
    tap_tempo = method("tap_tempo")
    undo = method("undo")
    redo = method("redo")
    start_playing = method("start_playing")
    begin_undo_step = method("begin_undo_step")
    end_undo_step = method("end_undo_step")


class AppView(LomObject):
    """dir() advertises a dynamic name that only __getattr__ could produce."""
    show_view = method("show_view")
    focused_document_view = prop("focused_document_view", "Session")

    def __dir__(self):
        return list(object.__dir__(self)) + ["ghost"]

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        self._log.append(("getattr", name))
        raise AssertionError("dynamic lookup used: " + name)


class Browser(LomObject):
    colors = prop("colors", ())
    preview_item = method("preview_item")
    stop_preview = method("stop_preview")
    load_item = method("load_item")


class Application(LomObject):
    view = prop("view", lambda self: AppView(self._log))
    browser = prop("browser", lambda self: Browser(self._log))
    open_dialog_count = prop("open_dialog_count", 0)
    press_current_dialog_button = method("press_current_dialog_button")

    # The probe is allowed to call these read-only version getters.
    def get_major_version(self):
        return 12

    def get_minor_version(self):
        return 2

    def get_bugfix_version(self):
        return 2


def build(plugin=True, clip=True, audio=True):
    log = []
    devices = [Utility(log)]
    if plugin:
        devices = [RackDevice(log, chains=[Chain(log, devices=[PluginDevice(log)])])] + devices
    slots = [ClipSlot(log), ClipSlot(log, clip=Clip(log) if clip else None)]
    tracks = [Track(log, name="Drums", slots=slots), Track(log, name="Keys", devices=devices)]
    if audio:
        inputs = [RoutingType(log, name=name) for name in ("Ext. In", "Resampling", "1-Drums")]
        tracks.append(Track(log, name="Print", audio=True, inputs=inputs))
    master = Track(log, name="Main")
    song = Song(log, tracks=tracks, master=master)
    rs = _load_script_module()
    inst = make_instance(rs, application=Application(log))
    inst._song = song
    return rs, inst, log


def run(rs, op):
    for _ in range(rs.LOM_MAX_TICKS + 5):
        result = op.poll()
        if result is not rs._WAIT_FOR_TICK:
            op.close()
            return result
    raise AssertionError("operation never finished")


def calls(log):
    return [entry for entry in log if entry[0] != "read"]


def reads(log):
    return set(name for kind, name in log if kind == "read")


# ------------------------------------------------------------------ path parser

@pytest.mark.parametrize("path,root,segments", [
    ("song", "song", []),
    ("application", "application", []),
    ("song.view", "song", [("attribute", "view")]),
    ("song.master_track", "song", [("attribute", "master_track")]),
    ("song.return_tracks[0]", "song", [("attribute", "return_tracks"), ("index", 0)]),
    ("song.tracks[0].devices[12]", "song",
     [("attribute", "tracks"), ("index", 0), ("attribute", "devices"), ("index", 12)]),
    ("application.browser", "application", [("attribute", "browser")]),
])
def test_valid_paths_parse_without_evaluation(path, root, segments):
    rs = _load_script_module()
    assert rs.parse_lom_path(path) == (root, segments)
    assert rs.format_lom_path(root, segments) == path


@pytest.mark.parametrize("path", [
    "", "s" * 300, None, 5, ["song"], "Song", "songs", "live.song", "os.system", "__import__",
    "song..tracks", "song.", "song.tracks[-1]", "song.tracks[0", "song.tracks[0]()",
    "song tracks", "song.tracks[1e3]", "song;import os", "song.tracks['0']", "song.tracks[0x1]",
    "song.tracks[0].devices[1]+1", "song.tracks[1234567]", ".song", "song.ä",
])
def test_invalid_paths_are_refused(path):
    rs = _load_script_module()
    with pytest.raises(ValueError):
        rs.parse_lom_path(path)


@pytest.mark.parametrize("path", ["song._live_ptr", "song.__class__", "song.tracks[0].__dict__",
                                  "application._browser", "_song"])
def test_private_names_are_refused(path):
    rs = _load_script_module()
    with pytest.raises(ValueError):
        rs.parse_lom_path(path)
    rs, inst, log = build()
    with pytest.raises(ValueError):
        inst._cmd_lom_probe({"path": path})
    assert calls(log) == []


def test_too_many_segments_refused():
    rs = _load_script_module()
    with pytest.raises(ValueError, match="segments"):
        rs.parse_lom_path("song" + ".view" * 30)


# ------------------------------------------------------------------ lom_probe

def test_probe_lists_public_names_without_reading_or_calling():
    rs, inst, log = build()
    result = inst._cmd_lom_probe({"path": "song"})
    assert {"move_device", "undo", "redo", "tap_tempo", "capture_midi", "start_playing"} <= set(result["callable"])
    assert {"tempo", "tracks", "view", "broken", "TEMPO_MAX"} <= set(result["non_callable"])
    assert result["nested_types"] == ["View"]
    names = result["callable"] + result["non_callable"] + result["nested_types"] + result["unresolved"]
    assert not any(name.startswith("_") for name in names)
    assert result["total_public_names"] == result["names_listed"] == len(names)
    assert result["names_truncated"] is False and result["include_values"] is False
    assert result["object"]["class"].endswith("Song") and result["object"]["mro"][-1] == "object"
    assert result["live_version"] == {"major": 12, "minor": 2, "bugfix": 2, "text": "12.2.2"}
    assert log == []  # no getter ran, no method was called
    json.dumps(result, allow_nan=False)


def test_probe_walks_nested_paths_reading_only_the_path():
    rs, inst, log = build()
    result = inst._cmd_lom_probe({"path": "song.tracks[1].devices[0].chains[0].devices[0]"})
    assert result["path"] == "song.tracks[1].devices[0].chains[0].devices[0]"
    assert result["object"]["class"].endswith("PluginDevice")
    assert {"presets", "selected_preset_index"} <= set(result["non_callable"])
    assert "store_chosen_bank" in result["callable"]
    assert calls(log) == []
    assert reads(log) == {"tracks", "devices", "chains"}


@pytest.mark.parametrize("root", ["song.view", "song.master_track", "application", "application.view",
                                  "application.browser", "song.tracks[0].clip_slots[1].clip"])
def test_probe_documented_roots(root):
    rs, inst, log = build()
    result = inst._cmd_lom_probe({"path": root})
    assert result["path"] == root and result["callable"] is not None
    assert calls(log) == []


def test_probe_of_a_sequence_reports_its_length():
    rs, inst, log = build()
    result = inst._cmd_lom_probe({"path": "song.tracks"})
    assert result["sequence_length"] == 3 and "index" in result["callable"]


def test_dynamic_names_are_unresolved_and_never_looked_up():
    rs, inst, log = build()
    result = run(rs, inst._cmd_lom_probe({"path": "application.view", "include_values": True}))
    assert "ghost" in result["unresolved"] and "show_view" in result["callable"]
    assert "ghost" not in result["values"] and "ghost" not in result["errors"]
    assert result["values"]["focused_document_view"] == "Session"
    assert ("getattr", "ghost") not in log and calls(log) == []


@pytest.mark.parametrize("path,error,match", [
    ("song.start_playing", ValueError, "never calls methods"),
    ("song.tracks[0].delete_device", ValueError, "never calls methods"),
    ("song.View", ValueError, "class"),
    ("song.missing", ValueError, "no public attribute"),
    ("song.tempo", ValueError, "plain float"),
    ("song.tracks[5]", IndexError, "out of range"),
    ("song.view[0]", ValueError, "not a sequence"),
    ("song.view.selected_track", ValueError, "None"),
    ("song.broken", ValueError, "getter failure"),
])
def test_probe_path_errors_never_call_methods(path, error, match):
    rs, inst, log = build()
    with pytest.raises(error, match=match):
        inst._cmd_lom_probe({"path": path})
    assert calls(log) == []


def test_include_values_reads_properties_only_and_survives_failing_getters():
    rs, inst, log = build()
    op = inst._cmd_lom_probe({"path": "song", "include_values": True})
    assert isinstance(op, rs.DeferredOperation)
    result = run(rs, op)
    values = result["values"]
    assert values["tempo"] == 120.0 and values["is_playing"] is False and values["TEMPO_MAX"] == 999
    assert values["clip_trigger_quantization"] == 4
    assert result["enums"]["clip_trigger_quantization"]["label"] == "q_bar"
    assert values["meter"] is None and result["non_finite"]["meter"] == "nan"
    assert len(values["file_path"]) == rs.LOM_STRING_LIMIT and result["truncated_strings"] == ["file_path"]
    assert result["lengths"] == {"tracks": 3, "return_tracks": 0}
    assert result["objects"]["view"].endswith("SongView") and result["objects"]["master_track"].endswith("Track")
    assert result["errors"]["broken"] == "RuntimeError: getter failure"
    assert result["values_complete"] is True and result["values_reason"] is None
    assert result["values_read"] == len(result["non_callable"])
    # Docstrings of every callable, read from the function objects only.
    assert result["docs_read"] == len(result["callable"]) and result["docs_skipped"] == 0
    assert result["docs"]["move_device"] == "move_device( (Fake)arg1) -> None : fake method"
    assert set(result["docs"]) == set(result["callable"])
    assert calls(log) == []
    json.dumps(result, allow_nan=False)


def test_probe_docstrings_are_collapsed_truncated_and_budgeted(monkeypatch):
    rs, inst, log = build()
    result = run(rs, inst._cmd_lom_probe({"path": "song.tracks[0].clip_slots[0]", "include_values": True,
                                          "doc_chars": 40}))
    assert result["docs"]["fire"] == "fire( (ClipSlot)arg1 [, (float)fake_leng..."
    result = run(rs, inst._cmd_lom_probe({"path": "song", "include_values": True, "doc_chars": 0}))
    assert result["docs"] == {}
    # A tiny budget keeps the first real method and skips the rest, listeners last.
    monkeypatch.setattr(rs, "LOM_DOC_BUDGET", 1)
    result = run(rs, inst._cmd_lom_probe({"path": "song", "include_values": True}))
    assert list(result["docs"]) == ["begin_undo_step"]
    assert result["docs_skipped"] == len(result["callable"]) - 1
    assert "add_tempo_listener" in result["callable"] and calls(log) == []


@pytest.mark.parametrize("doc_chars", [-1, 1001, True, "300", 1.5])
def test_doc_chars_fail_closed(doc_chars):
    rs, inst, log = build()
    with pytest.raises(ValueError):
        inst._cmd_lom_probe({"include_values": True, "doc_chars": doc_chars})
    with pytest.raises(ValueError):
        inst._cmd_lom_check_apis({"doc_chars": doc_chars})
    assert log == []


def test_failing_track_getters_are_reported_per_attribute():
    rs, inst, log = build()
    result = run(rs, inst._cmd_lom_probe({"path": "song.tracks[0]", "include_values": True}))
    assert result["errors"]["arm"].startswith("RuntimeError")
    assert result["values"]["name"] == "Drums" and result["lengths"]["clip_slots"] == 2
    assert calls(log) == []


def test_max_items_bounds_names_and_reads():
    rs, inst, log = build()
    result = run(rs, inst._cmd_lom_probe({"path": "song", "include_values": True, "max_items": 3}))
    assert result["names_listed"] == 3 and result["names_truncated"] is True
    assert result["total_public_names"] > 3 and result["values_read"] <= 3


@pytest.mark.parametrize("params", [
    {"max_items": 0}, {"max_items": 2001}, {"max_items": True}, {"max_items": "5"}, {"max_items": -1},
    {"include_values": "true"}, {"include_values": 1}, {"max_ms": 5}, {"max_ms": float("nan")},
    {"path": "song", "eval": "1"},
])
def test_probe_parameters_fail_closed(params):
    rs, inst, log = build()
    with pytest.raises(ValueError):
        inst._cmd_lom_probe(params)
    assert log == []


def test_value_reads_yield_between_ticks(monkeypatch):
    rs, inst, log = build()
    clock = {"now": 0.0}

    def tick():
        clock["now"] += .004
        return clock["now"]
    monkeypatch.setattr(rs, "_command_clock", tick)
    op = inst._cmd_lom_probe({"path": "song", "include_values": True})
    assert op.poll() is rs._WAIT_FOR_TICK
    result = run(rs, op)
    assert result["values_complete"] is True and op.ticks > 2


def test_value_reads_stop_at_time_limit(monkeypatch):
    rs, inst, log = build()
    monkeypatch.setattr(rs, "_command_clock", lambda: 1.0)
    op = inst._cmd_lom_probe({"path": "song", "include_values": True, "max_ms": 10})
    monkeypatch.setattr(rs, "_command_clock", lambda: 2.0)
    result = op.poll()
    assert result["values_complete"] is False and result["values_reason"] == "time_limit"


# ------------------------------------------------------------------ lom_check_apis

def check(result, api):
    return next(entry for entry in result["checks"] if entry["api"] == api)


def test_check_apis_answers_from_static_lookup_only():
    rs, inst, log = build()
    result = run(rs, inst._cmd_lom_check_apis({}))
    assert result["live_version"]["text"] == "12.2.2" and result["live_module"] is False
    for api, kind in [("Song.move_device", "callable"), ("Song.undo", "callable"),
                      ("Song.can_undo", "property"), ("Track.delete_device", "callable"),
                      ("Track.take_lanes", "property"), ("PluginDevice.presets", "property"),
                      ("PluginDevice.selected_preset_index", "property"), ("Browser.colors", "property"),
                      ("Browser.preview_item", "callable"), ("Clip.automation_envelope", "callable"),
                      ("Clip.file_path", "property"), ("Application.View.show_view", "callable"),
                      ("Track.View.device_insert_mode", "property"), ("RackDevice.insert_chain", "callable")]:
        entry = check(result, api)
        assert entry["exists"] is True and entry["kind"] == kind, api
        assert entry["on_instance"] is True and entry["on_class"] is None
    for api in ("Song.is_modified", "Track.insert_device", "Track.create_audio_clip", "Browser.hotswap_target"):
        assert check(result, api)["exists"] is False and api in result["summary"]["missing"]
    plugin = check(result, "PluginDevice.presets")
    assert plugin["object_path"] == "song.tracks[1].devices[0].chains[0].devices[0]"
    assert check(result, "Clip.automation_envelope")["object_path"] == "song.tracks[0].clip_slots[1].clip"
    assert result["objects"]["RackDevice"]["path"] == "song.tracks[1].devices[0]"
    assert result["scan"]["truncated"] is False
    assert calls(log) == []
    checked = set(attribute for owner, attribute, note in rs.LOM_API_CHECKS)
    # Checked attributes are never read; routing names are the one deliberate read.
    assert not reads(log) & (checked - {"available_input_routing_types"})
    json.dumps(result, allow_nan=False)


def test_capture_apis_report_docstrings_and_resampling_input():
    rs, inst, log = build()
    result = run(rs, inst._cmd_lom_check_apis({}))
    fire = check(result, "ClipSlot.fire")
    assert fire["exists"] is True and fire["kind"] == "callable"
    assert fire["object_path"] == "song.tracks[0].clip_slots[0]"
    assert fire["doc"].startswith("fire( (ClipSlot)arg1 [, (float)fake_length=None]) -> None : Fake docstring")
    assert len(fire["doc"]) <= rs.LOM_DOC_DEFAULT_CHARS + 3 and "\n" not in fire["doc"]
    assert check(result, "Song.record_mode")["doc"] == "Fake: get/set the record mode."
    for api in ("Song.start_time", "Song.back_to_arranger", "Song.record_mode", "Clip.file_path",
                "Clip.sample_length", "Clip.is_recording", "ClipSlot.is_recording",
                "Track.available_input_routing_types"):
        assert check(result, api)["exists"] is True and check(result, api)["kind"] == "property", api
    assert check(result, "Song.count_in_duration")["exists"] is False
    assert "doc" not in check(result, "Song.count_in_duration")
    assert result["input_routing"] == {"track_path": "song.tracks[2]", "count": 3,
                                       "names": ["Ext. In", "Resampling", "1-Drums"],
                                       "names_truncated": False, "has_resampling": True}
    assert not reads(log) & {"start_time", "back_to_arranger", "record_mode", "sample_length",
                             "is_recording", "file_path"}
    assert ("call", "fire") not in log and calls(log) == []
    json.dumps(result, allow_nan=False)


def test_input_routing_skips_groups_and_reports_missing_resampling():
    rs, inst, log = build(audio=False)
    result = run(rs, inst._cmd_lom_check_apis({"doc_chars": 0}))
    assert result["input_routing"]["reason"] == "no_audio_track"
    assert result["input_routing"]["has_resampling"] is None
    assert "doc" not in check(result, "ClipSlot.fire")

    class BrokenRoute(RoutingType):
        display_name = prop("display_name", RuntimeError("route vanished"))
    tracks = inst._song._state["tracks"]
    tracks.append(Track(log, name="Bus", audio=True, group=True, inputs=[RoutingType(log, name="Resampling")]))
    tracks.append(Track(log, name="Vox", audio=True, inputs=[RoutingType(log, name="Ext. In")]))
    routing = run(rs, inst._cmd_lom_check_apis({}))["input_routing"]
    assert routing["track_path"] == "song.tracks[3]" and routing["has_resampling"] is False
    tracks[3]._state["inputs"].append(BrokenRoute(log, name="x"))
    routing = run(rs, inst._cmd_lom_check_apis({}))["input_routing"]
    assert routing["has_resampling"] is None and routing["name_errors"] == ["RuntimeError: route vanished"]
    assert calls(log) == []


def test_plan_section_five_is_covered():
    rs = _load_script_module()
    required = {"Song.move_device", "Track.delete_device", "Track.create_midi_clip", "Track.take_lanes",
                "PluginDevice.presets", "PluginDevice.selected_preset_index", "Browser.colors",
                "Browser.preview_item", "Clip.automation_envelope", "Song.capture_midi", "Song.tap_tempo",
                "Song.undo", "Song.redo", "Track.insert_device", "Song.is_modified",
                "Track.create_audio_clip", "Clip.file_path", "Song.re_enable_automation",
                "Application.View.show_view",
                # Capture design (plan 1.1).
                "ClipSlot.fire", "Song.start_time", "Song.back_to_arranger", "Song.record_mode",
                "Song.count_in_duration", "Clip.sample_length", "Clip.is_recording",
                "ClipSlot.is_recording", "Track.available_input_routing_types"}
    assert required <= set(owner + "." + attribute for owner, attribute, note in rs.LOM_API_CHECKS)


def test_missing_objects_are_reported_as_unknown():
    rs, inst, log = build(plugin=False, clip=False)
    result = run(rs, inst._cmd_lom_check_apis({}))
    entry = check(result, "PluginDevice.presets")
    assert entry["exists"] is None and entry["reason"] == "no_object" and entry["object_path"] is None
    assert "Clip.automation_envelope" in result["summary"]["unknown"]
    assert result["objects"]["PluginDevice"] == {"path": None, "reason": "no_object"}
    assert result["objects"]["ClipSlot"]["path"] == "song.tracks[0].clip_slots[0]"
    assert calls(log) == []


def fake_live_module():
    live = types.ModuleType("Live")
    for module_name, classes in {"Song": {"Song": Song}, "Track": {"Track": Track},
                                 "PluginDevice": {"PluginDevice": PluginDevice},
                                 "Clip": {"Clip": Clip}, "Application": {"Application": Application}}.items():
        setattr(live, module_name, types.SimpleNamespace(**classes))
    return live


def test_class_checks_use_the_live_module_when_importable(monkeypatch):
    monkeypatch.setitem(sys.modules, "Live", fake_live_module())
    rs, inst, log = build(plugin=False, clip=False)
    result = run(rs, inst._cmd_lom_check_apis({}))
    assert result["live_module"] is True
    assert result["live_classes"]["PluginDevice"] is True and result["live_classes"]["Browser"] is False
    assert result["live_classes"]["Song.View"] is True and result["live_classes"]["Application.View"] is False
    presets = check(result, "PluginDevice.presets")
    assert presets["exists"] is True and presets["on_class"] is True and presets["on_instance"] is None
    modified = check(result, "Song.is_modified")
    assert modified["exists"] is False and modified["on_instance"] is False and modified["on_class"] is False
    assert check(result, "Song.View.select_device")["on_class"] is True
    assert check(result, "Browser.colors")["on_class"] is None
    assert calls(log) == []


def test_live_class_matching_finds_plugins_by_isinstance(monkeypatch):
    class Vst3Wrapper(PluginDevice):
        pass
    monkeypatch.setitem(sys.modules, "Live", fake_live_module())
    rs, inst, log = build(plugin=False)
    inst._song._state["tracks"][1]._state["devices"] = [Vst3Wrapper(log)]
    result = run(rs, inst._cmd_lom_check_apis({}))
    assert result["objects"]["PluginDevice"]["path"] == "song.tracks[1].devices[0]"


def test_extra_checks_are_validated_and_deduplicated():
    rs, inst, log = build()
    result = run(rs, inst._cmd_lom_check_apis({"extra_checks": ["Song.View.select_device", "Track.mute_x",
                                                               "Song.tempo", "Song.tempo"]}))
    apis = [entry["api"] for entry in result["checks"]]
    assert apis.count("Song.View.select_device") == 1 and apis.count("Song.tempo") == 1
    assert check(result, "Track.mute_x")["exists"] is False
    assert check(result, "Song.tempo")["kind"] == "property"
    assert ("read", "tempo") not in log and calls(log) == []


@pytest.mark.parametrize("params", [
    {"extra_checks": ["Foo.bar"]}, {"extra_checks": ["Song._private"]}, {"extra_checks": ["Song"]},
    {"extra_checks": [5]}, {"extra_checks": "Song.undo"}, {"extra_checks": ["Song.undo"] * 65},
    {"extra_checks": ["Song.__class__"]}, {"max_nodes": 0}, {"max_nodes": 9000}, {"max_nodes": True},
    {"max_ms": 0}, {"unexpected": 1},
])
def test_check_apis_parameters_fail_closed(params):
    rs, inst, log = build()
    with pytest.raises(ValueError):
        inst._cmd_lom_check_apis(params)


def test_scan_is_bounded_by_nodes_and_time(monkeypatch):
    rs, inst, log = build()
    result = run(rs, inst._cmd_lom_check_apis({"max_nodes": 1}))
    assert result["scan"] == dict(result["scan"], visited=1, truncated=True, reason="node_limit")
    assert check(result, "PluginDevice.presets")["exists"] is None
    monkeypatch.setattr(rs, "_command_clock", lambda: 1.0)
    op = inst._cmd_lom_check_apis({"max_ms": 10})
    monkeypatch.setattr(rs, "_command_clock", lambda: 2.0)
    result = op.poll()
    assert result["scan"]["reason"] == "time_limit" and result["scan"]["visited"] == 0


def test_scan_survives_failing_host_reads():
    rs, inst, log = build()

    class BrokenTrack(Track):
        devices = prop("devices", RuntimeError("track was deleted"))
        clip_slots = prop("clip_slots", RuntimeError("track was deleted"))
    inst._song._state["tracks"].insert(0, BrokenTrack(log, name="Gone"))
    result = run(rs, inst._cmd_lom_check_apis({}))
    assert result["scan"]["error_count"] == 2 and "track was deleted" in result["scan"]["errors"][0]
    assert result["objects"]["PluginDevice"]["path"] == "song.tracks[2].devices[0].chains[0].devices[0]"
    assert calls(log) == []


# ------------------------------------------------------------------ dispatch

def test_commands_are_registered_read_only_and_never_open_undo_steps(tmp_path, monkeypatch):
    monkeypatch.setenv("ABLETON_MCP_SAFETY_CONFIG", str(tmp_path / "missing.json"))  # invalid: reads still run
    rs, inst, log = build()
    assert inst._is_mutating_command("lom_probe") is False
    assert inst._is_mutating_command("lom_check_apis") is False
    assert {"lom_probe", "lom_check_apis"} <= set(inst._get_script_info()["capabilities"])
    for command in ({"type": "lom_probe", "params": {"path": "song.tracks[0]", "include_values": True}},
                    {"type": "lom_check_apis", "params": {}}):
        worker, replies = start_request(inst, command)
        for _ in range(20):
            inst.update_display()
            if replies:
                break
            worker.join(.01)
        reply = finish_request(worker, replies)
        assert reply["status"] == "success", reply
        assert inst._active_deferred is None  # background, never exclusive
    assert calls(log) == []


def test_safety_deny_list_applies(tmp_path, monkeypatch):
    config = tmp_path / "safety.json"
    config.write_text(json.dumps({"deny_commands": ["lom_probe"]}))
    monkeypatch.setenv("ABLETON_MCP_SAFETY_CONFIG", str(config))
    rs, inst, log = build()
    reply = inst._execute_command({"type": "lom_probe", "params": {}})
    assert reply["status"] == "error" and reply["error"]["code"] == "safety_refused"
    assert log == []


def test_server_tools_are_declared_read_only():
    from MCP_Server.integration_tools import TOOL_DESCRIPTIONS
    rs = _load_script_module()
    for command in ("lom_probe", "lom_check_apis"):
        assert TOOL_DESCRIPTIONS[command][0] is False
        assert rs.INTEGRATION_COMMANDS[command] == ("_cmd_" + command, False)
