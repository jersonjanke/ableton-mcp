"""move_device, delete_device and load-at-position against a fake Live Object Model.

The fake Song.move_device is modelled on Live: target_position is an insertion
slot of the current chain (0 = before the first device, len = after the last; Live's
Push2 script moves right with index + 2), and when the slot breaks the device-type
order (MIDI effects, then the instrument, then audio effects) the nearest allowed
slot is used.
"""
import json
import types

import pytest

from tests.test_batch_undo import tick, undo_steps
from tests.test_remote_script_bridge import _load_script_module, make_instance, start_request, finish_request

RANK = {"midi": 0, "instrument": 1, "audio": 2}


class Device:
    def __init__(self, name, kind="audio", chains=None):
        self.name = name
        self.class_name = name.replace(" ", "")
        self.parameters = []
        self.kind = kind
        self.can_have_chains = chains is not None
        self.chains = chains or []


class Holder:
    """A track or rack chain whose delete_device removes by index, as in Live."""

    def __init__(self, name, devices):
        self.name = name
        self.devices = devices

    def delete_device(self, index):
        self.devices.pop(index)


def allowed(devices, index, device):
    rank = RANK[device.kind]
    return (all(RANK[d.kind] <= rank for d in devices[:index])
            and all(RANK[d.kind] >= rank for d in devices[index:]))


class Song:
    file_path = ""

    def __init__(self, tracks, returns=(), master=None):
        self.tracks = list(tracks)
        self.return_tracks = list(returns)
        self.master_track = master or Holder("Main", [Device("Limiter")])
        self.view = types.SimpleNamespace(selected_track=None)
        self.log = []
        self.deferred = False   # True: moves apply only when apply_pending() runs
        self.pending = []

    def begin_undo_step(self):
        self.log.append("begin")

    def end_undo_step(self):
        self.log.append("end")

    def move_device(self, device, target, target_position):
        self.log.append(("move", device.name, target_position))
        if self.deferred:
            # Live answers with the final index; the chain shows it only later.
            self.pending.append((device, target, target_position))
            return self._move(device, Holder(target.name, list(target.devices)), target_position)
        return self._move(device, target, target_position)

    def apply_pending(self):
        for args in self.pending:
            self._move(*args)
        self.pending = []

    @staticmethod
    def _move(device, target, target_position):
        """Live's contract: insertion slot in, nearest allowed slot used, final index out."""
        devices = target.devices
        current = devices.index(device)
        slot = max(0, min(target_position, len(devices)))
        wanted = slot - 1 if slot > current else slot
        devices.pop(current)
        final = min((i for i in range(len(devices) + 1) if allowed(devices, i, device)), key=lambda i: abs(i - wanted))
        devices.insert(final, device)
        return final


def names(holder):
    return [d.name for d in holder.devices]


@pytest.fixture
def policy(monkeypatch, tmp_path):
    def write(raw):
        path = tmp_path / "safety.json"
        path.write_text(json.dumps(raw))
        monkeypatch.setenv("ABLETON_MCP_SAFETY_CONFIG", str(path))
    write({})  # defaults: deletion off, everything else on
    return write


@pytest.fixture
def rs(policy):
    return _load_script_module()


@pytest.fixture
def guitar(rs):
    """Track 0 "Guitarra Clean" (amp then Tuner) and track 1 with four audio effects."""
    inst = make_instance(rs)
    amp, tuner = Device("Archetype Cory Wong"), Device("Tuner")
    fx = Holder("FX", [Device(n) for n in ("A", "B", "C", "D")])
    inst._song = Song([Holder("Guitarra Clean", [amp, tuner]), fx],
                      returns=[Holder("A-Reverb", [Device("EQ Eight"), Device("Reverb")])])
    return inst


def selector(inst, track, device, **extra):
    params = {"target_id": inst._identity_for(track), "device_id": inst._identity_for(device)}
    params.update(extra)
    return params


def run(inst, command, params, ticks=8):
    """Execute through _execute_command and settle a deferred result like the dispatcher does."""
    op = inst._execute_command({"type": command, "params": params})
    if isinstance(op, dict):
        return op
    wait = type(op).poll.__globals__["_WAIT_FOR_TICK"]  # the module under test
    for _ in range(ticks):
        try:
            result = op.poll()
        except Exception as error:
            response = inst._command_error_response(command, error)
            op.close(failed=True)
            return response
        if result is not wait:
            op.close()
            return {"status": "success", "result": result}
    raise AssertionError("operation did not settle")


# ---------------------------------------------------------------- move_device

def test_d4_tuner_moves_before_the_amp_in_one_undo_step(guitar):
    track = guitar._song.tracks[0]
    amp, tuner = track.devices
    response = run(guitar, "move_device", selector(guitar, track, tuner, device_index=1, position=0))
    result = response["result"]
    assert names(track) == ["Tuner", "Archetype Cory Wong"]
    assert result["moved"] is True and result["from_position"] == 1 and result["position"] == 0
    assert result["device_id"] == guitar._identity_for(tuner)
    assert [(d["position"], d["name"]) for d in result["devices"]] == [(0, "Tuner"), (1, "Archetype Cory Wong")]
    assert result["devices"][1]["device_id"] == guitar._identity_for(amp)
    assert guitar._song.log == ["begin", ("move", "Tuner", 0), "end"]


@pytest.mark.parametrize("source,position,expected,slot", [
    (0, 2, ["B", "C", "A", "D"], 3),   # forward: one slot past the final index
    (3, 1, ["A", "D", "B", "C"], 1),   # backward
    (2, 0, ["C", "A", "B", "D"], 0),   # to the first position
    (0, 3, ["B", "C", "D", "A"], 4),   # to the last position
])
def test_move_forward_backward_first_and_last(guitar, source, position, expected, slot):
    track = guitar._song.tracks[1]
    device = track.devices[source]
    result = run(guitar, "move_device", selector(guitar, track, device, track_index=1, device_index=source,
                                                 position=position))["result"]
    assert names(track) == expected
    assert result["position"] == position and result["from_position"] == source
    assert [d["name"] for d in result["devices"]] == expected
    assert ("move", device.name, slot) in guitar._song.log


def test_move_to_the_current_position_changes_nothing(guitar):
    track = guitar._song.tracks[1]
    result = run(guitar, "move_device", selector(guitar, track, track.devices[2], track_index=1, device_index=2,
                                                 position=2))["result"]
    assert result["moved"] is False and result["position"] == 2
    assert names(track) == ["A", "B", "C", "D"] and not [e for e in guitar._song.log if e[0] == "move"]


@pytest.mark.parametrize("position,error", [
    (4, IndexError), (99, IndexError), (-1, ValueError), (True, ValueError), ("0", ValueError), (1.0, ValueError)])
def test_invalid_position_is_refused_before_any_move(guitar, rs, position, error):
    track = guitar._song.tracks[1]
    with pytest.raises(error, match="position"):
        guitar._cmd_move_device(selector(guitar, track, track.devices[0], track_index=1, position=position))
    assert names(track) == ["A", "B", "C", "D"] and guitar._song.log == []


def test_position_is_required_and_unknown_fields_are_refused(guitar):
    track = guitar._song.tracks[1]
    with pytest.raises(ValueError, match="position is required"):
        guitar._cmd_move_device(selector(guitar, track, track.devices[0], track_index=1))
    with pytest.raises(ValueError, match="Unknown move_device field"):
        guitar._cmd_move_device(selector(guitar, track, track.devices[0], track_index=1, position=1, chain_index=0))
    assert guitar._song.log == []


def test_stale_or_missing_identity_is_refused(guitar, rs):
    track = guitar._song.tracks[1]
    a, b = track.devices[:2]
    for params in ({"track_index": 1, "device_index": 0, "position": 1},                       # no identities
                   {"track_index": 1, "target_id": guitar._identity_for(track), "position": 1},  # no device_id
                   selector(guitar, track, b, track_index=1, device_index=0, position=1),      # id of another device
                   dict(selector(guitar, track, a, track_index=1, position=1), device_id="stale")):
        with pytest.raises(rs.CommandFailure) as raised:
            guitar._cmd_move_device(params)
        assert raised.value.code in ("identity_required", "stale_target")
    # The track identity of track 0 does not address track 1.
    with pytest.raises(rs.CommandFailure, match="identity changed"):
        guitar._cmd_move_device(dict(selector(guitar, guitar._song.tracks[0], a, track_index=1), position=1))
    assert names(track) == ["A", "B", "C", "D"] and guitar._song.log == []


def test_device_inside_a_rack_is_refused(guitar, rs):
    inner = Device("Saturator")
    rack = Device("Audio Effect Rack", chains=[Holder("Chain", [inner, Device("Utility")])])
    track = guitar._song.tracks[1]
    track.devices.append(rack)
    with pytest.raises(rs.CommandFailure, match="racks is not supported") as raised:
        guitar._cmd_move_device(selector(guitar, track, inner, track_index=1, device_path=[4, 0, 0], position=1))
    assert raised.value.code == "unsupported"
    assert names(rack.chains[0]) == ["Saturator", "Utility"] and guitar._song.log == []
    # The rack itself is a top-level device and moves like any other.
    result = run(guitar, "move_device", selector(guitar, track, rack, track_index=1, device_path=[4], position=0))
    assert names(track)[0] == "Audio Effect Rack" and result["result"]["moved"]


def test_returns_and_master_are_addressed_by_track_type(guitar):
    ret = guitar._song.return_tracks[0]
    reverb = ret.devices[1]
    run(guitar, "move_device", selector(guitar, ret, reverb, track_type="return", device_index=1, position=0))
    assert names(ret) == ["Reverb", "EQ Eight"]
    master = guitar._song.master_track
    master.devices.insert(0, Device("Glue Compressor"))
    limiter = master.devices[1]
    result = run(guitar, "move_device", selector(guitar, master, limiter, track_type="master", device_index=1,
                                                 position=0))["result"]
    assert names(master) == ["Limiter", "Glue Compressor"] and result["track_type"] == "master"


def test_device_type_order_refusal_reports_nothing_changed(guitar):
    track = Holder("Keys", [Device("Arpeggiator", "midi"), Device("Piano", "instrument"), Device("Reverb")])
    guitar._song.tracks.append(track)
    reverb = track.devices[2]
    response = run(guitar, "move_device", selector(guitar, track, reverb, track_index=2, device_index=2, position=0))
    assert response["status"] == "error" and response["error"]["code"] == "move_refused"
    assert "MIDI effects before the instrument" in response["message"] and "nothing changed" in response["message"]
    details = response["error"]["details"]
    assert details["rollback_complete"] is True and details["position"] == 2
    assert [d["name"] for d in details["devices"]] == ["Arpeggiator", "Piano", "Reverb"]


def test_misplaced_device_is_moved_back_and_reported(guitar):
    track = Holder("Keys", [Device("Arpeggiator", "midi"), Device("Piano", "instrument"),
                            Device("EQ Eight"), Device("Reverb")])
    guitar._song.tracks.append(track)
    reverb = track.devices[3]
    response = run(guitar, "move_device", selector(guitar, track, reverb, track_index=2, device_index=3, position=0))
    # Live put it at index 2 (first slot after the instrument), so it went back to 3.
    assert response["error"]["code"] == "move_failed"
    assert "placed the device at position 2 instead of 0" in response["message"]
    assert "position 3, where it started" in response["message"]
    assert response["error"]["details"]["rollback_complete"] is True
    assert names(track) == ["Arpeggiator", "Piano", "EQ Eight", "Reverb"]
    moves = [e for e in guitar._song.log if e[0] == "move"]
    assert moves == [("move", "Reverb", 0), ("move", "Reverb", 4)]


def test_host_that_updates_one_tick_late_is_waited_for(guitar, rs):
    guitar._song.deferred = True
    track = guitar._song.tracks[0]
    op = guitar._cmd_move_device(selector(guitar, track, track.devices[1], device_index=1, position=0))
    assert op.poll() is rs._WAIT_FOR_TICK
    guitar._song.apply_pending()
    assert op.poll()["position"] == 0
    op.close()
    assert names(track) == ["Tuner", "Archetype Cory Wong"]


def test_host_that_never_moves_reports_a_refusal(guitar, rs):
    guitar._song.deferred = True
    track = guitar._song.tracks[0]
    op = guitar._cmd_move_device(selector(guitar, track, track.devices[1], device_index=1, position=0))
    assert op.poll() is rs._WAIT_FOR_TICK
    with pytest.raises(rs.CommandFailure) as raised:
        op.poll()
    assert raised.value.code == "move_refused" and raised.value.details["rollback_complete"] is True


def test_host_exception_is_reported_with_readback(guitar, rs):
    def refuse(device, target, position):
        raise RuntimeError("Cannot move device")
    guitar._song.move_device = refuse
    track = guitar._song.tracks[0]
    response = run(guitar, "move_device", selector(guitar, track, track.devices[1], device_index=1, position=0))
    assert response["error"]["code"] == "move_failed" and "Cannot move device" in response["message"]
    assert response["error"]["details"]["rollback_complete"] is True


def test_refusal_misplacement_and_host_errors_fail_at_once(guitar, rs):
    """Seen right after Song.move_device: the command raises with no later tick."""
    keys = Holder("Keys", [Device("Arpeggiator", "midi"), Device("Piano", "instrument"),
                           Device("EQ Eight"), Device("Reverb")])
    guitar._song.tracks.append(keys)
    eq, reverb = keys.devices[2:]
    with pytest.raises(rs.CommandFailure) as raised:  # Live keeps the EQ after the instrument
        guitar._cmd_move_device(selector(guitar, keys, eq, track_index=2, device_index=2, position=0))
    assert raised.value.code == "move_refused" and raised.value.details["rollback_complete"] is True
    with pytest.raises(rs.CommandFailure) as raised:  # Live puts the Reverb at 2: it goes back to 3 at once
        guitar._cmd_move_device(selector(guitar, keys, reverb, track_index=2, device_index=3, position=0))
    assert raised.value.code == "move_failed" and raised.value.details["rollback_complete"] is True
    assert names(keys) == ["Arpeggiator", "Piano", "EQ Eight", "Reverb"]
    guitar._song.move_device = lambda *args: (_ for _ in ()).throw(RuntimeError("Invalid device type"))
    with pytest.raises(rs.CommandFailure, match="Invalid device type") as raised:
        guitar._cmd_move_device(selector(guitar, keys, eq, track_index=2, device_index=2, position=3))
    assert raised.value.code == "move_failed" and raised.value.details["rollback_complete"] is True


def test_unchanged_chain_without_an_index_reply_waits_for_the_next_tick(guitar, rs):
    guitar._song.deferred = True
    real = guitar._song.move_device
    guitar._song.move_device = lambda *args: [real(*args), None][1]  # host returns no index
    track = guitar._song.tracks[0]
    op = guitar._cmd_move_device(selector(guitar, track, track.devices[1], device_index=1, position=0))
    assert op.poll() is rs._WAIT_FOR_TICK
    guitar._song.apply_pending()
    assert op.poll()["position"] == 0
    op.close()


def test_device_lost_before_the_second_check_is_reported(guitar, rs):
    track = guitar._song.tracks[0]
    tuner = track.devices[1]
    op = guitar._cmd_move_device(selector(guitar, track, tuner, device_index=1, position=0))
    assert names(track) == ["Tuner", "Archetype Cory Wong"]
    track.devices.remove(tuner)
    with pytest.raises(rs.CommandFailure) as raised:
        op.poll()
    assert raised.value.code == "move_unverified" and raised.value.details["rollback_complete"] is False


def test_cancelled_move_puts_the_device_back(guitar):
    track = guitar._song.tracks[1]
    op = guitar._cmd_move_device(selector(guitar, track, track.devices[0], track_index=1, position=3))
    assert names(track) == ["B", "C", "D", "A"]
    op.close(failed=True)  # request cancelled before the readback tick
    assert names(track) == ["A", "B", "C", "D"]


def test_missing_song_move_device_is_unsupported(guitar, rs):
    class OldSong(Song):
        move_device = None
    old = OldSong(guitar._song.tracks)
    guitar._song = old
    track = old.tracks[0]
    with pytest.raises(rs.CommandFailure, match="Song.move_device is unavailable") as raised:
        guitar._cmd_move_device(selector(guitar, track, track.devices[1], device_index=1, position=0))
    assert raised.value.code == "unsupported"


def test_move_runs_through_the_main_thread_handoff(guitar):
    track = guitar._song.tracks[0]
    worker, replies = start_request(guitar, {"type": "move_device", "params": selector(
        guitar, track, track.devices[1], device_index=1, position=0)})
    guitar.update_display()   # runs the command and issues the move
    guitar.update_display()   # reads it back
    response = finish_request(worker, replies)
    assert response["result"]["position"] == 0
    assert guitar._song.log.count("begin") == guitar._song.log.count("end") == 1


# ---------------------------------------------------------------- load at a position

class Browser:
    """load_item appends to the selected track, optionally after some ticks (slow plug-in)."""

    def __init__(self, song, delay=0, kind="audio"):
        self.song = song
        self.delay = delay
        self.kind = kind
        self.loaded = []
        self.queued = None

    def load_item(self, item):
        self.loaded.append(item.name)
        self.queued = (self.song.view.selected_track, Device(item.name, self.kind))
        self.tick()

    def tick(self):
        if self.queued is None:
            return
        if self.delay > 0:
            self.delay -= 1
            return
        track, device = self.queued
        self.queued = None
        track.devices.append(device)


def loader(inst, delay=0, kind="audio", name="Tuner"):
    browser = Browser(inst._song, delay, kind)
    item = types.SimpleNamespace(name=name, is_loadable=True)
    inst.application = lambda: types.SimpleNamespace(browser=browser)
    inst._find_browser_item_by_uri = lambda *args: item
    return browser


def settle(inst, rs, op, browser, ticks=200):
    for _ in range(ticks):
        browser.tick()
        result = op.poll()
        if result is not rs._WAIT_FOR_TICK:
            op.close()
            return result
    raise AssertionError("load did not settle")


def test_load_with_position_puts_the_tuner_before_the_amp(guitar, rs):
    track = guitar._song.tracks[0]
    track.devices.pop()  # only the amp
    selected = object()
    guitar._song.view.selected_track = selected
    browser = loader(guitar)
    op = guitar._execute_command({"type": "load_browser_item",
                                  "params": {"track_index": 0, "item_uri": "query:Tuner", "position": 0}})
    result = settle(guitar, rs, op, browser)
    assert names(track) == ["Tuner", "Archetype Cory Wong"]
    assert result["loaded"] is True and result["positioned"] is True and result["moved"] is True
    assert result["position"] == 0 and result["loaded_at"] == 1 and result["new_devices"] == ["Tuner"]
    assert result["device_id"] == guitar._identity_for(track.devices[0])
    assert [d["name"] for d in result["devices"]] == ["Tuner", "Archetype Cory Wong"]
    assert guitar._song.view.selected_track is selected
    assert guitar._song.log == ["begin", ("move", "Tuner", 0), "end"]


def test_load_instrument_or_effect_command_takes_a_position_too(guitar, rs):
    track = guitar._song.tracks[1]
    browser = loader(guitar, name="Utility")
    op = guitar._execute_command({"type": "load_instrument_or_effect",
                                  "params": {"track_index": 1, "uri": "query:Utility", "position": 2}})
    result = settle(guitar, rs, op, browser)
    assert names(track) == ["A", "B", "Utility", "C", "D"] and result["positioned"]


def test_load_at_the_end_needs_no_move(guitar, rs):
    track = guitar._song.tracks[1]
    browser = loader(guitar, name="Utility")
    result = settle(guitar, rs, guitar._load_browser_item(1, "u", 4), browser)
    assert result["positioned"] is True and result["moved"] is False and names(track)[-1] == "Utility"
    assert not [e for e in guitar._song.log if e[0] == "move"]


def test_slow_plugin_is_waited_for_and_then_moved(guitar, rs):
    track = guitar._song.tracks[0]
    browser = loader(guitar, delay=30, name="AmpliTube 5")
    op = guitar._load_browser_item(0, "vst3:AmpliTube", 0)
    result = settle(guitar, rs, op, browser)
    assert names(track)[0] == "AmpliTube 5" and result["positioned"] is True


def test_plugin_that_never_appears_is_reported_not_moved_instead_of_failing(guitar, rs, monkeypatch):
    monkeypatch.setattr(rs, "LOAD_POSITION_WAIT_TICKS", 5)
    track = guitar._song.tracks[0]
    browser = loader(guitar, delay=10 ** 6, name="AmpliTube 5")
    op = guitar._load_browser_item(0, "vst3:AmpliTube", 0)
    polls = 0
    while True:
        polls += 1
        result = op.poll()
        if result is not rs._WAIT_FOR_TICK:
            break
    op.close()
    assert polls == 5
    assert result["move_pending"] is True and result["loaded"] is None and result["moved"] is False
    assert "move_device" in result["note"] and names(track) == ["Archetype Cory Wong", "Tuner"]
    # It shows up later at the end; nothing was deleted or moved meanwhile.
    browser.delay = 0
    browser.tick()
    assert names(track) == ["Archetype Cory Wong", "Tuner", "AmpliTube 5"]


def test_failed_move_leaves_the_loaded_device_at_the_end(guitar, rs):
    track = Holder("Keys", [Device("Piano", "instrument")])
    guitar._song.tracks.append(track)
    browser = loader(guitar, name="Reverb")
    result = settle(guitar, rs, guitar._load_browser_item(2, "query:Reverb", 0), browser)
    assert names(track) == ["Piano", "Reverb"]
    assert result["loaded"] is True and result["moved"] is False and result["positioned"] is False
    assert result["position"] == 1 and "MIDI effects before the instrument" in result["move_error"]
    assert result["rollback_complete"] is True and "not moved to position 0" in result["note"]


def test_load_position_is_validated_before_loading(guitar, rs):
    browser = loader(guitar)
    for position, error in ((3, IndexError), (-1, ValueError), (True, ValueError)):
        with pytest.raises(error, match="position"):
            guitar._load_browser_item(0, "query:Tuner", position)
    class OldSong(Song):
        move_device = None
    guitar._song = OldSong(guitar._song.tracks)
    with pytest.raises(rs.CommandFailure, match="unavailable"):
        guitar._load_browser_item(0, "query:Tuner", 0)
    assert browser.loaded == []


def test_load_without_position_keeps_todays_behaviour(guitar, rs):
    track = guitar._song.tracks[0]
    browser = loader(guitar, name="Utility")
    op = guitar._load_browser_item(0, "query:Utility")
    assert op.max_ticks == 50
    result = settle(guitar, rs, op, browser)
    assert set(result) == {"loaded", "settled", "item_name", "track_name", "uri", "new_devices"}
    assert names(track)[-1] == "Utility" and not [e for e in guitar._song.log if e[0] == "move"]


def test_positioned_load_gets_the_long_request_budget(rs):
    assert rs.command_timeout({"type": "load_browser_item", "params": {"position": 0}}) == rs.LONG_COMMAND_TIMEOUT
    assert rs.command_timeout({"type": "load_instrument_or_effect", "params": {"position": 2}}) == rs.LONG_COMMAND_TIMEOUT
    assert rs.command_timeout({"type": "load_browser_item", "params": {"item_uri": "x"}}) == rs.COMMAND_TIMEOUT
    assert rs.command_timeout({"type": "load_browser_item", "params": {"position": None}}) == rs.COMMAND_TIMEOUT
    assert rs.command_timeout({"type": "move_device", "params": {"position": 0}}) == rs.COMMAND_TIMEOUT
    assert rs.command_timeout({"type": "batch_commands", "params": {}}) == rs.LONG_COMMAND_TIMEOUT


# ---------------------------------------------------------------- delete_device

def test_delete_is_refused_by_the_default_policy(guitar):
    track = guitar._song.tracks[0]
    tuner = track.devices[1]
    response = guitar._execute_command({"type": "delete_device", "params": selector(guitar, track, tuner, device_index=1)})
    assert response["error"]["code"] == "safety_refused" and "delete" in response["message"]
    assert names(track) == ["Archetype Cory Wong", "Tuner"]


@pytest.mark.parametrize("raw,file_path", [
    ({"allow": {"delete": True}}, "C:/Sets/Song.als"),          # saved sets need saved_set_allow too
    ({"read_only": True, "allow": {"delete": True}}, ""),
    ({"allow": {"delete": True}, "deny_commands": ["delete_device"]}, ""),
])
def test_delete_policy_variants_that_still_refuse(guitar, policy, raw, file_path):
    policy(raw)
    guitar._song.file_path = file_path
    track = guitar._song.tracks[0]
    response = guitar._execute_command({"type": "delete_device", "params": selector(guitar, track, track.devices[1],
                                                                                     device_index=1)})
    assert response["error"]["code"] == "safety_refused"
    assert names(track) == ["Archetype Cory Wong", "Tuner"]


@pytest.mark.parametrize("raw,file_path", [
    ({"allow": {"delete": True}}, ""),
    ({"allow": {"delete": True}, "saved_set_allow": {"delete": True}}, "C:/Sets/Song.als"),
])
def test_delete_is_allowed_when_enabled(guitar, policy, raw, file_path):
    policy(raw)
    guitar._song.file_path = file_path
    track = guitar._song.tracks[0]
    amp, tuner = track.devices
    response = run(guitar, "delete_device", selector(guitar, track, tuner, device_index=1))
    result = response["result"]
    assert result["deleted"] is True and result["device_name"] == "Tuner" and result["device_path"] == [1]
    assert [d["name"] for d in result["devices"]] == ["Archetype Cory Wong"]
    assert track.devices == [amp]


def test_delete_requires_current_identities(guitar, policy, rs):
    policy({"allow": {"delete": True}})
    track = guitar._song.tracks[0]
    amp, tuner = track.devices
    for params in ({"device_index": 1}, {"target_id": guitar._identity_for(track), "device_index": 1},
                   selector(guitar, track, amp, device_index=1)):
        with pytest.raises(rs.CommandFailure):
            guitar._cmd_delete_device(params)
    with pytest.raises(ValueError, match="Unknown delete_device field"):
        guitar._cmd_delete_device(selector(guitar, track, tuner, device_index=1, position=0))
    assert track.devices == [amp, tuner]


def test_delete_inside_a_rack_chain_and_unobserved_delete(guitar, policy, rs):
    policy({"allow": {"delete": True}})
    inner, keep = Device("Saturator"), Device("Utility")
    chain = Holder("Chain", [keep, inner])
    track = guitar._song.tracks[1]
    track.devices.append(Device("Audio Effect Rack", chains=[chain]))
    result = run(guitar, "delete_device", selector(guitar, track, inner, track_index=1, device_path=[4, 0, 1]))
    assert result["result"]["device_path"] == [4, 0, 1] and chain.devices == [keep]
    track.delete_device = lambda index: None
    response = run(guitar, "delete_device", selector(guitar, track, track.devices[0], track_index=1, device_index=0))
    assert response["error"]["code"] == "delete_unverified"


# ---------------------------------------------------------------- batch_commands

def batch(*commands, **params):
    params["commands"] = [{"type": t, "params": p} for t, p in commands]
    return {"type": "batch_commands", "params": params}


def test_moves_in_a_batch_apply_in_one_tick_and_one_undo_step(guitar):
    track = guitar._song.tracks[1]
    a, b, c, d = track.devices
    worker, replies = start_request(guitar, batch(
        ("move_device", selector(guitar, track, a, track_index=1, device_index=0, position=2)),
        ("move_device", selector(guitar, track, d, track_index=1, device_index=3, position=0)),
    ))
    tick(guitar)   # both moves apply here, inside one begin/end pair
    assert names(track) == ["D", "B", "C", "A"] and not replies
    tick(guitar)   # the second checks
    report = finish_request(worker, replies)["result"]
    assert report["applied"] == [0, 1] and report["single_tick"] is True and report["undo_grouped"] is True
    assert report["expected_undo_steps"] == 1
    assert undo_steps(guitar._song.log) == [[("move", "A", 3), ("move", "D", 0)]]
    # The second move shifted A from 2 to 3; its later check only needs A still on the track.
    assert report["results"][0]["result"]["moved"] is True and report["results"][0]["result"]["position"] == 3
    assert report["results"][1]["result"]["position"] == 0


@pytest.mark.parametrize("params,match", [
    ({"target_id": "t", "device_id": "d", "device_path": [0, 0, 0], "position": 0}, "racks is not supported"),
    ({"target_id": "t", "device_id": "d", "position": -1}, "nonnegative integer"),
    ({"target_id": "t", "device_id": "d"}, "Missing required field(s): position"),
    ({"device_id": "d", "position": 0}, "Missing required field(s): target_id"),
    ({"target_id": "t", "device_id": "d", "position": 0, "chain_index": 0}, "Unknown field(s): chain_index"),
])
def test_invalid_move_rejects_the_batch_before_anything_runs(guitar, params, match):
    track = guitar._song.tracks[1]
    response = guitar._execute_command(batch(
        ("move_device", selector(guitar, track, track.devices[0], track_index=1, position=2)),
        ("move_device", params)))
    assert response["error"]["code"] == "batch_invalid" and match in response["message"]
    assert names(track) == ["A", "B", "C", "D"] and not [e for e in guitar._song.log if e[0] == "move"]


def test_delete_in_a_batch_follows_the_policy(guitar, policy):
    track = guitar._song.tracks[0]
    amp, tuner = track.devices
    entry = ("delete_device", selector(guitar, track, tuner, device_index=1))
    response = guitar._execute_command(batch(entry))
    assert response["error"]["code"] == "batch_invalid" and "Safety policy refuses delete" in response["message"]
    assert track.devices == [amp, tuner]
    policy({"allow": {"delete": True}})
    worker, replies = start_request(guitar, batch(entry))
    tick(guitar)
    tick(guitar)
    report = finish_request(worker, replies)["result"]
    assert report["applied"] == [0] and report["expected_undo_steps"] == 1 and track.devices == [amp]


def test_moving_and_deleting_one_device_in_a_batch_is_refused(guitar, policy):
    policy({"allow": {"delete": True}})
    track = guitar._song.tracks[0]
    amp, tuner = track.devices
    for second in (("delete_device", selector(guitar, track, tuner, device_index=0)),
                   ("move_device", selector(guitar, track, tuner, device_index=0, position=1))):
        response = guitar._execute_command(batch(
            ("move_device", selector(guitar, track, tuner, device_index=1, position=0)), second))
        assert response["error"]["code"] == "batch_invalid"
        assert "Command 1 (%s): writes a target already written by command 0" % second[0] in response["message"]
        assert "nothing was executed" in response["message"]
    assert track.devices == [amp, tuner] and not [e for e in guitar._song.log if e[0] == "move"]


def test_failed_move_in_a_batch_stops_it_before_the_next_entry(guitar):
    track = Holder("Keys", [Device("Piano", "instrument"), Device("Reverb")])
    guitar._song.tracks.append(track)
    worker, replies = start_request(guitar, batch(
        ("move_device", selector(guitar, track, track.devices[1], track_index=2, device_index=1, position=0)),
        ("set_track_name", {"track_index": 0, "name": "never"})))
    tick(guitar)   # the refusal is seen right after Song.move_device, in the batch tick
    response = finish_request(worker, replies)
    report = response["error"]["details"]
    assert response["error"]["code"] == "batch_failed" and report["failed"] == [0] and report["not_run"] == [1]
    assert report["results"][0]["error"]["code"] == "move_refused"
    assert report["results"][0]["error"]["phase"] == "apply"
    assert guitar._song.tracks[0].name == "Guitarra Clean" and names(track) == ["Piano", "Reverb"]


# ---------------------------------------------------------------- advertising and server side

def test_commands_are_advertised_and_described(rs, guitar):
    from MCP_Server.integration_tools import TOOL_DESCRIPTIONS, HISTORY_TOOL_DESCRIPTIONS
    caps = guitar._get_script_info()["capabilities"]
    for command in ("move_device", "delete_device"):
        assert command in caps
        assert rs.INTEGRATION_COMMANDS[command] == ("_cmd_" + command, True)
        assert TOOL_DESCRIPTIONS[command][0] is True
        assert command in HISTORY_TOOL_DESCRIPTIONS["batch_commands"][1]
    assert "move_device" in rs.SAFETY_COMMANDS["structure"] and "delete_device" in rs.SAFETY_COMMANDS["delete"]


class FakeConnection:
    def __init__(self, result):
        self.result = result
        self.sent = []

    def send_command(self, command, params=None):
        self.sent.append((command, params))
        return self.result


def test_server_tool_sends_position_only_when_given(monkeypatch):
    from MCP_Server import server
    conn = FakeConnection({"loaded": True, "new_devices": ["Tuner"]})
    monkeypatch.setattr(server, "get_ableton_connection", lambda: conn)
    assert "New devices: Tuner" in server.load_instrument_or_effect(None, 0, "query:Tuner")
    assert conn.sent[-1] == ("load_browser_item", {"track_index": 0, "item_uri": "query:Tuner"})
    conn.result = {"loaded": True, "positioned": True, "moved": True, "new_devices": ["Tuner"], "device_id": "abc",
                   "devices": [{"position": 0, "name": "Tuner"}, {"position": 1, "name": "Archetype Cory Wong"}]}
    text = server.load_instrument_or_effect(None, 0, "query:Tuner", position=0)
    assert conn.sent[-1] == ("load_browser_item", {"track_index": 0, "item_uri": "query:Tuner", "position": 0})
    assert "at position 0" in text and "0: Tuner, 1: Archetype Cory Wong" in text


def test_server_tool_reports_pending_and_failed_moves(monkeypatch):
    from MCP_Server import server
    conn = FakeConnection({"loaded": None, "move_pending": True, "note": "call move_device later", "devices": []})
    monkeypatch.setattr(server, "get_ableton_connection", lambda: conn)
    text = server.load_instrument_or_effect(None, 0, "vst3:AmpliTube", position=0)
    assert "has not appeared yet" in text and "call move_device later" in text and "Error" not in text
    conn.result = {"loaded": True, "positioned": False, "new_devices": ["Reverb"], "move_error": "Live kept it.",
                   "devices": [{"position": 0, "name": "Piano"}, {"position": 1, "name": "Reverb"}]}
    text = server.load_instrument_or_effect(None, 0, "query:Reverb", position=0)
    assert "not moved to position 0: Live kept it." in text and "1: Reverb" in text


def test_server_socket_waits_longer_for_a_positioned_load():
    from tests.test_connection import ResponseSocket, response_bytes
    from MCP_Server.server import AbletonConnection
    for params, timeout in (({"track_index": 0, "item_uri": "x", "position": 0}, 65.0),
                            ({"track_index": 0, "item_uri": "x"}, 10.0)):
        sock = ResponseSocket([response_bytes({"loaded": True})])
        AbletonConnection("localhost", 9878, sock=sock).send_command("load_browser_item", params)
        assert sock.timeout == timeout
