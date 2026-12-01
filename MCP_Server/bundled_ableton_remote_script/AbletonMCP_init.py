# AbletonMCP_JJ/__init__.py
from __future__ import absolute_import, print_function, unicode_literals

from _Framework.ControlSurface import ControlSurface
import os
import uuid
import re
import math
import select
import socket
import json
import threading
import time
import traceback

# Change queue import for Python 2
try:
    import Queue as queue  # Python 2
except ImportError:
    import queue  # Python 3

# Identity of this fork's control surface. Live names the Control Surface after
# the Remote Script folder; the installer uses this same name, so this fork can
# sit in its own slot next to the stock "AbletonMCP" script.
SCRIPT_NAME = "AbletonMCP_JJ"

# Constants for socket communication. 9878, not 9877: 9877 belongs to the
# "AbletonMCP" script that may be running in another Control Surface slot.
DEFAULT_PORT = 9878
# Optional override: a file holding just the port number, placed next to this
# __init__.py. Read when the control surface is created.
PORT_FILE_NAME = "port.txt"
MIN_PORT = 1024
MAX_PORT = 65535
# Loopback, not 0.0.0.0. This socket takes unauthenticated commands that import
# arbitrary absolute paths, load browser items and drive the transport, so
# anything that can reach the port controls the DAW. Binding every interface
# exposed that to the whole local network — and to any network the machine is
# routable from.
#
# Running Live and the MCP server on different machines is the one legitimate
# reason to widen this; set ABLETON_MCP_HOST to do so deliberately, and put it
# behind a trusted network or an explicit relay.
HOST = os.environ.get("ABLETON_MCP_HOST", "127.0.0.1")

# A command that never completes must not grow the buffer without bound.
# Generous enough for a large add_notes_to_clip payload.
MAX_REQUEST_BYTES = 16 * 1024 * 1024
# Bytes asked of each recv(). Larger reads mean fewer framing checks for
# multi-megabyte requests (big note batches).
RECV_CHUNK_BYTES = 64 * 1024


def request_may_be_complete(buffer):
    """Cheap test that must pass before a received buffer is parsed as JSON.

    Every command is a JSON object, so it can only be complete once its last
    non-blank byte is "}". Parsing the whole buffer after every recv() made a
    large request quadratic: a 7 MB note batch spent ~30 s re-parsing partial
    data on Live's interpreter. A payload that does not start like an object
    is still parsed on every read, so it gets the usual error reply.
    """
    if not bytes(buffer[:32]).lstrip().startswith(b"{"):
        return True
    return bytes(buffer[-32:]).rstrip().endswith(b"}")

EXPECTED_COMMAND_ERRORS = (ValueError, IndexError)

# Bumped whenever the TCP command surface changes; the MCP server compares
# this to EXPECTED_REMOTE_SCRIPT_VERSION.
SCRIPT_VERSION = "1.9.0+jj.8"
PROTOCOL_VERSION = 1

SCRIPT_CAPABILITIES = [
    "get_locators",
    "get_target_identity",
    "get_script_info",
    "get_session_info",
    "get_track_info",
    "create_midi_track",
    "create_audio_track",
    "set_track_name",
    "create_clip",
    "create_audio_clip",
    "add_notes_to_clip",
    "clear_notes_from_clip",
    "set_clip_name",
    "set_arrangement_clip_name",
    "set_tempo",
    "fire_clip",
    "stop_clip",
    "delete_clip",
    "start_playback",
    "stop_playback",
    "load_instrument_or_effect",
    "load_browser_item",
    "switch_to_arrangement_view",
    "set_current_song_time",
    "duplicate_session_clip_to_arrangement",
    "map_rack_magnitude",
    "inspect_rack",
    "create_locator",
    "get_browser_item",
    "get_browser_categories",
    "get_browser_items",
    "get_browser_tree",
    "get_browser_items_at_path",
    "get_arrangement_clips",
    "get_clip_notes",
    "get_device_parameters",
    "get_session_snapshot",
    "set_device_parameter",
]

ROUTING_FIELDS = (("input_type", "input_routing_type"), ("input_channel", "input_routing_channel"),
                  ("output_type", "output_routing_type"), ("output_channel", "output_routing_channel"))

INTEGRATION_COMMANDS = {
    "get_transport": ("_cmd_get_transport", False),
    "set_song_settings": ("_cmd_set_song_settings", True),
    "jump_to_cue": ("_cmd_jump_to_cue", True),
    "stop_all_clips": ("_cmd_stop_all_clips", True),

    "get_tracks_overview": ("_cmd_get_tracks_overview", False),
    "check_arrangement_sync": ("_cmd_check_arrangement_sync", False),
    "search_browser": ("_cmd_search_browser", False),
    "get_notes": ("_cmd_get_notes", False),
    "modify_notes": ("_cmd_modify_notes", True),
    "get_device_chain": ("_cmd_get_device_chain", False),
    "set_device_parameter_value": ("_cmd_set_device_parameter_value", True),
    "get_rack": ("_cmd_get_rack", False),
    "set_rack_chain": ("_cmd_set_rack_chain", True),
    "get_simpler": ("_cmd_get_simpler", False),
    "edit_simpler": ("_cmd_edit_simpler", True),
    "move_device": ("_cmd_move_device", True),
    "delete_device": ("_cmd_delete_device", True),

    "get_structure": ("_cmd_get_structure", False),
    "edit_structure": ("_cmd_edit_structure", True),
    "get_track_routing": ("_cmd_get_track_routing", False),
    "set_track_routing": ("_cmd_set_track_routing", True),
    "get_mixer_state": ("_cmd_get_mixer_state", False),
    "set_track_mixer": ("_cmd_set_track_mixer", True),

    # Several edits in one round-trip and one undo step; undo history.
    "batch_commands": ("_cmd_batch_commands", True),
    "undo": ("_cmd_undo", True),
    "redo": ("_cmd_redo", True),
    "get_undo_state": ("_cmd_get_undo_state", False),

    # Developer introspection: what this Live build exposes. Never mutates.
    "lom_probe": ("_cmd_lom_probe", False),
    "lom_check_apis": ("_cmd_lom_check_apis", False),

    # Resample capture (item 1.1). cancel_capture is a read command on purpose:
    # it must pass the capture write lock and any safety policy, it never
    # writes itself, and the job's teardown opens its own undo step.
    "start_capture": ("_cmd_start_capture", True),
    "get_capture_status": ("_cmd_get_capture_status", False),
    "cancel_capture": ("_cmd_cancel_capture", False),
}
SCRIPT_CAPABILITIES += sorted(INTEGRATION_COMMANDS)

# Queue bounds limit the work accepted and executed during one Live callback.
MAX_PENDING_COMMANDS = 64
MAX_COMMANDS_PER_TICK = 8
COMMAND_TIMEOUT = 10.0
LONG_COMMAND_TIMEOUT = 60.0
# Commands that get LONG_COMMAND_TIMEOUT: an audio import, and a batch whose
# verified steps each wait at least one display tick.
LONG_RUNNING_COMMANDS = ("create_audio_clip", "batch_commands")
_command_clock = getattr(time, "monotonic", time.time)


# Focused mutation primitives informed by PR #119; no generic setter command.
MAX_TARGET_IDENTITIES = 4096
MAX_MUTATION_FIELDS = 128


class CommandFailure(ValueError):
    def __init__(self, code, message, details=None):
        ValueError.__init__(self, message)
        self.code = code
        self.details = details or {}


def finite_number(value, label, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(label + " must be a number")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError(label + " must be finite")
    if math.isnan(result) or math.isinf(result):
        raise ValueError(label + " must be finite")
    if minimum is not None and result < minimum or maximum is not None and result > maximum:
        raise ValueError(label + " is outside the supported range")
    return result


def strict_index(value, label, count=None):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(label + " must be a nonnegative integer")
    if count is not None and value >= count:
        raise IndexError(label + " out of range")
    return value


def same_live_object(left, right):
    if left is right:
        return True
    try:
        return bool(left == right)
    except Exception:
        return False


def values_equal(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        a, b = finite_number(left, "readback"), finite_number(right, "expected")
        return abs(a - b) <= max(1e-6, 1e-5 * max(abs(a), abs(b)))
    return same_live_object(left, right)


def preflight_changes(changes):
    if not isinstance(changes, (list, tuple)) or len(changes) > MAX_MUTATION_FIELDS:
        raise ValueError("Mutation has too many fields")
    snapshots = []
    seen = set()
    for owner, attr, value in changes:
        key = (id(owner), attr)
        if key in seen:
            raise ValueError("Duplicate mutation field")
        seen.add(key)
        old = getattr(owner, attr)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            finite_number(value, attr)
        snapshots.append((owner, attr, old, value))
    return snapshots


def apply_changes(changes):
    """Synchronous verified setter for properties with immediate host readback."""
    snapshots = preflight_changes(changes)
    attempted = []
    try:
        for owner, attr, old, value in snapshots:
            attempted.append((owner, attr, old))
            setattr(owner, attr, value)
            if not values_equal(getattr(owner, attr), value):
                raise ValueError("Readback mismatch for " + attr)
    except Exception as error:
        failures = []
        for owner, attr, old in reversed(attempted):
            try:
                setattr(owner, attr, old)
                if not values_equal(getattr(owner, attr), old):
                    raise ValueError("restore readback mismatch")
            except Exception as restore_error:
                failures.append({"field": attr, "message": str(restore_error)})
        raise CommandFailure("mutation_failed", str(error), {
            "rollback_complete": not failures, "rollback_failures": failures,
            "attempted_fields": len(attempted)})
    return {"changed_fields": len(snapshots), "verified": True}


# Accepted fields of guarded edits. Shared by the handlers and by the
# batch_commands preflight, so both refuse exactly the same unknown fields.
SONG_SETTING_BOOLS = ("metronome", "overdub", "arrangement_overdub", "scale_mode")
SONG_SETTING_NUMBERS = {"tempo": (20, 999), "groove_amount": (0, 1.31), "swing_amount": (0, 1)}
SONG_SETTING_INTEGERS = ("signature_numerator", "signature_denominator", "root_note")
SONG_SETTING_FIELDS = frozenset(SONG_SETTING_BOOLS + tuple(SONG_SETTING_NUMBERS) + SONG_SETTING_INTEGERS)
MIXER_EDIT_FIELDS = frozenset(("track_index", "track_type", "target_id", "expected_track_name", "volume",
                               "volume_db", "panning", "sends", "mute", "solo", "arm", "exclusive_solo"))
DEVICE_PARAMETER_EDIT_FIELDS = frozenset(("track_index", "track_type", "target_id", "expected_track_name",
                                          "device_path", "device_index", "device_id", "expected_class",
                                          "parameter_index", "parameter_id", "value", "display_value"))
STRUCTURE_ACTIONS = frozenset(("create_track", "create_scene", "duplicate_track", "duplicate_scene", "duplicate_clip",
                               "delete_track", "delete_scene", "delete_clip", "rename_track", "rename_scene", "rename_clip"))
STRUCTURE_FIELDS = frozenset(("action", "track_index", "track_type", "target_id", "expected_track_name", "scene_index",
                              "scene_id", "clip_index", "clip_id", "destination_index", "destination_slot_id", "kind",
                              "name", "clip_length"))
# Device selector of guarded device edits; device_path alternates device/chain indices.
DEVICE_SELECTOR_FIELDS = frozenset(("track_index", "track_type", "target_id", "expected_track_name",
                                    "device_path", "device_index", "device_id", "expected_class"))
MOVE_DEVICE_FIELDS = DEVICE_SELECTOR_FIELDS | frozenset(("position",))
RACK_MOVE_REFUSAL = ("move_device only reorders the top-level devices of one track; moving devices inside, "
                     "into or out of racks is not supported")
MOVE_ORDER_HINT = " (Live keeps MIDI effects before the instrument and audio effects after it)"
# Browser loads that accept an optional final chain position for the new device.
POSITIONED_LOAD_COMMANDS = ("load_browser_item", "load_instrument_or_effect")
# Display ticks a positioned load waits for its new device to appear. A slow
# plug-in can show up well after load_item returns; past this bound the load is
# reported as not moved yet instead of failing.
LOAD_POSITION_WAIT_TICKS = 100


def command_timeout(command):
    """Seconds a request may take. A browser load that also moves the new device
    (position given) may wait for a slow plug-in, so it gets the long budget."""
    kind = command.get("type")
    params = command.get("params")
    positioned = (kind in POSITIONED_LOAD_COMMANDS and isinstance(params, dict)
                  and params.get("position") is not None)
    return LONG_COMMAND_TIMEOUT if kind in LONG_RUNNING_COMMANDS or positioned else COMMAND_TIMEOUT


def song_setting_value(key, value):
    """Validate one set_song_settings field without touching Live; return the value to write."""
    if key in SONG_SETTING_BOOLS:
        if type(value) is not bool: raise ValueError(key + " must be boolean")
        return value
    if key in SONG_SETTING_NUMBERS:
        return finite_number(value, key, *SONG_SETTING_NUMBERS[key])
    if key not in SONG_SETTING_INTEGERS:
        raise ValueError("Unknown or empty song settings; loop/warp and recording writes are not supported here")
    value = strict_index(value, key)
    if key == "signature_numerator" and not 1 <= value <= 99: raise ValueError("Numerator must be 1..99")
    if key == "signature_denominator" and value not in (1,2,4,8,16): raise ValueError("Denominator must be 1,2,4,8 or 16")
    if key == "root_note" and value > 11: raise ValueError("root_note must be 0..11")
    return value


def structure_category(action):
    """Safety category of an edit_structure action."""
    if action.startswith("delete_"):
        return "delete"
    return "structure" if action.startswith(("create_", "duplicate_")) else "edit"


# Safety categories adapted from PR #155; strict validation and host enforcement.
SAFETY_CATEGORIES = ("delete", "playback", "mixer", "routing", "structure", "edit", "undo")
SAFETY_COMMANDS = {
    "delete": set(("delete_track", "delete_clip", "clear_notes_from_clip", "delete_device", "delete_scene", "remove_notes", "delete_arrangement_clip", "clear_drum_pad")),
    "playback": set(("start_playback", "stop_playback", "fire_clip", "stop_clip", "fire_scene", "stop_all_clips", "jump_to_cue")),
    "mixer": set(("set_track_mixer", "set_rack_chain")),
    "routing": set(("set_track_routing", "set_track_monitoring", "set_device_routing")),
    "structure": set(("create_midi_track", "create_audio_track", "create_clip", "create_audio_clip", "duplicate_track", "create_return_track", "create_scene", "duplicate_scene", "move_device", "load_browser_item", "load_instrument_or_effect", "map_rack_magnitude", "duplicate_session_clip_to_arrangement", "insert_device", "insert_rack_chain", "copy_drum_pad")),
    "undo": set(("undo", "redo")),
}


def validate_safety_config(raw):
    if not isinstance(raw, dict):
        raise ValueError("Safety configuration must be an object")
    allowed = set(("read_only", "allow", "saved_set_allow", "deny_commands", "allow_commands"))
    if set(raw) - allowed:
        raise ValueError("Unknown safety configuration fields")
    cfg = {"read_only": False, "allow": dict((c, c != "delete") for c in SAFETY_CATEGORIES),
           "saved_set_allow": {"delete": False}, "deny_commands": [], "allow_commands": []}
    if "read_only" in raw:
        if type(raw["read_only"]) is not bool:
            raise ValueError("read_only must be a JSON boolean")
        cfg["read_only"] = raw["read_only"]
    for key in ("allow", "saved_set_allow"):
        if key not in raw:
            continue
        value = raw[key]
        if not isinstance(value, dict) or set(value) - set(SAFETY_CATEGORIES):
            raise ValueError(key + " must be an object with known categories")
        if any(type(on) is not bool for on in value.values()):
            raise ValueError(key + " values must be JSON booleans")
        cfg[key].update(value)
    for key in ("deny_commands", "allow_commands"):
        if key in raw:
            value = raw[key]
            if not isinstance(value, list) or any(not isinstance(c, str) or c not in SCRIPT_CAPABILITIES for c in value):
                raise ValueError(key + " must be a list of known command names")
            cfg[key] = list(value)
    return cfg


def load_safety_config():
    explicit = os.environ.get("ABLETON_MCP_SAFETY_CONFIG")
    path = explicit or os.path.join(os.path.expanduser("~"), ".config", "ableton-mcp", "safety.json")
    if not explicit and not os.path.exists(path):
        return validate_safety_config({})
    with open(path, "r") as source:
        text = source.read(65537)
    if len(text) > 65536:
        raise ValueError("Safety configuration exceeds 64 KiB")
    return validate_safety_config(json.loads(text))


def read_port_file(directory):
    """Return (port, message) for the optional port.txt in ``directory``.

    A missing file yields (DEFAULT_PORT, None). A valid file holds one integer
    in MIN_PORT..MAX_PORT (surrounding whitespace and a UTF-8 BOM, as written
    by Notepad, are tolerated). Anything else falls back to DEFAULT_PORT. The
    message, when present, is meant for Live's Log.txt.
    """
    path = os.path.join(directory, PORT_FILE_NAME)
    if not os.path.exists(path):
        return DEFAULT_PORT, None
    fallback = "; using default port %d" % DEFAULT_PORT
    try:
        with open(path, "rb") as source:
            raw = source.read(65)
    except Exception as error:
        return DEFAULT_PORT, "Could not read %s (%s)%s" % (path, error, fallback)
    if len(raw) > 64:
        return DEFAULT_PORT, "Ignoring %s: file too large%s" % (path, fallback)
    text = raw.decode("utf-8-sig", "replace").strip()
    if not re.match(r"^[0-9]{1,5}$", text):
        return DEFAULT_PORT, "Ignoring %s: %r is not a port number%s" % (path, text, fallback)
    port = int(text)
    if port < MIN_PORT or port > MAX_PORT:
        return DEFAULT_PORT, "Ignoring %s: port %d outside %d..%d%s" % (
            path, port, MIN_PORT, MAX_PORT, fallback)
    return port, "Using port %d from %s" % (port, path)


# ── Status bar: one pt-BR line per action, in Live's own message area ───────
# Only commands that change the set are announced (reads would flicker), plus
# the progress of a resample capture. Labels are best effort: a name that
# cannot be read falls back to a number, and nothing here may raise.
STATUS_PREFIX = "◆ Claude: "
STATUS_MAX_CHARS = 120
STATUS_BROWSER_EXTENSIONS = (".adv", ".adg", ".amxd", ".vstpreset", ".aupreset", ".fxp", ".fxb",
                             ".agr", ".alc", ".als", ".asd")
STATUS_SONG_SETTINGS = {
    "metronome": "metrônomo", "overdub": "overdub", "arrangement_overdub": "overdub do arranjo",
    "scale_mode": "escala", "groove_amount": "groove", "swing_amount": "swing",
    "signature_numerator": "compasso", "signature_denominator": "compasso", "root_note": "tônica",
}
STATUS_MIXER_FIELDS = (("panning", "pan"), ("sends", "sends"), ("mute", "mute"), ("solo", "solo"),
                       ("exclusive_solo", "solo"), ("arm", "arm"))
STATUS_BATCH_NAMES = {
    "create_midi_track": "faixas", "create_audio_track": "faixas", "set_track_name": "nomes",
    "create_clip": "clips", "create_audio_clip": "áudio", "add_notes_to_clip": "notas", "modify_notes": "notas",
    "clear_notes_from_clip": "notas", "set_clip_name": "nomes", "set_arrangement_clip_name": "nomes",
    "set_tempo": "tempo", "set_song_settings": "ajustes do set", "fire_clip": "play", "stop_clip": "stop",
    "delete_clip": "clips", "load_instrument_or_effect": "devices", "load_browser_item": "devices",
    "duplicate_session_clip_to_arrangement": "arranjo", "duplicate_to_arrangement": "arranjo",
    "create_locator": "marcadores", "set_device_parameter": "parâmetros", "set_device_parameter_value": "parâmetros",
    "set_rack_chain": "racks", "edit_simpler": "Simpler", "move_device": "ordem dos devices",
    "delete_device": "devices", "edit_structure": "estrutura", "set_track_routing": "roteamento",
    "set_track_mixer": "mixer",
}
CAPTURE_STATUS = {
    "counting_in": "contagem antes de gravar...",
    "finishing": "captura gravada, parando o transporte...",
    "restoring": "restaurando o set...",
    "cancelled": "captura cancelada",
    "aborted": "captura interrompida; confira o set",
}


def status_line(text):
    """Prefix, flatten and cap a status text; None stays None."""
    if not text:
        return None
    flat = " ".join(str(text).split())
    line = STATUS_PREFIX + flat
    if len(line) > STATUS_MAX_CHARS:
        line = line[:STATUS_MAX_CHARS - 3].rstrip() + "..."
    return line


# The companion "Claude no Live" (tools/claude_no_live) paints the same lines in a
# coloured strip under its terminal. Each line goes to its local server as one UDP
# datagram carrying the companion's secret: fire and forget, never blocking Live's
# thread. No companion installed (no secret.txt), no datagram, no error.
STATUS_RELAY_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                                "ableton-mcp-jj", "terminal")
STATUS_RELAY_DEFAULT_PORT = 9879
STATUS_RELAY_KINDS = ("action", "progress", "done", "fail")
STATUS_RELAY_REFRESH_SECONDS = 30.0
STATUS_RELAY_MAX_TEXT = 300
STATUS_RELAY_MAX_BYTES = 2048


def status_relay_payload(text, kind, secret):
    """The datagram for one status line, or None when it cannot be built."""
    if not text or not secret:
        return None
    flat = " ".join(str(text).split())[:STATUS_RELAY_MAX_TEXT]
    if kind not in STATUS_RELAY_KINDS:
        kind = "action"
    data = json.dumps({"k": secret, "v": 1, "text": flat, "kind": kind}, ensure_ascii=False).encode("utf-8")
    return data if len(data) <= STATUS_RELAY_MAX_BYTES else None


def read_status_relay_target(directory):
    """(secret, port) of an installed companion, or None. Never raises."""
    import io
    try:
        with io.open(os.path.join(directory, "secret.txt"), "r", encoding="ascii") as source:
            secret = source.read(200).strip()
    except Exception:
        return None
    if len(secret) < 33 or not secret.startswith("k") or not secret.isalnum():
        return None
    port = STATUS_RELAY_DEFAULT_PORT
    try:
        with io.open(os.path.join(directory, "config.json"), "r", encoding="utf-8") as source:
            config = json.loads(source.read(65536))
        value = config.get("port") if isinstance(config, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and MIN_PORT <= value <= MAX_PORT:
            port = value
    except Exception:
        pass
    return secret, port


class StatusRelay(object):
    """Sends status lines to the companion; re-reads its secret and port now and then."""

    def __init__(self, directory=STATUS_RELAY_DIR, clock=None, socket_factory=None):
        self.directory = directory
        self.clock = clock or time.time
        self.socket_factory = socket_factory or (lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        self.sock = None
        self.target = None
        self.loaded_at = None

    def _target(self):
        now = self.clock()
        if self.loaded_at is None or now - self.loaded_at >= STATUS_RELAY_REFRESH_SECONDS:
            self.loaded_at = now
            self.target = read_status_relay_target(self.directory)
        return self.target

    def send(self, text, kind="action"):
        try:
            target = self._target()
            if target is None:
                return False
            payload = status_relay_payload(text, kind, target[0])
            if payload is None:
                return False
            if self.sock is None:
                sock = self.socket_factory()
                sock.setblocking(False)
                self.sock = sock
            self.sock.sendto(payload, ("127.0.0.1", target[1]))
            return True
        except Exception:
            return False

    def close(self):
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def status_browser_name(uri):
    """'query:Plugins#VST3:Arturia:Piano%20V3' -> 'Piano V3'; None when unreadable."""
    if not isinstance(uri, str) or not uri.strip():
        return None
    tail = uri.rsplit("#", 1)[-1].rsplit(":", 1)[-1]
    try:
        from urllib.parse import unquote
    except ImportError:  # pragma: no cover - Python 2 era Live
        from urllib import unquote
    name = unquote(tail).strip()
    base, ext = os.path.splitext(name)
    if ext.lower() in STATUS_BROWSER_EXTENSIONS:
        name = base.strip()
    return name or None


def _status_slot(params):
    index = params.get("clip_index", 0)
    if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
        return " (slot %d)" % (index + 1)
    return ""


def _status_count(value):
    return len(value) if isinstance(value, (list, tuple)) else None


def _status_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return "%g" % value


def status_batch_summary(commands):
    names = []
    for entry in commands if isinstance(commands, (list, tuple)) else ():
        kind = entry.get("type") if isinstance(entry, dict) else None
        if not isinstance(kind, str):
            continue
        name = STATUS_BATCH_NAMES.get(kind, kind.replace("_", " "))
        if name not in names:
            names.append(name)
    if not names:
        return ""
    shown = ", ".join(names[:3])
    return " (%s%s)" % (shown, ", +%d" % (len(names) - 3) if len(names) > 3 else "")


def status_message(command_type, params, track=None, device=None):
    """What a write command is about to do, in pt-BR; None for reads and unknowns.

    ``track(params)`` and ``device(params)`` return display labels (track name,
    (device name, parameter name)) or None; they are optional so the text can
    be built, and tested, without Live.
    """
    if not isinstance(command_type, str):
        return None
    p = params if isinstance(params, dict) else {}
    track_name = None
    if track is not None:
        try:
            track_name = track(p)
        except Exception:
            track_name = None
    if not track_name:
        index = p.get("track_index", 0)
        kind = p.get("track_type", "track")
        if kind == "master":
            track_name = "Main"
        elif isinstance(index, int) and not isinstance(index, bool) and index >= 0:
            track_name = ("return %d" if kind == "return" else "%d") % (index + 1)
        else:
            track_name = "?"
    on = " na faixa " + track_name
    of = " da faixa " + track_name
    slot = _status_slot(p)

    def device_label():
        names = None
        if device is not None:
            try:
                names = device(p)
            except Exception:
                names = None
        dev_name, param_name = names if isinstance(names, tuple) and len(names) == 2 else (None, None)
        if not dev_name:
            path = p.get("device_path")
            index = path[0] if isinstance(path, list) and path else p.get("device_index", 0)
            dev_name = "device %d" % (index + 1) if isinstance(index, int) and not isinstance(index, bool) else "device"
        return dev_name, param_name

    if command_type == "create_midi_track":
        return "criando uma faixa MIDI"
    if command_type == "create_audio_track":
        return "criando uma faixa de áudio"
    if command_type == "set_track_name":
        return "renomeando a faixa %s para %s" % (track_name, p.get("name", ""))
    if command_type == "create_clip":
        length = _status_number(p.get("length", 4.0))
        return "criando um clip%s%s%s" % (" de %s tempos" % length if length else "", on, slot)
    if command_type == "create_audio_clip":
        return "importando áudio" + on + slot
    if command_type == "add_notes_to_clip":
        count = _status_count(p.get("notes"))
        return "escrevendo %s%s%s" % ("%d notas" % count if count is not None else "notas", on, slot)
    if command_type == "clear_notes_from_clip":
        return "apagando as notas do clip" + on + slot
    if command_type in ("set_clip_name", "set_arrangement_clip_name"):
        where = slot if command_type == "set_clip_name" else " (arranjo)"
        return "renomeando um clip%s%s para %s" % (on, where, p.get("name", ""))
    if command_type == "set_tempo":
        tempo = _status_number(p.get("tempo"))
        return "mudando o tempo para %s BPM" % tempo if tempo else "mudando o tempo"
    if command_type == "fire_clip":
        return "tocando o clip" + on + slot
    if command_type == "stop_clip":
        return "parando o clip" + on + slot
    if command_type == "delete_clip":
        return "apagando o clip" + on + slot
    if command_type == "start_playback":
        return "dando play"
    if command_type == "stop_playback":
        return "parando o transporte"
    if command_type in ("load_instrument_or_effect", "load_browser_item"):
        name = status_browser_name(p.get("uri") if command_type == "load_instrument_or_effect" else p.get("item_uri"))
        return "carregando %s%s" % (name or "um item do browser", on)
    if command_type == "switch_to_arrangement_view":
        return "abrindo o Arrangement"
    if command_type == "set_current_song_time":
        beat = _status_number(p.get("time", 0.0))
        return "levando o cursor ao tempo %s" % beat if beat else "levando o cursor ao início"
    if command_type in ("duplicate_session_clip_to_arrangement", "duplicate_to_arrangement"):
        return "copiando o clip%s%s para o arranjo" % (of, slot)
    if command_type == "map_rack_magnitude":
        return "mapeando o macro %s%s" % (p.get("macro_name", "Magnitude"), on)
    if command_type == "create_locator":
        name = p.get("name")
        return "criando o marcador %s" % name if name else "criando um marcador"
    if command_type in ("set_device_parameter", "set_device_parameter_value"):
        dev_name, param_name = device_label()
        return "ajustando %s%s%s" % (param_name + " em " if param_name else "", dev_name, on)
    if command_type == "set_song_settings":
        parts = []
        for key in sorted(p):
            if key == "tempo":
                tempo = _status_number(p[key])
                label = "tempo %s BPM" % tempo if tempo else "tempo"
            else:
                label = STATUS_SONG_SETTINGS.get(key, key.replace("_", " "))
            if label not in parts:
                parts.append(label)
        return "ajustando o set: " + ", ".join(parts) if parts else "ajustando o set"
    if command_type == "jump_to_cue":
        cue = p.get("cue_index")
        return "indo para o marcador %d" % (cue + 1) if isinstance(cue, int) and not isinstance(cue, bool) else "indo para um marcador"
    if command_type == "stop_all_clips":
        return "parando todos os clips"
    if command_type == "modify_notes":
        count = _status_count(p.get("notes"))
        return "editando %s%s%s" % ("%d notas" % count if count is not None else "notas", on, slot)
    if command_type == "set_rack_chain":
        dev_name, _ = device_label()
        return "ajustando uma cadeia de %s%s" % (dev_name, on)
    if command_type == "edit_simpler":
        dev_name, _ = device_label()
        return "ajustando %s%s" % (dev_name, on)
    if command_type == "move_device":
        dev_name, _ = device_label()
        position = p.get("position")
        where = " para a posição %d" % (position + 1) if isinstance(position, int) and not isinstance(position, bool) else ""
        return "movendo %s%s%s" % (dev_name, where, on)
    if command_type == "delete_device":
        dev_name, _ = device_label()
        return "removendo %s%s" % (dev_name, of)
    if command_type == "edit_structure":
        action = p.get("action")
        scene = p.get("scene_index")
        scene_label = " %d" % (scene + 1) if isinstance(scene, int) and not isinstance(scene, bool) else ""
        texts = {
            "create_track": "criando uma faixa %s" % ("de áudio" if p.get("kind") == "audio" else "MIDI"),
            "create_scene": "criando uma cena",
            "duplicate_track": "duplicando a faixa " + track_name,
            "duplicate_scene": "duplicando a cena" + scene_label,
            "duplicate_clip": "duplicando o clip" + on + slot,
            "delete_track": "apagando a faixa " + track_name,
            "delete_scene": "apagando a cena" + scene_label,
            "delete_clip": "apagando o clip" + on + slot,
            "rename_track": "renomeando a faixa %s para %s" % (track_name, p.get("name", "")),
            "rename_scene": "renomeando a cena%s para %s" % (scene_label, p.get("name", "")),
            "rename_clip": "renomeando um clip%s%s para %s" % (on, slot, p.get("name", "")),
        }
        return texts.get(action, "mexendo na estrutura do set")
    if command_type == "set_track_routing":
        return "mudando o roteamento" + of
    if command_type == "set_track_mixer":
        parts = []
        if "volume_db" in p:
            db = p.get("volume_db")
            parts.append("volume %+.1f dB" % db if _status_number(db) else "volume")
        elif "volume" in p:
            parts.append("volume")
        for key, label in STATUS_MIXER_FIELDS:
            if key in p and label not in parts:
                value = p[key]
                parts.append(label + (" off" if value is False else ""))
        return "mixer%s: %s" % (of, ", ".join(parts)) if parts else "mexendo no mixer" + of
    if command_type == "batch_commands":
        commands = p.get("commands")
        count = _status_count(commands)
        return "aplicando um lote de %s%s" % ("%d ações" % count if count is not None else "ações",
                                             status_batch_summary(commands))
    if command_type == "undo":
        return "desfazendo a última ação"
    if command_type == "redo":
        return "refazendo"
    if command_type == "start_capture":
        return "preparando a captura da saída do Main para medir..."
    return None


_WAIT_FOR_TICK = object()


class DeferredOperation(object):
    """Owned by one request; advanced only from the bounded display callback."""
    def __init__(self, step, cleanup=None, max_ticks=50):
        self.step = step
        self.cleanup = cleanup
        self.max_ticks = max_ticks
        self.ticks = 0
        self.end_undo = None
        self.closed = False
        self.status_text = None   # the status-bar line shown when it started

    def poll(self):
        self.ticks += 1
        if self.ticks > self.max_ticks:
            raise CommandFailure("completion_timeout", "Host completion was not observed; outcome unknown; do not automatically retry")
        return self.step()

    def close(self, failed=False):
        if self.closed:
            return
        self.closed = True
        try:
            if self.cleanup:
                self.cleanup(failed)
        finally:
            if self.end_undo:
                self.end_undo()


class _CommandRequest(object):
    def __init__(self, command, deadline, client=None):
        self.client = client
        self.command = command
        self.deadline = deadline
        self.completed = threading.Event()
        self._lock = threading.Lock()
        self._state = "pending"
        self.response = None

    def begin(self):
        with self._lock:
            if self._state != "pending":
                return False
            if _command_clock() >= self.deadline:
                self._cancel("Timeout waiting for operation to complete")
                return False
            self._state = "running"
            return True

    def complete(self, response):
        with self._lock:
            if self._state == "running":
                self._state = "complete"
                self.response = response
                self.completed.set()

    def _cancel(self, message):
        if self._state in ("complete", "cancelled"):
            return
        if self._state == "running":
            message += "; operation started, outcome unknown; do not automatically retry"
        else:
            message += "; command not executed"
        self._state = "cancelled"
        self.response = {"status": "error", "message": message}
        self.completed.set()

    def cancel(self, message):
        with self._lock:
            self._cancel(message)


# ── Note validation (pure; no Live dependency so it can be unit-tested) ──────

# Defaults for fields a note dict may omit. release_velocity 64 is the MIDI
# standard "no release velocity" value and what Live itself writes.
NOTE_DEFAULTS = {
    "start_time": 0.0,
    "duration": 0.25,
    "velocity": 100.0,
    "mute": False,
    "probability": 1.0,
    "velocity_deviation": 0.0,
    "release_velocity": 64.0,
}

# Fields that only the modern add_new_notes API can store; the legacy
# set_notes tuple carries pitch/start/duration/velocity/mute only.
EXTENDED_NOTE_FIELDS = ("probability", "velocity_deviation", "release_velocity")


def _is_number(value):
    # bool is an int subclass; True as a velocity is a caller bug, not 1.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_finite(value):
    """False for NaN, +/-inf, and ints too large to convert to float."""
    try:
        value = float(value)
    except OverflowError:
        return False
    return value == value and value not in (float("inf"), float("-inf"))


def _short_repr(value, limit=40):
    """repr() for error messages that cannot itself fail or flood the log.

    Python 3.11+ refuses to repr ints with more than ~4300 digits.
    """
    try:
        text = repr(value)
    except Exception:
        return "<%s too large to display>" % type(value).__name__
    return text if len(text) <= limit else text[:limit] + "..."


def normalize_note_specs(notes):
    """Validate note dicts and fill defaults.

    Returns a list of dicts with exactly the keys pitch, start_time, duration,
    velocity, mute, probability, velocity_deviation, release_velocity.
    Unknown keys (e.g. note_id from get_clip_notes) are ignored.

    Raises ValueError naming the first offending note and field. Out-of-range
    values are rejected, never clamped: a silently corrected note is exactly
    the kind of agent/UI mismatch this is meant to prevent.
    """
    if not isinstance(notes, (list, tuple)):
        raise ValueError("notes must be a list of note objects")

    def fail(i, msg):
        raise ValueError("Invalid note at index %d: %s" % (i, msg))

    def number(i, note, key, lo=None, hi=None, lo_open=False):
        value = note.get(key, NOTE_DEFAULTS.get(key))
        if not _is_number(value):
            fail(i, "%s must be a number, got %s" % (key, _short_repr(value)))
        if not _is_finite(value):
            fail(i, "%s must be a finite number, got %s" % (key, _short_repr(value)))
        value = float(value)
        if lo is not None and (value <= lo if lo_open else value < lo):
            fail(i, "%s must be %s %s, got %s"
                 % (key, ">" if lo_open else ">=", lo, _short_repr(note.get(key))))
        if hi is not None and value > hi:
            fail(i, "%s must be <= %s, got %s" % (key, hi, _short_repr(note.get(key))))
        return value

    if len(notes) > 10000:
        raise ValueError("At most 10000 notes may be written per command")
    result = []
    for i, note in enumerate(notes):
        if not isinstance(note, dict):
            fail(i, "expected an object, got %s" % _short_repr(note))
        if "pitch" not in note:
            fail(i, "pitch is required")
        pitch = note["pitch"]
        # Ints need no conversion (a huge one simply fails the range check).
        # Floats are checked for finiteness before int(): int() raises its own
        # ValueError/OverflowError on NaN/inf, losing the index and field name.
        if not _is_number(pitch) or (
                isinstance(pitch, float)
                and (not _is_finite(pitch) or pitch != int(pitch))):
            fail(i, "pitch must be an integer, got %s" % _short_repr(pitch))
        pitch = int(pitch)
        if pitch < 0 or pitch > 127:
            fail(i, "pitch must be in 0..127, got %s" % _short_repr(pitch))

        mute = note.get("mute", NOTE_DEFAULTS["mute"])
        if isinstance(mute, bool):
            pass
        elif _is_number(mute) and mute in (0, 1):
            mute = bool(mute)
        else:
            fail(i, "mute must be a boolean, got %s" % _short_repr(mute))

        result.append({
            "pitch": pitch,
            "start_time": number(i, note, "start_time"),
            "duration": number(i, note, "duration", lo=0.0, lo_open=True),
            "velocity": number(i, note, "velocity", lo=0, hi=127),
            "mute": mute,
            "probability": number(i, note, "probability", lo=0, hi=1),
            "velocity_deviation": number(i, note, "velocity_deviation", lo=-127, hi=127),
            "release_velocity": number(i, note, "release_velocity", lo=0, hi=127),
        })
    return result


class ValidatedNotes(list):
    """Note dicts already run through normalize_note_specs, carrying the result.

    Built only by the batch_commands preflight (never from JSON), so the
    batch's add_notes_to_clip entries are not validated a second time.
    """
    def __init__(self, notes, specs):
        list.__init__(self, notes)
        self.specs = specs


def extended_fields_in(notes):
    """Extended field names the caller set explicitly on any note."""
    present = set()
    for note in notes:
        if isinstance(note, dict):
            for key in EXTENDED_NOTE_FIELDS:
                if key in note:
                    present.add(key)
    return sorted(present)


def step_sequencer_error(midi_clip_type):
    kind = ("a Step Sequencer clip" if midi_clip_type == 1
            else "not a standard MIDI clip")
    return ("Clip is %s (midi_clip_type=%s); notes written via the Live API "
            "are stored invisibly (not shown or played). Convert the clip to "
            "MIDI first." % (kind, midi_clip_type))


# ── Live Object Model introspection (developer probe; strictly read-only) ────
#
# lom_probe / lom_check_apis answer "what does this Live build expose?" with
# no side effects. Names are classified from class and instance dictionaries,
# so no method is ever called and no property getter runs unless values were
# requested explicitly. Paths are parsed from fixed roots, never evaluated.

LOM_PATH_ROOTS = ("song", "application")
LOM_MAX_PATH_LENGTH = 256
LOM_MAX_PATH_SEGMENTS = 24
LOM_PROBE_DEFAULT_ITEMS = 1000
LOM_PROBE_MAX_ITEMS = 2000
LOM_STRING_LIMIT = 256
LOM_TEXT_LIMIT = 200
LOM_MAX_TICKS = 120
LOM_TICK_BUDGET = .005
LOM_WORK_PER_TICK = 64
LOM_SCAN_DEFAULT_NODES = 2048
LOM_SCAN_MAX_NODES = 8192
LOM_SCAN_MAX_TRACKS = 128
LOM_SCAN_MAX_DEVICES = 64
LOM_SCAN_MAX_CHAINS = 32
LOM_SCAN_MAX_DEPTH = 4
LOM_SCAN_MAX_SLOTS = 256
LOM_MAX_EXTRA_CHECKS = 64
LOM_DOC_DEFAULT_CHARS = 300
LOM_DOC_MAX_CHARS = 1000
LOM_DOC_BUDGET = 40000
LOM_ROUTING_MAX_NAMES = 64
_LOM_ROOT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LOM_SEGMENT = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[([0-9]{1,6})\]")
_LOM_PUBLIC_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")
_LOM_LISTENER_NAME = re.compile(r"(?:add|remove)_\w+_listener\Z|\w+_has_listener\Z")
_LOM_MISSING = object()

# Owner -> class path under the Live module (Live.<Module>.<Class>[.<Nested>]).
LOM_API_CLASSES = {
    "Application": ("Application", "Application"),
    "Application.View": ("Application", "Application", "View"),
    "Browser": ("Browser", "Browser"),
    "Song": ("Song", "Song"),
    "Song.View": ("Song", "Song", "View"),
    "Track": ("Track", "Track"),
    "Track.View": ("Track", "Track", "View"),
    "ClipSlot": ("ClipSlot", "ClipSlot"),
    "Clip": ("Clip", "Clip"),
    "PluginDevice": ("PluginDevice", "PluginDevice"),
    "RackDevice": ("RackDevice", "RackDevice"),
}

# (owner, attribute, note). The first block is the plan's LOM checklist.
LOM_API_CHECKS = (
    ("Song", "move_device", "move a device to another position"),
    ("Track", "delete_device", "delete a device by index"),
    ("Track", "create_midi_clip", "create an Arrangement MIDI clip"),
    ("Track", "take_lanes", "comping take lanes"),
    ("PluginDevice", "presets", "plugin preset list"),
    ("PluginDevice", "selected_preset_index", "plugin preset selection"),
    ("Browser", "colors", "browser collections (colour tags)"),
    ("Browser", "preview_item", "browser audition"),
    ("Clip", "automation_envelope", "clip automation envelopes"),
    ("Song", "capture_midi", "Capture MIDI"),
    ("Song", "tap_tempo", "tap tempo"),
    ("Song", "undo", "undo"),
    ("Song", "redo", "redo"),
    ("Track", "insert_device", "insert a device by name at an index"),
    ("Song", "is_modified", "unsaved-changes flag"),
    # Capture design (plan 1.1): record the Master on a Resampling track.
    ("ClipSlot", "fire", "launch/record; docstring shows record_length / launch quantization"),
    ("ClipSlot", "is_recording", "slot recording state"),
    ("Clip", "is_recording", "clip recording state"),
    ("Clip", "sample_length", "recorded sample length"),
    ("Song", "start_time", "playback start position"),
    ("Song", "back_to_arranger", "Back to Arrangement state"),
    ("Song", "record_mode", "Arrangement record"),
    ("Song", "count_in_duration", "metronome count-in"),
    ("Track", "available_input_routing_types", "input routes; names listed under input_routing"),
    # Further APIs the plan depends on.
    ("Song", "can_undo", "undo availability"),
    ("Song", "can_redo", "redo availability"),
    ("Song", "re_enable_automation", "re-enable overridden automation"),
    ("Song", "create_return_track", "create a return track"),
    ("Song", "delete_return_track", "delete a return track"),
    ("Song", "trigger_session_record", "session record"),
    ("Song", "capture_and_insert_scene", "capture playing clips into a scene"),
    ("Song", "set_or_delete_cue", "toggle a locator at the playhead"),
    ("Song.View", "select_device", "select a device"),
    ("Track", "create_audio_clip", "create an Arrangement audio clip"),
    ("Track", "duplicate_clip_to_arrangement", "copy a clip into the Arrangement"),
    ("Track", "delete_clip", "delete an Arrangement clip"),
    ("Track.View", "device_insert_mode", "where browser loads insert devices"),
    ("ClipSlot", "create_audio_clip", "create a Session audio clip"),
    ("Clip", "file_path", "audio clip sample path"),
    ("Clip", "clear_envelope", "clear one clip envelope"),
    ("Clip", "apply_note_modifications", "ID-preserving note edits"),
    ("RackDevice", "insert_chain", "insert a rack chain"),
    ("RackDevice", "copy_pad", "copy a drum pad"),
    ("RackDevice", "store_variation", "rack macro variations"),
    ("Browser", "stop_preview", "stop browser audition"),
    ("Browser", "hotswap_target", "hot-swap target"),
    ("Application", "open_dialog_count", "modal dialogs block the Remote Script"),
    ("Application", "press_current_dialog_button", "dismiss a modal dialog"),
    ("Application.View", "show_view", "switch the visible view"),
)


def lom_text(value, limit=LOM_TEXT_LIMIT):
    """str() that cannot fail and stays bounded."""
    try:
        text = str(value)
    except Exception:
        text = "<unprintable %s>" % type(value).__name__
    return text if len(text) <= limit else text[:limit] + "..."


def lom_error_text(error):
    return lom_text("%s: %s" % (type(error).__name__, lom_text(error)))


def lom_class_label(klass):
    module = getattr(klass, "__module__", None)
    name = getattr(klass, "__qualname__", None) or getattr(klass, "__name__", "?")
    label = name if module in (None, "builtins") else "%s.%s" % (module, name)
    return lom_text(label, 128)


def lom_describe_type(value):
    klass = type(value)
    mro = getattr(klass, "__mro__", (klass,))
    return {"class": lom_class_label(klass), "mro": [lom_class_label(k) for k in mro[:16]]}


def parse_lom_path(path):
    """Split 'song.tracks[0].devices[1]' into ('song', [segments]).

    Only a fixed root, public attribute names and nonnegative integer indices
    are accepted. Nothing is evaluated.
    """
    if not isinstance(path, str) or not 1 <= len(path) <= LOM_MAX_PATH_LENGTH:
        raise ValueError("path must be a string of 1..%d characters" % LOM_MAX_PATH_LENGTH)
    root = _LOM_ROOT.match(path)
    if root is None or root.group(0) not in LOM_PATH_ROOTS:
        raise ValueError("path must start with one of: " + ", ".join(LOM_PATH_ROOTS))
    segments = []
    position = root.end()
    while position < len(path):
        match = _LOM_SEGMENT.match(path, position)
        if match is None:
            raise ValueError("Unsupported path syntax at offset %d; only .attribute and [index] are accepted" % position)
        name, index = match.group(1), match.group(2)
        if name is not None:
            if name.startswith("_"):
                raise ValueError("Private or special names are refused: " + name)
            segments.append(("attribute", name))
        else:
            segments.append(("index", int(index)))
        if len(segments) > LOM_MAX_PATH_SEGMENTS:
            raise ValueError("path has more than %d segments" % LOM_MAX_PATH_SEGMENTS)
        position = match.end()
    return root.group(0), segments


def format_lom_path(root, segments):
    text = root
    for kind, value in segments:
        text += "." + value if kind == "attribute" else "[%d]" % value
    return text


def _lom_is_data_descriptor(raw):
    klass = type(raw)
    return hasattr(klass, "__set__") or hasattr(klass, "__delete__")


def _lom_class_namespace_lookup(klass, name):
    try:
        mro = klass.__mro__
    except Exception:
        return _LOM_MISSING
    for base in mro:
        namespace = getattr(base, "__dict__", None)
        try:
            if namespace is not None and name in namespace:
                return namespace[name]
        except Exception:
            continue
    return _LOM_MISSING


def lom_static_lookup(obj, name):
    """Locate name as getattr would, without running getters or __getattr__.

    Returns (where, raw) with where in ("class", "instance", None). Data
    descriptors (properties) on the class win over the instance dictionary,
    as in normal attribute lookup.
    """
    class_raw = _lom_class_namespace_lookup(type(obj), name)
    if class_raw is not _LOM_MISSING and _lom_is_data_descriptor(class_raw):
        return "class", class_raw
    try:
        instance_dict = object.__getattribute__(obj, "__dict__")
    except Exception:
        instance_dict = None
    if isinstance(instance_dict, dict) and name in instance_dict:
        return "instance", instance_dict[name]
    if class_raw is not _LOM_MISSING:
        return "class", class_raw
    return None, None


def lom_raw_kind(raw, from_class):
    """property | callable | type | value; callable() never invokes anything."""
    if from_class and _lom_is_data_descriptor(raw):
        return "property"
    if isinstance(raw, type):
        return "type"
    if isinstance(raw, (staticmethod, classmethod)) or callable(raw):
        return "callable"
    return "value"


def lom_member_raw(obj, name):
    """(kind, raw descriptor) for name on an instance; nothing is invoked."""
    where, raw = lom_static_lookup(obj, name)
    return ("unresolved", None) if where is None else (lom_raw_kind(raw, where == "class"), raw)


def lom_member_kind(obj, name):
    return lom_member_raw(obj, name)[0]


def lom_class_member_raw(klass, name):
    raw = _lom_class_namespace_lookup(klass, name)
    return ("unresolved", None) if raw is _LOM_MISSING else (lom_raw_kind(raw, True), raw)


def lom_class_member_kind(klass, name):
    return lom_class_member_raw(klass, name)[0]


def lom_doc(raw, limit):
    """Whitespace-collapsed, truncated __doc__ of a class member.

    Reading __doc__ of a function or property object never calls it; Live's
    Boost.Python functions put their Python signature at the start.
    """
    if limit <= 0:
        return None
    try:
        doc = raw.__doc__
    except Exception:
        return None
    if not isinstance(doc, str):
        return None
    text = " ".join(doc.split())
    if not text:
        return None
    return text if len(text) <= limit else text[:limit] + "..."


def lom_is_sequence(value):
    if isinstance(value, (str, bytes, bytearray, dict, type)):
        return False
    if isinstance(value, (list, tuple)):
        return True
    klass = type(value)
    return hasattr(klass, "__len__") and hasattr(klass, "__getitem__")


def lom_record_value(report, name, value):
    """File one property value: primitives as values, sequences as lengths,
    anything else by class name. Never iterates or calls the value."""
    if value is None or isinstance(value, bool):
        report["values"][name] = value
    elif isinstance(value, int):
        report["values"][name] = int(value)
        if type(value) is not int:  # Live enums subclass int
            report["enums"][name] = {"type": lom_class_label(type(value)), "label": lom_text(value, 64)}
    elif isinstance(value, float):
        number = float(value)
        if math.isnan(number) or math.isinf(number):
            report["values"][name] = None
            report["non_finite"][name] = repr(number)
        else:
            report["values"][name] = number
    elif isinstance(value, str):
        report["values"][name] = value[:LOM_STRING_LIMIT]
        if len(value) > LOM_STRING_LIMIT:
            report["truncated_strings"].append(name)
    elif lom_is_sequence(value):
        report["lengths"][name] = len(value)
    else:
        report["objects"][name] = lom_class_label(type(value))


def lom_live_module():
    try:
        import Live
    except Exception:
        return None
    return Live


def lom_live_class(live, dotted):
    """Live.<Module>.<Class>[.<Nested>] or None, without touching instances."""
    if live is None:
        return None
    module = getattr(live, dotted[0], None)
    current = getattr(module, dotted[1], None) if module is not None else None
    for name in dotted[2:]:
        if not isinstance(current, type):
            return None
        current = _lom_class_namespace_lookup(current, name)
    return current if isinstance(current, type) else None


def lom_matches_owner(owner, node_kind, obj, live_class):
    if owner in ("ClipSlot", "Clip"):
        return node_kind == owner
    if node_kind != "Device":
        return False
    if live_class is not None:
        try:
            if isinstance(obj, live_class):
                return True
        except Exception:
            pass
    return type(obj).__name__ == owner


# ── batch_commands: several edits, one round-trip, one undo step ─────────────
#
# * Preflight: before any entry runs, every entry must name a batchable
#   command, pass the current safety policy and have statically valid params
#   (required/unknown fields, types and ranges, note specs). One failure
#   rejects the whole batch and nothing executes. Live state (does the slot
#   hold a clip? is the identity current?) is checked when the entry runs,
#   because earlier entries may create that state.
# * One tick: Live closes an open undo step when a display tick ends (seen on
#   Live 12.2.2: a batch spread over two ticks became two undo steps). So the
#   batch opens its own begin/end pair (_execute_command does not) and runs
#   every entry's mutation inside it, in order, in one main-thread call. Each
#   entry sees what earlier ones created at once (a new track in song.tracks,
#   a new clip in its slot), as the handlers' own creation checks require.
#   Every batchable command mutates synchronously; commands that need a tick
#   between mutation and the next step (browser loads, locators, transport)
#   are not batchable.
# * Verification: the deferred part of verified writes (set_tempo,
#   set_track_mixer, edit_structure, ...) is polled on later ticks, after the
#   undo step closed. A failed check rolls its entry back on that later tick,
#   which may become a separate undo step; the report then says the undo
#   layout is unknown. Two verified writes to one target in a batch are
#   refused, since the earlier one's check would see the later value.
# * Failure: a synchronous failure stops the batch (stop_on_error), and
#   always after a failure whose rollback is incomplete or whose outcome is
#   unknown. Completed entries are not rolled back automatically. A batch
#   cancelled while verifying writes nothing more: its entries stay applied,
#   unverified, inside the one undo step.

BATCH_MAX_COMMANDS = 64
# Notes one batch may validate and write, bounding Live's main-thread time.
BATCH_MAX_NOTES = 100000
# Generous; the request deadline (LONG_COMMAND_TIMEOUT) is the real bound.
BATCH_MAX_TICKS = 4000
BATCH_TEXT_LIMIT = 256
BATCH_MESSAGE_LIMIT = 300
BATCH_SUMMARY_FIELDS = 8
# MCP tool names that send a differently named Remote Script command.
BATCH_COMMAND_ALIASES = {"duplicate_to_arrangement": "duplicate_session_clip_to_arrangement"}
# Failure codes after which the set's state is not known to be clean.
BATCH_UNCERTAIN_CODES = ("completion_timeout", "ownership_unknown", "delete_unverified",
                         "rollback_failed", "rollback_incomplete")
NOTE_EDIT_FIELDS = frozenset(NOTE_DEFAULTS) | frozenset(("pitch", "note_id"))
# Undo/redo scan clip slots for recording; more tracks than this is refused.
UNDO_SCAN_MAX_TRACKS = 1024


def _batch_index(value, key):
    strict_index(value, key)


def _batch_insert_index(value, key):
    if isinstance(value, bool) or not isinstance(value, int) or value < -1:
        raise ValueError(key + " must be an integer >= -1 (-1 appends)")


def _batch_text(value, key):
    if not isinstance(value, str) or len(value) > BATCH_TEXT_LIMIT:
        raise ValueError("%s must be a string of at most %d characters" % (key, BATCH_TEXT_LIMIT))


def _batch_token(value, key):
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise ValueError(key + " must be an identity string read from Live")


def _batch_bool(value, key):
    if type(value) is not bool:
        raise ValueError(key + " must be a JSON boolean")


def _batch_number(low=None, high=None):
    return lambda value, key: finite_number(value, key, low, high)


def _batch_choice(*choices):
    def check(value, key):
        if not isinstance(value, str) or value not in choices:
            raise ValueError(key + " must be one of: " + ", ".join(choices))
    return check


def _batch_device_path(value, key):
    if not isinstance(value, list) or not value or len(value) > 9 or len(value) % 2 == 0:
        raise ValueError("device_path must be an odd-length list of device/chain indices, at most 9")
    for item in value:
        strict_index(item, key)


def _batch_volume_db(value, key):
    if not (isinstance(value, str) and value in ("-inf", "silence")):
        finite_number(value, key)


def _batch_sends(value, key):
    if not isinstance(value, dict) or len(value) > 64:
        raise ValueError("sends must be an object with at most 64 indices")
    for index, level in value.items():
        if not isinstance(index, str) or not index.isdigit():
            raise ValueError("Send keys must be decimal indices")
        finite_number(level, "send")


# Static checks by field name; a field means the same in every batchable command.
BATCH_FIELD_CHECKS = {
    "track_index": _batch_index, "clip_index": _batch_index, "device_index": _batch_index,
    "parameter_index": _batch_index, "scene_index": _batch_index, "destination_index": _batch_index,
    "position": _batch_index,
    "index": _batch_insert_index,
    "track_type": _batch_choice("track", "return", "master"),
    "target_id": _batch_token, "clip_id": _batch_token, "device_id": _batch_token,
    "parameter_id": _batch_token, "scene_id": _batch_token, "destination_slot_id": _batch_token,
    "name": _batch_text, "expected_track_name": _batch_text, "expected_class": _batch_text,
    "display_value": _batch_text,
    "length": _batch_number(.001, 65536), "clip_length": _batch_number(.001, 65536),
    "destination_time": _batch_number(0, 1e9), "tempo": _batch_number(20, 999),
    "value": _batch_number(), "volume": _batch_number(), "panning": _batch_number(),
    "volume_db": _batch_volume_db, "sends": _batch_sends, "device_path": _batch_device_path,
    "mute": _batch_bool, "solo": _batch_bool, "arm": _batch_bool, "exclusive_solo": _batch_bool,
    "kind": _batch_choice("midi", "audio"),
    "action": _batch_choice(*sorted(STRUCTURE_ACTIONS)),
    "location": _batch_choice("session", "arrangement"),
}


def _batch_check_add_notes(params):
    return ValidatedNotes(params["notes"], normalize_note_specs(params["notes"]))


def _batch_check_note_edits(params):
    edits = params["notes"]
    if not isinstance(edits, list) or not 1 <= len(edits) <= 10000:
        raise ValueError("notes must contain 1..10000 ID-addressed edits")
    seen = set()
    for position, edit in enumerate(edits):
        try:
            if not isinstance(edit, dict):
                raise ValueError("must be an object")
            note_id = strict_index(edit.get("note_id"), "note_id")
            if note_id in seen:
                raise ValueError("duplicate note_id %d" % note_id)
            seen.add(note_id)
            if set(edit) - NOTE_EDIT_FIELDS:
                raise ValueError("unknown note field " + ", ".join(sorted(set(edit) - NOTE_EDIT_FIELDS)))
            fields = dict((key, value) for key, value in edit.items() if key != "note_id")
            if not fields:
                raise ValueError("no changed fields")
            probe = {"pitch": 0}
            probe.update(fields)
            normalize_note_specs([probe])
        except ValueError as error:
            raise ValueError("Note edit %d: %s" % (position, str(error).replace("Invalid note at index 0: ", "")))
    return len(edits)


def _batch_check_song_settings(params):
    if not params:
        raise ValueError("No song setting requested")
    for key, value in params.items():
        song_setting_value(key, value)


def _batch_check_mixer(params):
    if "volume" in params and "volume_db" in params:
        raise ValueError("Specify volume or volume_db, not both")
    if params.get("exclusive_solo"):
        # It also writes solo on unnamed tracks, which another entry may target.
        raise ValueError("exclusive_solo is not batchable; call set_track_mixer on its own")
    if not (set(params) & {"volume", "volume_db", "panning", "mute", "solo", "arm"} or params.get("sends")):
        raise ValueError("No mixer changes requested")


def _batch_check_parameter_value(params):
    if ("value" in params) == ("display_value" in params):
        raise ValueError("Give exactly one of value or display_value")


def _batch_check_move_device(params):
    if len(params.get("device_path", [0])) > 1:
        raise ValueError(RACK_MOVE_REFUSAL)


# Identity fields each edit_structure action needs (the handler requires them too).
STRUCTURE_REQUIRED_FIELDS = {
    "create_track": (), "create_scene": (),
    "duplicate_track": ("target_id",), "delete_track": ("target_id",), "rename_track": ("target_id", "name"),
    "duplicate_scene": ("scene_index", "scene_id"), "delete_scene": ("scene_index", "scene_id"),
    "rename_scene": ("scene_index", "scene_id", "name"),
    "delete_clip": ("target_id", "clip_index", "clip_id"),
    "rename_clip": ("target_id", "clip_index", "clip_id", "name"),
    "duplicate_clip": ("target_id", "clip_index", "clip_id", "destination_index", "destination_slot_id"),
}


def _batch_check_structure(params):
    missing = [key for key in STRUCTURE_REQUIRED_FIELDS[params["action"]] if key not in params]
    if missing:
        raise ValueError("%s requires %s" % (params["action"], ", ".join(missing)))


_BATCH_CLIP = ("track_index", "clip_index")
# command: (required fields, other accepted fields, extra static check).
# An extra check may return how many notes the entry writes, or the
# validated notes themselves (ValidatedNotes).
BATCH_COMMAND_SPECS = {
    # Every entry mutates synchronously, in the batch's one tick.
    # Plain edits: nothing left to check afterwards.
    "create_midi_track": ((), ("index",), None),
    "create_audio_track": ((), ("index",), None),
    "set_track_name": (("track_index", "name"), (), None),
    "create_clip": (_BATCH_CLIP, ("length",), None),
    "add_notes_to_clip": (_BATCH_CLIP + ("notes",), (), _batch_check_add_notes),
    "clear_notes_from_clip": (_BATCH_CLIP, (), None),
    "set_clip_name": (_BATCH_CLIP + ("name",), (), None),
    "set_arrangement_clip_name": (_BATCH_CLIP + ("name",), (), None),
    "delete_clip": (_BATCH_CLIP, (), None),
    "duplicate_session_clip_to_arrangement": (_BATCH_CLIP + ("destination_time",), (), None),
    "set_device_parameter": (("track_index", "device_index", "parameter_index", "value"), (), None),
    # Verified writes: their readback check runs on a later display tick.
    "set_tempo": (("tempo",), (), None),
    "set_song_settings": ((), SONG_SETTING_FIELDS, _batch_check_song_settings),
    "set_track_mixer": (("target_id",), MIXER_EDIT_FIELDS, _batch_check_mixer),
    "set_device_parameter_value": (("target_id", "device_id", "parameter_index", "parameter_id"),
                                   DEVICE_PARAMETER_EDIT_FIELDS, _batch_check_parameter_value),
    "modify_notes": (("target_id", "location", "clip_index", "clip_id", "notes"),
                     ("track_index", "track_type", "expected_track_name"), _batch_check_note_edits),
    "edit_structure": (("action",), STRUCTURE_FIELDS, _batch_check_structure),
    "move_device": (("target_id", "device_id", "position"), MOVE_DEVICE_FIELDS, _batch_check_move_device),
    "delete_device": (("target_id", "device_id"), DEVICE_SELECTOR_FIELDS, None),
}


def batch_entry_check(command_type, params):
    """Validate one batch entry without touching Live; return (params to run, notes it writes)."""
    required, accepted, extra = BATCH_COMMAND_SPECS[command_type]
    unknown = set(params) - set(required) - set(accepted)
    if unknown:
        raise ValueError("Unknown field(s): " + ", ".join(sorted(unknown)))
    missing = [key for key in required if key not in params]
    if missing:
        raise ValueError("Missing required field(s): " + ", ".join(missing))
    for key, value in params.items():
        check = BATCH_FIELD_CHECKS.get(key)
        if check is not None:
            check(value, key)
    result = extra(params) if extra is not None else None
    if isinstance(result, ValidatedNotes):
        return dict(params, notes=result), len(result)
    return params, result or 0


def batch_verified_targets(command_type, params):
    """What a verified entry writes, as comparable keys (identities or the song).

    Its readback check runs after the whole batch, so a later entry writing
    the same target would make it fail and roll back. Writes through
    index-addressed commands cannot be matched to identities and are not listed.
    """
    if command_type == "set_tempo":
        return [("song", "tempo")]
    if command_type == "set_song_settings":
        return [("song", key) for key in params]
    if command_type == "set_track_mixer":
        target = params["target_id"]
        keys = [(target, "volume" if key == "volume_db" else key)
                for key in ("volume", "volume_db", "panning", "mute", "solo", "arm") if key in params]
        return keys + [(target, "send", index) for index in params.get("sends", {})]
    if command_type == "set_device_parameter_value":
        return [(params["parameter_id"], "value")]
    if command_type == "modify_notes":
        return [(params["clip_id"], "note", edit["note_id"]) for edit in params["notes"]]
    if command_type == "edit_structure" and params["action"].startswith("rename_"):
        owner = {"rename_scene": "scene_id", "rename_clip": "clip_id"}.get(params["action"], "target_id")
        return [(params[owner], "name")]
    if command_type in ("move_device", "delete_device"):
        # The later check of a move needs the device still on its track, and a
        # delete needs it gone: one device is moved or deleted once per batch.
        return [(params["device_id"], "device")]
    return []


def batch_summary(result):
    """A few scalar fields of a command result: lists become counts, objects are dropped."""
    out = {}
    if not isinstance(result, dict):
        return out
    for key, value in result.items():
        if len(out) >= BATCH_SUMMARY_FIELDS:
            break
        key = str(key)
        if value is None or isinstance(value, bool):
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = value if _is_finite(value) else None
        elif isinstance(value, str):
            out[key] = value[:64]
        elif isinstance(value, (list, tuple)):
            out[key + "_count"] = len(value)
    return out


def batch_error(response):
    """Compact error record of a failed entry, keeping its rollback status."""
    error = response.get("error") or {}
    details = error.get("details") or {}
    out = {"code": error.get("code", "execution_failed"),
           "message": str(response.get("message", ""))[:BATCH_MESSAGE_LIMIT]}
    for key in ("rollback_complete", "rollback_requested"):
        if isinstance(details.get(key), bool):
            out[key] = details[key]
    if details.get("cleanup_error"):
        out["cleanup_error"] = str(details["cleanup_error"])[:BATCH_MESSAGE_LIMIT]
    return out


def index_ranges(indices):
    """[0, 1, 2, 5] -> '0-2, 5'."""
    parts, start, previous = [], None, None
    for index in list(indices) + [None]:
        if start is not None and (index is None or index != previous + 1):
            parts.append(str(start) if start == previous else "%d-%d" % (start, previous))
            start = None
        if index is not None and start is None:
            start = index
        previous = index
    return ", ".join(parts)


class _BatchRun(object):
    """Applies preflighted batch entries in one main-thread call, then verifies them.

    apply() runs every entry's mutation in order inside one begin/end undo
    pair, all within the caller's display tick. verify() polls the deferred
    readback checks of verified writes on later ticks, after that undo step
    has closed; it is the step of the DeferredOperation the batch returns.
    """

    def __init__(self, script, entries, stop_on_error):
        self.script = script
        self.entries = entries
        self.stop_on_error = stop_on_error
        self.records = [None] * len(entries)
        self.pending = []
        self.stopped = False
        self.grouped = False
        self.undo_error = None
        self.late = []
        self.ticks = 0
        self.apply_ms = None
        self.started = _command_clock()

    def apply(self):
        song = self.script._song
        begin = getattr(song, "begin_undo_step", None)
        end = getattr(song, "end_undo_step", None)
        self.grouped = callable(begin) and callable(end)
        if self.grouped:
            begin()  # if this raises, nothing ran and the caller reports the error
        try:
            for index, (command_type, params) in enumerate(self.entries):
                if self.stopped:
                    break
                response = self.script._execute_command_body({"type": command_type, "params": params})
                result = response.get("result")
                if response.get("status") != "success":
                    self._record_error(index, response, "apply")
                elif isinstance(result, DeferredOperation):
                    self.pending.append((index, result))
                else:
                    self._record_ok(index, result)
        finally:
            if self.grouped:
                try:
                    end()
                except Exception as error:
                    self.undo_error = str(error)[:BATCH_MESSAGE_LIMIT]
            self.apply_ms = round((_command_clock() - self.started) * 1000.0, 1)

    def verify(self):
        self.ticks += 1
        waiting = []
        for index, operation in self.pending:
            if not self._settle(index, operation):
                waiting.append((index, operation))
        self.pending = waiting
        return _WAIT_FOR_TICK if waiting else self.finish()

    def _settle(self, index, operation):
        """Poll one check, mirroring _advance_operation; True once it settled."""
        try:
            result = operation.poll()
            if result is _WAIT_FOR_TICK:
                return False
            operation.close()
            self._record_ok(index, result)
        except Exception as error:
            # The entry's own rollback (if any) runs now, on a later tick.
            response = self.script._command_error_response(self.entries[index][0], error)
            try:
                operation.close(failed=True)
            except Exception as cleanup_error:
                response["error"]["details"]["cleanup_error"] = str(cleanup_error)
                response["error"]["details"]["rollback_complete"] = False
            self._record_error(index, response, "verify")
        return True

    def cleanup(self, failed):
        """Cancelled or timed out while verifying: close the checks without rolling back.

        The writes ran inside the batch's one undo step. A rollback now would
        land on a later tick, outside it, so the entries stay applied (unverified).
        """
        pending, self.pending = self.pending, []
        for index, operation in pending:
            try:
                operation.close(failed=False)
            except Exception as error:
                self.script._log_command_error("Batch check cleanup failed", error)

    def _record_ok(self, index, result):
        self.records[index] = {"index": index, "type": self.entries[index][0], "status": "ok",
                               "result": batch_summary(result)}

    def _record_error(self, index, response, phase):
        error = batch_error(response)
        error["phase"] = phase
        self.records[index] = {"index": index, "type": self.entries[index][0], "status": "error", "error": error}
        if phase == "verify":
            self.late.append(index)
        elif self.stop_on_error or error.get("rollback_complete") is False or error["code"] in BATCH_UNCERTAIN_CODES:
            self.stopped = True

    def _undo_layout(self, changed):
        """(expected undo steps or None when unknown, advice); never claims more than is known."""
        if not changed:
            return 0, "Nothing was changed; do not call undo (it would revert an earlier, unrelated action)"
        if not self.grouped:
            return None, "This host has no begin/end_undo_step, so each change may be its own undo step; inspect the set before undoing"
        if self.undo_error:
            return None, "Closing the batch's undo step failed (%s); inspect the set before undoing" % self.undo_error
        if self.late:
            return None, ("Command(s) %s failed their check after the batch ran and were rolled back on a later "
                          "tick, which may be a separate undo step; inspect the set before undoing" % index_ranges(self.late))
        return 1, ("Expected one undo step: every change ran in one tick inside one begin/end pair. Live usually "
                   "keeps that as one step, but it is not verified; check get_undo_state or Live's Edit menu")

    def finish(self):
        records = [record or {"index": i, "type": self.entries[i][0], "status": "not_run"}
                   for i, record in enumerate(self.records)]
        applied = [r["index"] for r in records if r["status"] == "ok"]
        failed = [r["index"] for r in records if r["status"] == "error"]
        partial = [i for i in failed if records[i]["error"].get("rollback_complete") is False]
        steps, advice = self._undo_layout(bool(applied or partial or self.late))
        if partial:
            advice += ". Command(s) %s left partial changes" % index_ranges(partial)
        report = {"ok": not failed and not self.undo_error, "count": len(records), "applied": applied,
                  "failed": failed, "not_run": [r["index"] for r in records if r["status"] == "not_run"],
                  "single_tick": not self.late, "undo_grouped": self.grouped and not self.undo_error,
                  "expected_undo_steps": steps, "undo": advice, "apply_ms": self.apply_ms,
                  "elapsed_ms": round((_command_clock() - self.started) * 1000.0, 1),
                  "ticks_waited": self.ticks, "results": records}
        if report["ok"]:
            return report
        stops = [i for i in failed if records[i]["error"]["phase"] == "apply"]
        if not failed:
            message = "Batch ran, but closing its undo step failed: " + self.undo_error
        elif self.stopped and stops:
            last = records[stops[-1]]
            message = "Batch stopped at command %d (%s): %s" % (last["index"], last["type"], last["error"]["message"])
            others = [i for i in failed if i != stops[-1]]
            if others:
                message += " (other failures: %s)" % index_ranges(others)
        else:
            first = records[failed[0]]
            message = "Batch finished with %d failed command(s) (%s); first: command %d (%s): %s" % (
                len(failed), index_ranges(failed), first["index"], first["type"], first["error"]["message"])
        message += ". Applied: %s. %s." % (index_ranges(applied) or "none", advice)
        raise CommandFailure("batch_failed", message, report)


# ── Resample capture (item 1.1, docs/design-captura.md) ──────────────────────
#
# Live's API cannot render audio, so a capture records the Main output inside
# Live: a temporary audio track with input "Resampling" records into its first
# Session slot (ClipSlot.fire(record_length=...)) while the transport plays the
# Arrangement from start_beat. Arrangement Record stays off, so no other track,
# armed or auto-armed (Track.implicit_arm), can record anything.
#
# A capture outlives any request deadline, so it is a job advanced from
# update_display() rather than one DeferredOperation. Its teardown (stop, delete
# the temporary track, compare-and-set restore of what the setup changed) runs
# here, so Live restores itself even if the MCP server goes away.
#
# Based on ideas and tests from PR ahujasid/ableton-mcp#143 (Erik Jacobs, MIT):
# the Resampling lookup, monitoring Off, the arrangement-end default and the
# teardown on disconnect. The state machine, preconditions and restore are new.

CAPTURE_TRACK_PREFIX = "MCP Resample"
# The ears analysis reads at most ~62.5 s of 48 kHz stereo; longer takes are refused.
CAPTURE_MAX_SECONDS = 60.0
CAPTURE_MAX_TAIL_BEATS = 64.0
CAPTURE_MAX_TRACKS = 1024
CAPTURE_MAX_SLOTS = 256
CAPTURE_METHODS = ("slot", "session_record")
CAPTURE_START_FIELDS = frozenset(("start_beat", "end_beat", "tail_beats", "return_to_arrangement", "method"))
CAPTURE_TERMINAL_STATES = ("done", "failed", "cancelled", "aborted")
CAPTURE_SETUP_TICKS = 80       # start_capture request budget (setup + rollback)
CAPTURE_CANCEL_TICKS = 80      # cancel_capture waits for the teardown
CAPTURE_REPORT_TICKS = 10      # ticks start_capture waits for count-in/recording after firing
CAPTURE_STOP_TICKS = 30        # ticks the teardown waits for the transport to stop
CAPTURE_SETTLE_TICKS = 10      # ticks the teardown waits for the stopped playhead to stop moving
CAPTURE_START_GRACE_S = 5.0    # recording must begin within count-in + this
CAPTURE_STALL_S = 2.0          # playhead frozen this long while playing
CAPTURE_POSITION_TOLERANCE = 0.05  # beats
CAPTURE_MONITOR_OFF = 2
CAPTURE_COUNT_IN_BARS = {0: 0, 1: 1, 2: 2, 3: 4}
CAPTURE_UNDO_NOTE = ("Live's undo history holds the capture's setup and cleanup steps. The set is already restored: "
                     "do not press Undo to revert the capture, it would bring the temporary '" + CAPTURE_TRACK_PREFIX
                     + "' track back.")
CAPTURE_NOTES = ("Measured after the Main fader and the Main devices (what Export delivers).",
                 "Anything audible on the Main output while recording is captured: browser previews when Cue and "
                 "Main share outputs, live inputs monitored In, playing the keyboard on an auto-armed track.")


def capture_number(value, digits=3):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(value, digits) if math.isfinite(value) else None


def capture_text(value, limit=256):
    try:
        return str(value)[:limit]
    except Exception:
        return None


def capture_read(owner, attr, default=None):
    """Read a LOM property; a missing, failing or callable attribute gives default."""
    if owner is None:
        return default
    try:
        value = getattr(owner, attr)
    except Exception:
        return default
    return default if callable(value) else value


def capture_no_quantization():
    """Live.Song.Quantization.q_no_q when the Live module is importable, else its value 0."""
    quantization = getattr(getattr(lom_live_module(), "Song", None), "Quantization", None)
    return getattr(quantization, "q_no_q", 0)


def capture_resampling_choice(options):
    """The "Resampling" input routing option: by display name, else the single rebounce category."""
    named = [o for o in options if capture_text(capture_read(o, "display_name", "")) == "Resampling"]
    if len(named) == 1:
        return named[0]
    category_enum = getattr(getattr(lom_live_module(), "Track", None), "RoutingTypeCategory", None)
    rebounce = getattr(category_enum, "rebounce", None)
    if rebounce is None:
        return None
    by_category = [o for o in options if capture_read(o, "category") == rebounce]
    return by_category[0] if len(by_category) == 1 else None


def capture_matches(current, expected, tolerance=None):
    if tolerance is not None:
        return abs(float(current) - float(expected)) <= tolerance
    return values_equal(current, expected)


class _CaptureJob(object):
    """One resample capture: setup, recording and teardown, advanced once per display tick.

    States: preparing -> armed (slot fired) -> counting_in -> recording -> finishing
    (transport stopping) -> restoring -> done | failed | cancelled | aborted.
    Every exit goes through the teardown. It restores a field only while the field
    still holds the value the setup wrote (compare-and-set): a change made in Live
    during the capture wins and is listed under restore.skipped.
    """

    def __init__(self, script, job_id, request, snapshot):
        self.script = script
        self.song = script._song
        self.job_id = job_id
        self.track_name = "%s %s" % (CAPTURE_TRACK_PREFIX, job_id[:6])
        self.start_beat = request["start_beat"]
        self.end_beat = request["end_beat"]
        self.length = self.end_beat - self.start_beat
        self.method = request["method"]
        self.return_to_arrangement = request["return_to_arrangement"]
        self.snapshot = snapshot
        self.tempo = snapshot["tempo"]
        self.estimated_s = self.length * 60.0 / self.tempo
        self.count_in_s = snapshot["count_in_bars"] * snapshot["bar_beats"] * 60.0 / self.tempo
        self.state = "preparing"
        self.phase = "configure"
        self.state_ticks = 0
        self.track = self.slot = None
        self.writes = []          # setup writes to restore, in restore order
        self.pending = []         # writes awaiting readback on the next tick
        self.restored = []        # restores awaiting readback on the next tick
        self.warnings = [dict(w) for w in snapshot["warnings"]]
        self.partial = self.tainted = False
        self.error = None
        self.outcome = None
        self.cancel_requested = False
        self.outer_undo_open = True   # start_capture's request holds an undo step until it closes
        self.fired = self.started_transport = self.session_record_triggered = False
        self.playhead_moved = False
        self.fired_at = self.rec_start_beat = self.rec_start_at = None
        self.last_beat = self.last_at = self.moved_at = None
        self.current_beat = None
        self.progress = 0.0
        self.file = None
        self.cpu = {"average_max": None, "peak_max": None}
        self.teardown = None
        self.stop_requested = False
        self.stop_ticks = 0
        self.settle_pos = None
        self.settle_ticks = 0
        self.restore = {"restored": [], "skipped": [], "failures": [], "rollback_complete": None}
        self.created_at = _command_clock()
        self.finished_at = None

    # -- bookkeeping ---------------------------------------------------------

    @property
    def active(self):
        return self.state not in CAPTURE_TERMINAL_STATES

    def set_state(self, state):
        if state != self.state:
            self.state = state
            self.state_ticks = 0
            self.announce()

    def announce(self):
        """Tell the status bar where the capture is; never raises."""
        try:
            state = self.state
            kind = "progress"
            if state == "recording":
                text = "gravando a saída do Main para medir (%d s)..." % int(round(self.estimated_s))
            elif state == "done":
                clean = not self.restore["failures"]
                kind = "done" if clean else "fail"
                text = ("captura concluída; o set voltou ao que era" if clean
                        else "captura concluída, mas confira o set (restauração incompleta)")
            elif state == "failed":
                kind = "fail"
                text = "a captura falhou" + ("" if self.restore["rollback_complete"] is not False
                                             else "; confira o set (restauração incompleta)")
            else:
                text = CAPTURE_STATUS.get(state)
                if state == "cancelled":
                    kind = "done"
                elif state == "aborted":
                    kind = "fail"
            show = getattr(self.script, "_show_status", None)
            if text and callable(show):
                show(text, kind)
        except Exception:
            pass

    def warn(self, code, message):
        if all(w["code"] != code for w in self.warnings):
            self.warnings.append({"code": code, "message": message})

    def track_alive(self):
        if self.track is None:
            return False
        try:
            return any(same_live_object(t, self.track) for t in self.song.tracks)
        except Exception:
            return False

    def write(self, label, owner, attr, value, restore=True, tolerance=None, check=None):
        """Write one setup field; restore=True fields are put back by the teardown."""
        original = getattr(owner, attr)
        entry = {"label": label, "owner": owner, "attr": attr, "original": original, "written": value,
                 "tolerance": tolerance, "check": check}
        if restore:
            if capture_matches(original, value, tolerance):
                return
            self.writes.append(entry)
        self.pending.append(entry)
        setattr(owner, attr, value)

    def verify_pending(self):
        bad = []
        for entry in self.pending:
            try:
                current = getattr(entry["owner"], entry["attr"])
                ok = entry["check"](current) if entry["check"] else capture_matches(
                    current, entry["written"], entry["tolerance"])
            except Exception:
                ok = False
            entry["verified"] = ok
            if not ok:
                bad.append(entry["label"])
        self.pending = []
        return bad

    def fail(self, code, message, outcome="failed", partial=False):
        if self.error is None:
            self.error = {"code": code, "message": message}
        if self.state in ("finishing", "restoring"):
            self.restore["failures"].append({"field": code, "message": message})
            return
        if partial and self.fired:
            self.partial = True
        self.outcome = outcome
        self.begin_teardown()

    def begin_teardown(self):
        self.set_state("finishing")
        self.teardown = "stop"

    # -- per tick ------------------------------------------------------------

    def advance(self):
        if not self.active:
            return
        self.state_ticks += 1
        try:
            if self.cancel_requested and self.state not in ("finishing", "restoring"):
                self.fail("cancelled", "Capture cancelled on request", "cancelled", partial=True)
            elif self.state == "preparing":
                self.prepare()
            elif self.state in ("armed", "counting_in", "recording"):
                self.record()
        except Exception as error:
            self.fail("capture_error", "Unexpected error: " + capture_text(error, 200), partial=True)
        if self.state in ("finishing", "restoring"):
            phase = self.teardown
            try:
                self.teardown_step()
            except Exception as error:
                self.restore["failures"].append({"field": phase or "teardown", "message": capture_text(error, 200)})
                following = {"stop": "remove", "remove": "verify"}.get(phase)
                if following:
                    self.set_state("restoring")
                    self.teardown = following
                else:
                    self.finish()

    def prepare(self):
        song = self.song
        if self.phase == "configure":
            if not self.track_alive():
                self.track = None
                return self.fail("capture_track_deleted", "The temporary capture track disappeared during setup")
            if not self.track.clip_slots:
                return self.fail("no_clip_slot", "The temporary track has no clip slot (the set needs a scene)")
            self.slot = self.track.clip_slots[0]
            self.write("track_name", self.track, "name", self.track_name, restore=False)
            options = list(self.track.available_input_routing_types)[:CAPTURE_MAX_SLOTS]
            choice = capture_resampling_choice(options)
            if choice is None:
                return self.fail("resampling_unavailable", "Live offers no 'Resampling' input on the new audio track")
            routing_name = capture_text(choice.display_name)
            self.write("input_routing_type", self.track, "input_routing_type", choice, restore=False,
                       check=lambda current: capture_text(capture_read(current, "display_name")) == routing_name)
            self.write("monitoring_off", self.track, "current_monitoring_state", CAPTURE_MONITOR_OFF, restore=False)
            volume = self.track.mixer_device.volume
            self.write("volume_silent", volume, "value", float(volume.min), restore=False)
            for track, index, name in self.snapshot["armed"]:
                if self.script._safe_arm(track):
                    self.write("arm:%d:%s" % (index, name), track, "arm", False)
            self.write("loop", song, "loop", False)
            self.write("metronome", song, "metronome", False)
            self.write("start_time", song, "start_time", self.start_beat, tolerance=CAPTURE_POSITION_TOLERANCE)
            self.write("current_song_time", song, "current_song_time", self.start_beat,
                       tolerance=CAPTURE_POSITION_TOLERANCE)
            if self.return_to_arrangement and capture_read(song, "back_to_arranger", False):
                self.write("back_to_arranger", song, "back_to_arranger", False, restore=False)
            view = capture_read(song, "view")
            if self.method == "session_record":
                self.write("selected_scene", view, "selected_scene", song.scenes[0])
                # Restored by restore_selection(): deleting the track moves the selection anyway.
                self.write("selected_track", view, "selected_track", self.track, restore=False)
            elif view is not None and not same_live_object(capture_read(view, "selected_track"), self.track):
                # Auto-Arm (Launchkey) follows the selection: selecting the capture track takes the
                # implicit arm off the user's MIDI track (D8). restore_selection() gives it back.
                try:
                    view.selected_track = self.track
                except Exception as error:
                    self.warn("selection_unchanged", "Could not select the capture track: " + capture_text(error, 120))
            self.phase = "verify_setup"
            return
        if self.phase == "verify_setup":
            bad = self.verify_pending()
            if bad:
                code = "start_position_mismatch" if set(bad) & set(("start_time", "current_song_time")) else "setup_readback_mismatch"
                return self.fail(code, "Live did not keep the setup value(s): " + ", ".join(bad))
            self.write("arm_capture_track", self.track, "arm", True, restore=False)
            self.phase = "verify_arm"
            return
        bad = self.verify_pending()
        if bad:
            return self.fail("arm_failed", "The temporary capture track could not be armed")
        # No will_record_on_start precondition: in Live 12.2.2 it is False on every idle slot, even on an
        # armed track (it turns True only once a fired slot waits to record). A slot that never starts
        # recording is caught after firing by the recording_not_started grace check in record().
        if capture_read(song, "is_playing", False):
            return self.fail("transport_running", "Playback was started during the setup")
        history = self.script._history_state()
        if history["recording"] is not False:
            return self.fail("recording_armed", "Arrangement or Session Record was switched on during the setup")
        implicit = [capture_text(t.name) for t in list(song.tracks)[:CAPTURE_MAX_TRACKS]
                    if not same_live_object(t, self.track) and capture_read(t, "implicit_arm", False)]
        if self.method == "session_record":
            armed = [capture_text(t.name) for t in song.tracks if not same_live_object(t, self.track)
                     and self.script._safe_arm(t)] + implicit
            if armed:
                return self.fail("other_tracks_armed", "Session Record would also record on: " + ", ".join(armed[:8]))
        elif implicit:
            self.warn("implicit_arm_kept", "Still auto-armed while capturing (cannot record in this mode; the "
                      "keyboard would be heard): " + ", ".join(implicit[:8]))
        self.fire()

    def fire(self):
        self.fired = self.started_transport = True
        self.fired_at = _command_clock()
        self.phase = None
        self.set_state("armed")
        if self.method == "session_record":
            self.session_record_triggered = True
            self.song.trigger_session_record(self.length)
        else:
            self.slot.fire(record_length=self.length, launch_quantization=capture_no_quantization(),
                           force_legato=False)

    def recording_slot(self):
        if self.method == "slot":
            return self.slot
        for slot in list(self.track.clip_slots)[:CAPTURE_MAX_SLOTS]:
            if capture_read(slot, "is_recording", False) or capture_read(slot, "has_clip", False):
                return slot
        return None

    def slot_recording(self, slot):
        if slot is None:
            return False
        value = capture_read(slot, "is_recording")
        if value is not None:
            return bool(value)
        return bool(capture_read(slot, "has_clip", False) and capture_read(capture_read(slot, "clip"), "is_recording", False))

    def observe(self, song):
        """Interference that does not stop the capture: taint it and warn."""
        if capture_read(song, "loop", False):
            self.tainted = True
            self.warn("loop_reenabled", "Loop was switched on during the capture; the Arrangement may have wrapped")
        if capture_read(song, "metronome", False):
            self.tainted = True
            self.warn("metronome_reenabled", "The metronome was switched on during the capture; the click may be in the file")
        tempo = capture_number(capture_read(song, "tempo"), 6)
        if tempo is not None and abs(tempo - self.tempo) > 1e-3:
            self.warn("tempo_changed", "Tempo changed during the capture (%.3f -> %.3f BPM); the beat range is still exact" % (self.tempo, tempo))
        app = None
        try:
            app = self.script.application()
        except Exception:
            pass
        for key, attr in (("average_max", "average_process_usage"), ("peak_max", "peak_process_usage")):
            value = capture_number(capture_read(app, attr), 4)
            if value is not None and (self.cpu[key] is None or value > self.cpu[key]):
                self.cpu[key] = value
        peak = self.cpu["peak_max"]
        if peak is not None and peak >= (95.0 if peak > 1.5 else 0.95):
            self.warn("possible_dropouts", "Live's CPU load peaked at %s during the capture; listen for dropouts" % peak)

    def record(self):
        song, now = self.song, _command_clock()
        if not self.track_alive():
            self.track = None
            return self.fail("capture_track_deleted", "The temporary capture track was deleted during the capture",
                             "aborted", partial=True)
        # Only Arrangement Record means the user stepped in. The Session Record button is lit by the capture
        # itself: on Live 12.2.2 it turns on when the fired slot starts recording, i.e. after the count-in,
        # not at the fire (seen on 30/11/2026), so it cannot be told apart from a user press. It was off
        # before the capture (start precondition) and the teardown switches it off again.
        if capture_read(song, "record_mode", False):
            return self.fail("user_started_recording", "Arrangement Record was switched on during the "
                             "capture; stopped to protect the set", "aborted", partial=True)
        self.observe(song)
        slot = self.recording_slot()
        recording = self.slot_recording(slot)
        playing = bool(capture_read(song, "is_playing", False))
        beat = capture_number(capture_read(song, "current_song_time"), 6)
        self.current_beat = beat
        if self.state in ("armed", "counting_in"):
            if not recording and not capture_read(slot, "has_clip", False):
                if capture_read(song, "is_counting_in", False):
                    self.set_state("counting_in")
                if now - self.fired_at > self.count_in_s + CAPTURE_START_GRACE_S:
                    return self.fail("recording_not_started", "Recording did not start within %.1f s of firing the "
                                     "slot (audio engine off or interface disconnected?)"
                                     % (self.count_in_s + CAPTURE_START_GRACE_S), "aborted")
                return
            self.slot = slot
            self.set_state("recording")
            self.rec_start_beat, self.rec_start_at = beat, now
            self.last_beat, self.last_at, self.moved_at = beat, now, now
            allowed = 1.0 + (now - self.fired_at) * self.tempo / 60.0
            if recording and beat is not None and not -CAPTURE_POSITION_TOLERANCE <= beat - self.start_beat <= allowed:
                self.warn("start_position_uncertain", "Recording was first seen at beat %.3f, expected about %.3f"
                          % (beat, self.start_beat))
            if recording:
                return
            # The whole take ended between two ticks: settle it below.
        if beat is not None:
            self.progress = max(0.0, min(1.0, (beat - self.start_beat) / self.length))
        if not recording:
            self.slot = slot
            self.read_clip()
            complete = self.take_complete()
            if complete or (complete is None and playing):
                self.progress = 1.0
                self.outcome = "done"
                return self.begin_teardown()
            if playing:
                return self.fail("stopped_early", "The take ended at %s of %s beats while the transport kept playing "
                                 "(Session Record switched off?); the file is partial"
                                 % ((self.file or {}).get("length_beats"), self.length), "aborted", partial=True)
            return self.fail("stopped_early", "Playback stopped at beat %s, before the capture end (%s); the file is partial"
                             % (beat, self.end_beat), "aborted", partial=True)
        if not playing:
            return self.fail("stopped_early", "Playback stopped at beat %s, before the capture end (%s)"
                             % (beat, self.end_beat), "aborted", partial=True)
        if beat is not None and self.last_beat is not None:
            delta = beat - self.last_beat
            expected = (now - self.last_at) * (capture_number(capture_read(song, "tempo"), 6) or self.tempo) / 60.0
            if delta < -CAPTURE_POSITION_TOLERANCE or delta > expected + 1.0:
                self.playhead_moved = True
                return self.fail("playhead_moved", "The playhead jumped from beat %.3f to %.3f during the capture"
                                 % (self.last_beat, beat), "aborted", partial=True)
            if delta > 1e-6:
                self.moved_at = now
            elif now - self.moved_at > CAPTURE_STALL_S:
                return self.fail("transport_stalled", "The playhead has not moved for %.0f s while playing" % CAPTURE_STALL_S,
                                 "aborted", partial=True)
        if now - self.fired_at > 1.5 * self.estimated_s + self.count_in_s + 10.0:
            return self.fail("overrun", "The capture ran far past its estimated %.1f s" % self.estimated_s,
                             "aborted", partial=True)
        self.last_beat, self.last_at = beat, now

    def take_complete(self):
        """True/False when the finished clip's length settles it, None when unreadable. Frames win over beats:
        a cut-short take on Live 12.2.2 reported length 4.0 beats for 4096 frames (30/11/2026)."""
        info = self.file or {}
        beats, frames, rate = info.get("length_beats"), info.get("sample_length"), info.get("sample_rate")
        if frames is not None and rate and self.tempo:
            beat_frames = 60.0 / self.tempo * rate
            return frames >= (self.length - CAPTURE_POSITION_TOLERANCE) * beat_frames
        if beats is not None:
            return beats >= self.length - CAPTURE_POSITION_TOLERANCE
        return None

    def read_clip(self):
        slot = self.slot
        if slot is None or not capture_read(slot, "has_clip", False):
            return
        clip = capture_read(slot, "clip")
        if clip is None:
            return
        path = capture_read(clip, "file_path")
        length = capture_read(clip, "sample_length")
        self.file = {
            "path": capture_text(path, 4096) if path else None,
            "sample_rate": capture_number(capture_read(clip, "sample_rate"), 3),
            "sample_length": int(length) if isinstance(length, (int, float)) and not isinstance(length, bool)
                             and math.isfinite(length) else None,
            "length_beats": capture_number(capture_read(clip, "length"), 6),
            "is_recording": bool(capture_read(clip, "is_recording", False)),
        }

    # -- teardown ------------------------------------------------------------

    def teardown_step(self):
        song = self.song
        if self.teardown == "stop":
            if self.started_transport and capture_read(song, "is_playing", False):
                if not self.stop_requested:
                    self.stop_requested = True
                    song.stop_playing()
                self.stop_ticks += 1
                if self.stop_ticks <= CAPTURE_STOP_TICKS:
                    return
                self.restore["failures"].append({"field": "transport", "message": "The transport did not stop"})
            if self.started_transport and self.settle_ticks < CAPTURE_SETTLE_TICKS:
                # is_playing turns False at once, but Live's audio engine moves the playhead a few more
                # buffers (16.0 -> 16.0853 after the restore on 30/11/2026). Restore it only once it rests.
                pos = capture_number(capture_read(song, "current_song_time"), 6)
                if self.settle_pos is None or pos != self.settle_pos:
                    self.settle_pos = pos
                    self.settle_ticks += 1
                    return
            slot = self.recording_slot() if self.fired and self.track_alive() else None
            if slot is not None and self.slot_recording(slot) and self.stop_ticks < CAPTURE_STOP_TICKS:
                self.stop_ticks += 1
                return
            if slot is not None:
                self.slot = slot
                self.read_clip()
            self.set_state("restoring")
            self.teardown = "remove"
            return
        if self.teardown == "remove":
            self.teardown = "verify"
            self.remove_and_restore()
            return
        if self.teardown == "verify":
            return self.verify_restore()
        if self.teardown == "verify_bta":
            if capture_read(song, "back_to_arranger", False):
                self.restore["failures"].append({"field": "back_to_arranger", "message": "Back to Arrangement is still lit"})
            else:
                self.restore["restored"].append("back_to_arranger")
            self.finish()

    def skip(self, label, reason):
        self.restore["skipped"].append({"field": label, "reason": reason})

    def remove_and_restore(self):
        song = self.song
        begin, end = getattr(song, "begin_undo_step", None), getattr(song, "end_undo_step", None)
        undo = not self.outer_undo_open and callable(begin) and callable(end)
        if undo:
            begin()
        try:
            view = capture_read(song, "view")
            selection = self.selection_before_delete(view)
            if self.track_alive():
                try:
                    if self.script._safe_arm(self.track):
                        self.track.arm = False
                except Exception as error:
                    self.restore["failures"].append({"field": "capture_track_arm", "message": capture_text(error, 200)})
                try:
                    self.script._owned_track_cleanup(self.track)
                except Exception as error:
                    self.restore["failures"].append({"field": "capture_track", "message": capture_text(error, 200)})
            if self.fired and capture_read(song, "session_record", False):
                entry = {"label": "session_record", "owner": song, "attr": "session_record", "original": False,
                         "written": True, "tolerance": None, "check": None}
                self.restore_entry(entry)
            for entry in self.writes:
                self.restore_entry(entry)
            self.restore_selection(view, selection)
        finally:
            if undo:
                end()

    def restore_entry(self, entry):
        label, owner, attr = entry["label"], entry["owner"], entry["attr"]
        try:
            current = getattr(owner, attr)
            if attr == "current_song_time":
                # Playback itself moves the playhead: restore unless the user moved it. "Close enough" is not
                # enough: a 0-16 capture with the cursor parked at 16.0 stopped at 16.0853 (30/11/2026).
                if abs(current - entry["original"]) <= 1e-6:
                    return
                if capture_read(self.song, "is_playing", False):
                    return self.skip(label, "the transport is running")
                if self.playhead_moved:
                    return self.skip(label, "the playhead was moved during the capture")
            elif not capture_matches(current, entry["written"], entry["tolerance"]):
                if capture_matches(current, entry["original"], entry["tolerance"]) and not entry.get("verified"):
                    return  # the setup write never took effect
                return self.skip(label, "changed during the capture (now %s)" % capture_text(current, 64))
            setattr(owner, attr, entry["original"])
            self.restored.append(entry)
        except Exception as error:
            self.skip(label, "unavailable: " + capture_text(error, 120))

    def selection_before_delete(self, view):
        """Which selections still hold the setup's side effect (the new track, its clip) or the original."""
        result = {}
        clip = capture_read(self.slot, "clip") if self.slot is not None and capture_read(self.slot, "has_clip", False) else None
        for attr, ours in (("selected_track", self.track), ("detail_clip", clip)):
            original = self.snapshot.get(attr)
            current = capture_read(view, attr)
            if original is None:
                continue
            result[attr] = (current is None or same_live_object(current, original)
                            or (ours is not None and same_live_object(current, ours)))
        return result

    def restore_selection(self, view, selection):
        for attr, unchanged in selection.items():
            label, original = attr, self.snapshot[attr]
            if not unchanged:
                self.skip(label, "changed during the capture")
                continue
            if same_live_object(capture_read(view, attr), original):
                continue
            try:
                setattr(view, attr, original)
                self.restored.append({"label": label, "owner": view, "attr": attr, "original": original,
                                      "tolerance": None})
            except Exception as error:
                self.skip(label, "unavailable: " + capture_text(error, 120))

    def verify_restore(self):
        song = self.song
        if self.track is not None and self.track_alive():
            self.restore["failures"].append({"field": "capture_track", "message": "The temporary track is still in the set"})
        for entry in self.restored:
            try:
                current = getattr(entry["owner"], entry["attr"])
                ok = capture_matches(current, entry["original"], entry["tolerance"])
                if (ok and entry["attr"] == "current_song_time" and not capture_read(song, "is_playing", False)
                        and abs(current - entry["original"]) > 1e-6):
                    # Live's audio thread runs a couple of buffers past the stop and carried the restored
                    # playhead along (16.0 -> 16.0427 beats = 1024 samples on 30/11/2026): put it back exactly.
                    setattr(entry["owner"], entry["attr"], entry["original"])
            except Exception:
                ok = False
            if ok:
                self.restore["restored"].append(entry["label"])
            else:
                self.restore["failures"].append({"field": entry["label"], "message": "restore readback mismatch"})
        self.restored = []
        if not self.snapshot["back_to_arranger"] and capture_read(song, "back_to_arranger", False):
            detached = [capture_text(t.name) for t in list(song.tracks)[:CAPTURE_MAX_TRACKS]
                        if capture_read(t, "back_to_arranger", False)]
            if detached:
                self.skip("back_to_arranger", "tracks left the Arrangement during the capture: " + ", ".join(detached[:8]))
                self.warn("arrangement_detached_by_user", "Back to Arrangement stays lit: " + ", ".join(detached[:8]))
            else:
                song.back_to_arranger = False
                self.teardown = "verify_bta"
                return
        self.finish()

    def finish(self):
        self.restore["rollback_complete"] = not self.restore["failures"]
        if self.restore["failures"]:
            self.warn("restore_incomplete", "Some setup changes could not be verified as restored; check the set "
                      "(restore.failures)")
        changed = self.script._capture_mixer_changes(self.snapshot["fingerprint"])
        if changed:
            self.warn("mixer_changed_during_capture", "Volume, mute or solo changed during the capture on: "
                      + ", ".join(changed[:8]))
        self.finished_at = _command_clock()
        self.teardown = None
        self.set_state(self.outcome or "failed")

    def teardown_now(self, code, message):
        """Synchronous best-effort teardown, for disconnect(): no ticks are left to verify."""
        if self.error is None:
            self.error = {"code": code, "message": message}
        if self.outcome is None:
            self.outcome = "aborted"
            self.partial = self.fired
        song = self.song
        steps = []
        if self.started_transport and capture_read(song, "is_playing", False):
            steps.append(("transport", song.stop_playing))
        steps.append(("read_clip", self.read_clip))
        steps.append(("remove", self.remove_and_restore))
        for name, step in steps:
            try:
                step()
            except Exception as error:
                self.restore["failures"].append({"field": name, "message": capture_text(error, 200)})
        self.restore["restored"].extend(entry["label"] for entry in self.restored)
        self.restored = []
        self.restore["unverified"] = True
        self.restore["rollback_complete"] = None if not self.restore["failures"] else False
        self.finished_at = _command_clock()
        self.teardown = None
        self.set_state(self.outcome)

    # -- reports -------------------------------------------------------------

    def start_report(self):
        """start_capture's DeferredOperation step: wait for the setup, then report or raise."""
        if self.active and (not self.fired or self.state == "armed" and self.state_ticks < CAPTURE_REPORT_TICKS):
            return _WAIT_FOR_TICK
        if self.fired:
            return self.status()
        error = self.error or {"code": "capture_failed", "message": "Capture setup failed"}
        complete = self.restore["rollback_complete"]
        raise CommandFailure(error["code"], "%s; setup rolled back%s" % (
            error["message"], "" if complete else " INCOMPLETELY (check the set; see restore.failures)"),
            {"job_id": self.job_id, "rollback_complete": complete, "restore": self.restore,
             "warnings": self.warnings})

    def request_closed(self, failed):
        """start_capture's request ended: its undo step closes now; a failed request cancels the capture."""
        self.outer_undo_open = False
        if failed and self.active:
            self.cancel_requested = True

    def status(self):
        snap = self.snapshot
        now = self.finished_at or _command_clock()
        bar = snap["bar_beats"]
        downbeat = math.ceil(self.start_beat / bar - 1e-9) * bar
        return {
            "job_id": self.job_id, "state": self.state, "active": self.active, "method": self.method,
            "track_name": self.track_name,
            "start_beat": self.start_beat, "end_beat": self.end_beat, "record_length_beats": self.length,
            "tempo": self.tempo, "signature": list(snap["signature"]), "bar_beats": bar,
            "beat_offset_s": round((downbeat - self.start_beat) * 60.0 / self.tempo, 6),
            "estimated_seconds": round(self.estimated_s, 3), "count_in_bars": snap["count_in_bars"],
            "progress": round(self.progress, 4), "current_beat": self.current_beat,
            "rec_start_song_time": self.rec_start_beat,
            "elapsed_s": round(now - self.created_at, 3),
            "partial": self.partial, "tainted": self.tainted,
            "warnings": [dict(w) for w in self.warnings], "notes": list(CAPTURE_NOTES),
            "error": dict(self.error) if self.error else None,
            "file": dict(self.file) if self.file else None,
            "restore": {"restored": list(self.restore["restored"]), "skipped": [dict(s) for s in self.restore["skipped"]],
                        "failures": [dict(f) for f in self.restore["failures"]],
                        "rollback_complete": self.restore["rollback_complete"],
                        "unverified": bool(self.restore.get("unverified"))},
            "restore_plan": snap["restore_plan"], "set": dict(snap["set"]), "master": snap["master"],
            "cpu": dict(self.cpu), "undo_note": CAPTURE_UNDO_NOTE,
        }


def create_instance(c_instance):
    """Create and return the AbletonMCP_JJ script instance"""
    return AbletonMCP(c_instance)

class AbletonMCP(ControlSurface):
    """AbletonMCP_JJ Remote Script for Ableton Live"""

    def __init__(self, c_instance):
        """Initialize the control surface"""
        ControlSurface.__init__(self, c_instance)
        self.log_message(
            "%s Remote Script initializing... (script v%s)"
            % (SCRIPT_NAME, SCRIPT_VERSION)
        )

        # Socket server for communication
        self.server = None
        self.client_threads = []
        self.server_thread = None
        self.running = False

        # Resolved on every instance, so re-selecting the control surface
        # picks up an edited port.txt without restarting Live.
        self._port, port_message = read_port_file(
            os.path.dirname(os.path.abspath(__file__)))
        if port_message:
            self.log_message(SCRIPT_NAME + ": " + port_message)

        # Cache the song reference for easier access
        self._song = self.song()

        # Status lines also go to the "Claude no Live" companion, when installed.
        self._status_relay = StatusRelay()

        self._initialize_command_dispatch()

        # Start the socket server
        self.start_server()

        self.log_message(SCRIPT_NAME + " initialized")

        # Show a message in Ableton
        self.show_message(SCRIPT_NAME + ": Listening for commands on port " + str(self._port))

    def disconnect(self):
        """Called when Ableton closes or the control surface is removed"""
        self.log_message(SCRIPT_NAME + " disconnecting...")
        self.running = False
        self._capture_disconnect()
        self._shutdown_commands()
        relay = getattr(self, "_status_relay", None)
        if relay is not None:
            relay.close()

        # Stop the server
        if self.server:
            try:
                self.server.close()
            except:
                pass
        
        # Wait for the server thread to exit
        if self.server_thread and self.server_thread.is_alive():
            self.server_thread.join(1.0)
            
        # Clean up any client threads
        for client_thread in self.client_threads[:]:
            if client_thread.is_alive():
                # We don't join them as they might be stuck
                self.log_message("Client thread still alive during disconnect")
        
        ControlSurface.disconnect(self)
        self.log_message(SCRIPT_NAME + " disconnected")
    
    def start_server(self):
        """Start the socket server in a separate thread"""
        try:
            self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                # Windows: SO_REUSEADDR would let this script bind a port another
                # process (e.g. a second MCP Remote Script) already listens on.
                self.server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server.bind((HOST, self._port))
            self.server.listen(5)  # Allow up to 5 pending connections
            
            self.running = True
            self.server_thread = threading.Thread(target=self._server_thread)
            self.server_thread.daemon = True
            self.server_thread.start()
            
            self.log_message("Server started on port " + str(self._port))
        except Exception as e:
            self.log_message("Error starting server: " + str(e))
            self.show_message(SCRIPT_NAME + ": Error starting server - " + str(e))
    
    def _server_thread(self):
        """Server thread implementation - handles client connections"""
        try:
            self.log_message("Server thread started")
            # Set a timeout to allow regular checking of running flag
            self.server.settimeout(1.0)
            
            while self.running:
                try:
                    # Accept connections with timeout
                    client, address = self.server.accept()
                    self.log_message("Connection accepted from " + str(address))
                    
                    with self._command_lock:
                        if self._command_stopped:
                            client.close()
                            break
                        self._clients.add(client)

                    # Handle client in a separate thread
                    client_thread = threading.Thread(
                        target=self._handle_client,
                        args=(client,)
                    )
                    client_thread.daemon = True
                    client_thread.start()
                    
                    # Keep track of client threads
                    self.client_threads.append(client_thread)
                    
                    # Clean up finished client threads
                    self.client_threads = [t for t in self.client_threads if t.is_alive()]
                    
                except socket.timeout:
                    # No connection yet, just continue
                    continue
                except Exception as e:
                    if self.running:  # Only log if still running
                        self.log_message("Server accept error: " + str(e))
                    time.sleep(0.5)
            
            self.log_message("Server thread stopped")
        except Exception as e:
            self.log_message("Server thread error: " + str(e))
    
    def _handle_client(self, client):
        """Handle communication with a connected client"""
        self.log_message("Client handler started")
        client.settimeout(None)  # No timeout for client socket
        # Accumulate raw bytes, never per-chunk text. A multi-byte UTF-8
        # character (an accented clip name, an emoji) can straddle two recv()
        # boundaries; decoding each chunk on its own raises there, and the old
        # code answered that with an error frame pushed into a stream the
        # client was still reading a real response from — desynchronising the
        # connection for good.
        # A bytearray grows in place; bytes concatenation copied the whole
        # buffer on every read.
        buffer = bytearray()

        try:
            while self.running:
                try:
                    # Receive data
                    data = client.recv(RECV_CHUNK_BYTES)

                    if not data:
                        # Client disconnected
                        self.log_message("Client disconnected")
                        break

                    buffer += data

                    if len(buffer) > MAX_REQUEST_BYTES:
                        buffer = bytearray()
                        raise ValueError(
                            "Request exceeded %d bytes without a complete JSON command"
                            % MAX_REQUEST_BYTES)

                    if not request_may_be_complete(buffer):
                        continue

                    try:
                        # Only a fully received command decodes and parses.
                        # Either error means "not all here yet", so wait.
                        command = json.loads(buffer.decode('utf-8'))
                    except (ValueError, UnicodeDecodeError):
                        continue

                    buffer = bytearray()  # Clear buffer after successful parse

                    self.log_message("Received command: " + str(command.get("type", "unknown") if isinstance(command, dict) else "invalid"))

                    # Process the command and get response
                    response = self._process_command(command, client=client)

                    # Send the response with explicit encoding
                    client.sendall(json.dumps(response).encode('utf-8'))

                except Exception as e:
                    self.log_message("Error handling client data: " + str(e))
                    self.log_message(traceback.format_exc())

                    # Every error that reaches here leaves the request/response
                    # stream in an unknown state, so report it and close rather
                    # than carry on out of step with the client.
                    error_response = {
                        "status": "error",
                        "message": str(e)
                    }
                    try:
                        client.sendall(json.dumps(error_response).encode('utf-8'))
                    except Exception:
                        pass
                    break
        except Exception as e:
            self.log_message("Error in client handler: " + str(e))
        finally:
            with self._command_lock:
                self._clients.discard(client)
            try:
                client.close()
            except:
                pass
            self.log_message("Client handler stopped")
    
    def _initialize_command_dispatch(self):
        """Called during Live's main-thread control-surface construction."""
        self._command_thread = threading.current_thread().ident
        self._command_queue = queue.Queue(maxsize=MAX_PENDING_COMMANDS)
        self._command_lock = threading.Lock()
        self._command_requests = set()
        self._command_stopped = False
        self._active_deferred = None
        self._background_deferred = []
        self._clients = set()
        self._capture_job = None

    def update_display(self):
        """Live calls this on its main thread; socket workers only enqueue."""
        ControlSurface.update_display(self)
        self._advance_capture_job()
        self._drain_commands()

    def _advance_operation(self, request, operation):
        if request.completed.is_set() or self._command_stopped or self._client_disconnected(request.client) or _command_clock() >= request.deadline:
            request.cancel("Deferred operation cancelled")
            if getattr(operation, "status_text", None) and not self._command_stopped:
                self._show_status("interrompido: " + operation.status_text, "fail")
            try:
                operation.close(failed=True)
            except Exception as error:
                self._log_command_error("Deferred cancellation cleanup failed", error)
            return True
        try:
            result = operation.poll()
            if result is _WAIT_FOR_TICK:
                return False
            operation.close()
            request.complete({"status": "success", "result": result})
        except Exception as error:
            response = self._command_error_response(request.command.get("type"), error)
            if getattr(operation, "status_text", None):
                self._show_status("falhou: " + operation.status_text, "fail")
            try:
                operation.close(failed=True)
            except Exception as cleanup_error:
                response["error"]["details"]["cleanup_error"] = str(cleanup_error)
                response["error"]["details"]["rollback_complete"] = False
            request.complete(response)
        return True

    def _drain_commands(self):
        if threading.current_thread().ident != self._command_thread:
            raise RuntimeError("Command queue must be drained on Live's main thread")
        # Read-only background jobs yield to normal requests and rotate fairly.
        for _ in range(min(4, len(self._background_deferred))):
            pair = self._background_deferred.pop(0)
            if not self._advance_operation(*pair): self._background_deferred.append(pair)
        if self._active_deferred is not None:
            if self._advance_operation(*self._active_deferred): self._active_deferred = None
            return
        for _ in range(MAX_COMMANDS_PER_TICK):
            try:
                request = self._command_queue.get_nowait()
            except queue.Empty:
                break
            if self._client_disconnected(request.client):
                request.cancel("Client disconnected")
            elif request.begin():
                result = self._execute_command(request.command)
                if isinstance(result, DeferredOperation):
                    if result.exclusive:
                        self._active_deferred = (request, result)
                        break
                    self._background_deferred.append((request, result))
                else:
                    request.complete(result)


    def _shutdown_commands(self):
        with self._command_lock:
            self._command_stopped = True
            self._target_identities = []
            for request in self._command_requests:
                request.cancel("Remote Script disconnected")
            clients = list(self._clients)
        active = self._active_deferred
        self._active_deferred = None
        if active is not None:
            try:
                active[1].close(failed=True)
            except Exception as error:
                self._log_command_error("Shutdown cleanup failed", error)
        background = self._background_deferred
        self._background_deferred = []
        for request, operation in background:
            try: operation.close(failed=True)
            except Exception as error: self._log_command_error("Background cleanup failed", error)
        # Wake workers blocked in recv(), without joining them on Live's thread.
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                pass
            try:
                client.close()
            except OSError:
                pass

    def _client_disconnected(self, client):
        if client is None:
            return False
        try:
            readable, _, _ = select.select([client], [], [], 0)
            return bool(readable) and not client.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def _process_command(self, command, client=None):
        """Wait on a bounded main-thread handoff, never execute on a worker."""
        if threading.current_thread().ident == self._command_thread:
            return {"status": "error", "message": "Command handoff requires a socket worker"}
        if not isinstance(command, dict):
            return {"status": "error", "message": "Command must be an object"}
        timeout = command_timeout(command)
        request = _CommandRequest(command, _command_clock() + timeout, client)
        with self._command_lock:
            if self._command_stopped:
                return {"status": "error", "message": "Remote Script disconnected"}
            if len(self._command_requests) >= MAX_PENDING_COMMANDS:
                return {"status": "error", "message": "Main-thread command queue is full; command not executed"}
            try:
                self._command_queue.put_nowait(request)
            except queue.Full:
                return {"status": "error", "message": "Main-thread command queue is full; command not executed"}
            self._command_requests.add(request)
        try:
            while not request.completed.is_set():
                if self._client_disconnected(client):
                    request.cancel("Client disconnected")
                    break
                remaining = request.deadline - _command_clock()
                if remaining <= 0:
                    request.cancel("Timeout waiting for operation to complete")
                    break
                request.completed.wait(min(0.05, remaining))
            return request.response
        finally:
            with self._command_lock:
                self._command_requests.discard(request)

    def _log_command_error(self, context, error):
        self.log_message("{0}: {1}".format(context, error))
        if not isinstance(error, EXPECTED_COMMAND_ERRORS):
            self.log_message(traceback.format_exc())

    def _check_safety(self, command_type, category=None):
        mutating = self._is_mutating_command(command_type) or category is not None
        try:
            cfg = load_safety_config()
        except Exception as error:
            if mutating:
                raise CommandFailure("safety_refused", "Invalid safety configuration: " + str(error))
            return
        if command_type in cfg["deny_commands"]:
            raise CommandFailure("safety_refused", "Command is denied by safety configuration")
        if not mutating:
            return
        category = category or next((c for c, names in SAFETY_COMMANDS.items() if command_type in names), "edit")
        if cfg["read_only"] or not cfg["allow"][category]:
            raise CommandFailure("safety_refused", "Safety policy refuses " + category)
        if cfg["saved_set_allow"].get(category) is False:
            # Unknown saved state is treated as saved, never as permission.
            path = getattr(self._song, "file_path", None)
            if path is None or path != "":
                raise CommandFailure("safety_refused", "Safety policy refuses this operation in saved or unknown sets")


    def _command_error_response(self, command_type, error):
        self._log_command_error("Error processing " + str(command_type), error)
        code = getattr(error, "code", "invalid_request" if isinstance(error, (ValueError, IndexError)) else "execution_failed")
        return {"status": "error", "message": str(error), "error": {
            "code": code, "command": command_type, "details": getattr(error, "details", {})}}

    def _is_mutating_command(self, command_type):
        if isinstance(command_type, str) and command_type in INTEGRATION_COMMANDS:
            return INTEGRATION_COMMANDS[command_type][1]
        return command_type in SCRIPT_CAPABILITIES and not (
            command_type.startswith("get_") or command_type == "inspect_rack")

    def _show_status(self, text, kind="action"):
        """Write one line to Live's status bar (and the companion's strip); never raises.

        kind: action | progress (a long job still running) | done | fail.
        """
        line = status_line(text)
        if not line:
            return
        try:
            self.show_message(line)
        except Exception as error:
            try:
                self.log_message("Status message failed: " + str(error))
            except Exception:
                pass
        relay = getattr(self, "_status_relay", None)
        if relay is not None:
            relay.send(text, kind)

    def _status_track_label(self, params):
        """Name of the track a command targets, or None (never raises)."""
        try:
            kind = params.get("track_type", "track")
            song = self._song
            tracks = ((song.master_track,) if kind == "master" else
                      tuple(song.return_tracks) if kind == "return" else tuple(song.tracks))
            index = params.get("track_index", 0)
            if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(tracks):
                return None
            return capture_text(tracks[index].name, 60) or None
        except Exception:
            return None

    def _status_device_label(self, params):
        """(device name, parameter name) a device command targets; parts may be None."""
        device = None
        try:
            kind = params.get("track_type", "track")
            song = self._song
            tracks = ((song.master_track,) if kind == "master" else
                      tuple(song.return_tracks) if kind == "return" else tuple(song.tracks))
            track = tracks[params.get("track_index", 0)]
            path = params.get("device_path")
            if not isinstance(path, list) or not path:
                path = [params.get("device_index", 0)]
            device = tuple(track.devices)[path[0]]
            for i in range(1, len(path) - 1, 2):
                device = tuple(tuple(device.chains)[path[i]].devices)[path[i + 1]]
        except Exception:
            return None
        dev_name = capture_text(getattr(device, "name", None), 60) or None
        param_name = None
        index = params.get("parameter_index")
        if isinstance(index, int) and not isinstance(index, bool):
            try:
                param_name = capture_text(tuple(device.parameters)[index].name, 40) or None
            except Exception:
                param_name = None
        return dev_name, param_name

    def _status_for(self, command_type, command):
        """Status text for a write command; reads give None."""
        if not self._is_mutating_command(command_type):
            return None
        params = command.get("params", {}) if isinstance(command, dict) else {}
        try:
            text = status_message(command_type, params, self._status_track_label, self._status_device_label)
        except Exception:
            text = None
        return text or str(command_type).replace("_", " ")

    def _execute_command(self, command):
        command_type = command.get("type") if isinstance(command, dict) else None
        refusal = self._capture_refusal(command_type)
        if refusal is not None:
            return refusal
        status = self._status_for(command_type, command)
        begin = end = None
        # batch_commands opens and closes its own undo step within one tick.
        if self._is_mutating_command(command_type) and command_type not in ("undo", "redo", "batch_commands"):
            song = getattr(self, "_song", None)
            begin = getattr(song, "begin_undo_step", None)
            end = getattr(song, "end_undo_step", None)
        opened = False
        deferred = False
        try:
            try:
                self._check_safety(command_type)
            except Exception:
                if status:
                    self._show_status("recusado pela política de segurança: " + status, "fail")
                raise
            if status:
                self._show_status(status, "progress" if command_type == "start_capture" else "action")
            if callable(begin) and callable(end):
                begin()
                opened = True
            response = self._execute_command_body(command)
            if status and response.get("status") != "success":
                self._show_status("falhou: " + status, "fail")
            operation = response.get("result") if response.get("status") == "success" else None
            if isinstance(operation, DeferredOperation):
                operation.exclusive = self._is_mutating_command(command_type)
                operation.end_undo = end if opened else None
                operation.status_text = status
                deferred = True
                return operation
            return response
        except Exception as error:
            return self._command_error_response(command_type, error)
        finally:
            if opened and not deferred:
                try:
                    end()
                except Exception as error:
                    return self._command_error_response(command_type, error)



    def _execute_command_body(self, command):
        """Process a command from the client and return a response"""
        if not isinstance(command, dict) or not isinstance(command.get("type"), str) or not isinstance(command.get("params", {}), dict):
            return {"status": "error", "message": "Command requires a string type and object params"}
        command_type = command.get("type", "")
        params = command.get("params", {})
        
        # Initialize response
        response = {
            "status": "success",
            "result": {}
        }
        
        try:
            # Route the command to the appropriate handler
            if command_type in INTEGRATION_COMMANDS:
                response["result"] = getattr(self, INTEGRATION_COMMANDS[command_type][0])(params)
            elif command_type == "get_locators":
                response["result"] = self._get_locators(params)
            elif command_type == "get_target_identity":
                response["result"] = self._get_target_identity(params)
            elif command_type == "get_script_info":
                response["result"] = self._get_script_info()
            elif command_type == "get_session_info":
                response["result"] = self._get_session_info()
            elif command_type == "get_track_info":
                track_index = params.get("track_index", 0)
                response["result"] = self._get_track_info(track_index)
            elif command_type == "create_midi_track":
                index = params.get("index", -1)
                response["result"] = self._create_midi_track(index)
            elif command_type == "create_audio_track":
                index = params.get("index", -1)
                response["result"] = self._create_audio_track(index)
            elif command_type == "set_track_name":
                track_index = params.get("track_index", 0)
                name = params.get("name", "")
                response["result"] = self._set_track_name(track_index, name)
            elif command_type == "create_clip":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                length = params.get("length", 4.0)
                response["result"] = self._create_clip(track_index, clip_index, length)
            elif command_type == "create_audio_clip":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                path = params.get("path", "")
                response["result"] = self._create_audio_clip(track_index, clip_index, path)
            elif command_type == "add_notes_to_clip":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                notes = params.get("notes", [])
                response["result"] = self._add_notes_to_clip(track_index, clip_index, notes)
            elif command_type == "clear_notes_from_clip":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                response["result"] = self._clear_notes_from_clip(track_index, clip_index)
            elif command_type == "set_clip_name":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                name = params.get("name", "")
                response["result"] = self._set_clip_name(track_index, clip_index, name)
            elif command_type == "set_arrangement_clip_name":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                name = params.get("name", "")
                response["result"] = self._set_arrangement_clip_name(track_index, clip_index, name)
            elif command_type == "set_tempo":
                tempo = params.get("tempo", 120.0)
                response["result"] = self._set_tempo(tempo)
            elif command_type == "fire_clip":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                response["result"] = self._fire_clip(track_index, clip_index)
            elif command_type == "stop_clip":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                response["result"] = self._stop_clip(track_index, clip_index)
            elif command_type == "delete_clip":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                response["result"] = self._delete_clip(track_index, clip_index)
            elif command_type == "start_playback":
                response["result"] = self._start_playback()
            elif command_type == "stop_playback":
                response["result"] = self._stop_playback()
            elif command_type == "load_instrument_or_effect":
                track_index = params.get("track_index", 0)
                uri = params.get("uri", "")
                response["result"] = self._load_instrument_or_effect(track_index, uri, params.get("position"))
            elif command_type == "load_browser_item":
                track_index = params.get("track_index", 0)
                item_uri = params.get("item_uri", "")
                response["result"] = self._load_browser_item(track_index, item_uri, params.get("position"))
            # ── Arrangement view commands ──────────────────────────────
            elif command_type == "switch_to_arrangement_view":
                response["result"] = self._switch_to_arrangement_view()
            elif command_type == "set_current_song_time":
                time_val = params.get("time", 0.0)
                response["result"] = self._set_current_song_time(time_val)
            elif command_type == "duplicate_session_clip_to_arrangement":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                destination_time = params.get("destination_time", 0.0)
                response["result"] = self._duplicate_session_clip_to_arrangement(
                    track_index, clip_index, destination_time)
            elif command_type == "map_rack_magnitude":
                track_index = params.get("track_index", 0)
                device_index = params.get("device_index", 0)
                macro_name = params.get("macro_name", "Magnitude")
                response["result"] = self._map_rack_magnitude(
                    track_index, device_index, macro_name)
            elif command_type == "inspect_rack":
                track_index = params.get("track_index", 0)
                device_index = params.get("device_index", 0)
                response["result"] = self._inspect_rack(track_index, device_index)
            elif command_type == "create_locator":
                name = params.get("name", "")
                time_val = params.get("time", 0.0)
                response["result"] = self._create_locator(name, time_val)

            elif command_type == "get_browser_item":
                uri = params.get("uri", None)
                path = params.get("path", None)
                response["result"] = self._get_browser_item(uri, path)
            elif command_type == "get_browser_categories":
                category_type = params.get("category_type", "all")
                response["result"] = self._get_browser_categories(category_type)
            elif command_type == "get_browser_items":
                path = params.get("path", "")
                item_type = params.get("item_type", "all")
                response["result"] = self._get_browser_items(path, item_type)
            # Add the new browser commands
            elif command_type == "get_browser_tree":
                category_type = params.get("category_type", "all")
                response["result"] = self.get_browser_tree(category_type)
            elif command_type == "get_browser_items_at_path":
                path = params.get("path", "")
                response["result"] = self.get_browser_items_at_path(path)
            # Read-only arrangement command
            elif command_type == "get_arrangement_clips":
                track_index = params.get("track_index", 0)
                response["result"] = self._get_arrangement_clips(track_index)
            # State-snapshot reads
            elif command_type == "get_clip_notes":
                track_index = params.get("track_index", 0)
                clip_index = params.get("clip_index", 0)
                response["result"] = self._get_clip_notes(track_index, clip_index)
            elif command_type == "get_device_parameters":
                track_index = params.get("track_index", 0)
                device_index = params.get("device_index", 0)
                response["result"] = self._get_device_parameters(track_index, device_index)
            elif command_type == "get_session_snapshot":
                include_notes = params.get("include_notes", True)
                include_params = params.get("include_params", True)
                response["result"] = self._get_session_snapshot(
                    include_notes=include_notes,
                    include_params=include_params,
                )
            elif command_type == "set_device_parameter":
                response["result"] = self._set_device_parameter(
                    params.get("track_index", 0),
                    params.get("device_index", 0),
                    params.get("parameter_index", 0),
                    params.get("value", 0.0),
                )
            else:
                response["status"] = "error"
                response["message"] = "Unknown command: " + command_type
        except Exception as e:
            return self._command_error_response(command_type, e)

        return response

    # Command implementations

    def _get_script_info(self):
        """Handshake payload for MCP server version / capability checks."""
        return {
            "name": SCRIPT_NAME,
            "script_version": SCRIPT_VERSION,
            "protocol_version": PROTOCOL_VERSION,
            "port": getattr(self, "_port", DEFAULT_PORT),
            "capabilities": list(SCRIPT_CAPABILITIES),
            "snapshot_schema": "ableton_mcp_snapshot_v2",
        }
    
    def _safe_song_property(self, attr, cast, default):
        """Read self._song.<attr> with cast, returning default on common failures.
        Catches only narrow exceptions so genuine bugs still surface."""
        try:
            return cast(getattr(self._song, attr))
        except (AttributeError, TypeError, ValueError, RuntimeError, OverflowError):
            return default

    def _get_session_info(self):
        """Get information about the current session"""
        try:
            result = {
                "tempo": self._song.tempo,
                "signature_numerator": self._song.signature_numerator,
                "signature_denominator": self._song.signature_denominator,
                "track_count": len(self._song.tracks),
                "return_track_count": len(self._song.return_tracks),
                "master_track": {
                    "name": "Master",
                    "volume": self._song.master_track.mixer_device.volume.value,
                    "panning": self._song.master_track.mixer_device.panning.value
                },
                # Read via _safe_song_property so an attribute missing on a
                # given Live version falls back to its default.
                "is_playing":        self._safe_song_property("is_playing",        bool,  False),
                "current_song_time": self._safe_song_property("current_song_time", float, 0.0),
                "song_length":       self._safe_song_property("song_length",       float, 0.0),
                "loop":              self._safe_song_property("loop",              bool,  False),
                "loop_start":        self._safe_song_property("loop_start",        float, 0.0),
                "loop_length":       self._safe_song_property("loop_length",       float, 0.0),
            }
            result.update({
                "root_note": self._safe_song_property("root_note", int, None),
                "scale_name": self._safe_song_property("scale_name", str, None),
                "name": self._safe_song_property("name", str, "Untitled"),
            })
            result["master_track"].update(self._output_meters(self._song.master_track))
            return result
        except Exception as e:
            self.log_message("Error getting session info: " + str(e))
            raise
    
    def _get_track_info(self, track_index):
        """Get information about a track"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            # Get clip slots
            clip_slots = []
            for slot_index, slot in enumerate(track.clip_slots):
                clip_info = None
                if slot.has_clip:
                    clip = slot.clip
                    clip_info = {
                        "name": clip.name,
                        "length": clip.length,
                        "is_playing": clip.is_playing,
                        "is_recording": clip.is_recording
                    }
                
                if clip_info is not None:
                    clip_info.update(self._clip_type_info(clip))

                clip_slots.append({
                    "index": slot_index,
                    "has_clip": slot.has_clip,
                    "clip": clip_info
                })
            
            # Get devices
            devices = []
            for device_index, device in enumerate(track.devices):
                devices.append({
                    "index": device_index,
                    "name": device.name,
                    "class_name": device.class_name,
                    "type": self._get_device_type(device)
                })
            
            result = {
                "index": track_index,
                "name": track.name,
                "is_audio_track": track.has_audio_input,
                "is_midi_track": track.has_midi_input,
                "mute": track.mute,
                "solo": track.solo,
                "arm": self._safe_arm(track),
                "volume": track.mixer_device.volume.value,
                "panning": track.mixer_device.panning.value,
                "clip_slots": clip_slots,
                "devices": devices
            }
            result.update(self._output_meters(track))
            return result
        except Exception as e:
            self.log_message("Error getting track info: " + str(e))
            raise
    
    def _output_meters(self, track):
        """Read Live Track output meters; unsupported/invalid values are null."""
        result = {}
        for name in ("output_meter_left", "output_meter_right", "output_meter_level"):
            try:
                value = float(getattr(track, name))
                if math.isnan(value) or math.isinf(value) or not 0.0 <= value <= 1.0:
                    value = None
            except (AttributeError, RuntimeError, TypeError, ValueError, OverflowError):
                value = None
            result[name] = value
        return result

    def _cmd_get_transport(self, params):
        song = self._song
        result = {"supported_settings": []}
        keys = ("tempo", "signature_numerator", "signature_denominator", "metronome", "overdub", "arrangement_overdub", "groove_amount", "swing_amount", "root_note", "scale_mode")
        for key in keys + ("is_playing", "current_song_time", "loop", "loop_start", "loop_length"):
            try:
                value = getattr(song, key)
                if isinstance(value, (int, float)) and not isinstance(value, bool): finite_number(value, key)
                result[key] = value
                if key in keys: result["supported_settings"].append(key)
            except (AttributeError, RuntimeError, ValueError) as error:
                result[key] = None
                result.setdefault("unavailable", {})[key] = str(error)
        return result

    def _cmd_set_song_settings(self, params):
        if not params or set(params) - SONG_SETTING_FIELDS:
            raise ValueError("Unknown or empty song settings; loop/warp and recording writes are not supported here")
        changes = []
        for key, value in params.items():
            try: getattr(self._song, key)
            except (AttributeError, RuntimeError): raise ValueError(key + " is unsupported on this host")
            changes.append((self._song, key, song_setting_value(key, value)))
        return self._transaction(changes, lambda: self._cmd_get_transport({}))

    def _cmd_jump_to_cue(self, params):
        cues = self._song.cue_points
        index = strict_index(params.get("cue_index"), "cue_index", len(cues))
        cue = cues[index]
        self._check_identity(cue, params.get("cue_id"), True)
        return self._set_current_song_time(cue.time)

    def _cmd_stop_all_clips(self, params):
        self._song.stop_all_clips()
        return {"stop_requested": True}

    def _set_current_song_time(self, time_val):
        value = finite_number(time_val, "time", 0, 1e9)
        if self._song.is_playing: raise ValueError("Stop playback before a verified playhead seek")
        return self._transaction([(self._song, "current_song_time", value)],
                                 lambda: {"time": float(self._song.current_song_time)})

    def _set_tempo(self, tempo):
        value = finite_number(tempo, "tempo", 20, 999)
        return self._transaction([(self._song, "tempo", value)], lambda: {"tempo": float(self._song.tempo)})

    def _start_playback(self):
        self._song.start_playing()
        return DeferredOperation(lambda: {"is_playing": True} if self._song.is_playing else _WAIT_FOR_TICK, max_ticks=20)

    def _stop_playback(self):
        self._song.stop_playing()
        return DeferredOperation(lambda: {"is_playing": False} if not self._song.is_playing else _WAIT_FOR_TICK, max_ticks=20)


    def _cmd_get_tracks_overview(self, params):
        limit = strict_index(params.get("limit", 128), "limit")
        if not 1 <= limit <= 128: raise ValueError("limit must be 1..128")
        tracks = self._song.tracks
        result = []
        for i, track in enumerate(tracks[:limit]):
            slots = track.clip_slots
            result.append(self._target_record(track, track_index=i,
                type="audio" if track.has_audio_input else "midi" if track.has_midi_input else "other",
                clips=sum(1 for slot in slots[:128] if slot.has_clip), clips_truncated=len(slots)>128,
                devices=len(track.devices), mute=bool(track.mute), solo=bool(track.solo), arm=self._safe_arm(track)))
        return {"tempo": float(self._song.tempo), "track_count": len(tracks), "tracks": result, "truncated": len(tracks)>limit}

    def _cmd_check_arrangement_sync(self, params):
        bar = finite_number(params.get("bar_beats", 4.0), "bar_beats", .001, 128)
        tracks = self._song.tracks
        state = {"bar_beats": bar, "tracks_with_clips": 0, "total_clips": 0, "off_grid": 0, "overlaps": 0, "gaps": 0,
                 "problems": [], "truncated": len(tracks)>128, "unavailable_tracks": []}
        iterator = iter(enumerate(tracks[:128]))
        deadline = _command_clock() + 5.0
        def finish():
            state["in_sync"] = None if state["truncated"] or state["unavailable_tracks"] else state["off_grid"] == 0 and state["overlaps"] == 0
            return state
        def step():
            if _command_clock() >= deadline:
                state["truncated"] = True; return finish()
            try: index, track = next(iterator)
            except StopIteration: return finish()
            try: collection = track.arrangement_clips
            except (AttributeError, RuntimeError):
                state["unavailable_tracks"].append(index); return _WAIT_FOR_TICK
            remaining = 1024 - state["total_clips"]
            if remaining <= 0:
                state["truncated"] = True; return finish()
            limit = min(128, remaining)
            if len(collection)>limit: state["truncated"] = True
            clips = sorted(collection[:limit], key=lambda clip: clip.start_time)
            if clips: state["tracks_with_clips"] += 1
            previous_end = None
            for clip in clips:
                start = finite_number(clip.start_time, "clip start")
                end = finite_number(clip.end_time, "clip end", start)
                state["total_clips"] += 1
                if abs(start/bar - round(start/bar)) > 1e-4:
                    state["off_grid"] += 1
                    if len(state["problems"])<20: state["problems"].append({"track_index":index,"clip":str(clip.name)[:256],"issue":"off_grid","start":start})
                if previous_end is not None:
                    delta=start-previous_end
                    if delta>1e-4: state["gaps"]+=1
                    elif delta < -1e-4:
                        state["overlaps"]+=1
                        if len(state["problems"])<20: state["problems"].append({"track_index":index,"clip":str(clip.name)[:256],"issue":"overlap","start":start})
                previous_end = end if previous_end is None else max(previous_end,end)
            return _WAIT_FOR_TICK
        return DeferredOperation(step, max_ticks=130)


    def _cmd_search_browser(self, params):
        query = params.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 256: raise ValueError("query must be 1..256 characters")
        max_results = strict_index(params.get("max_results", 20), "max_results")
        max_nodes = strict_index(params.get("max_nodes", 1500), "max_nodes")
        max_depth = strict_index(params.get("max_depth", 12), "max_depth")
        max_ms = finite_number(params.get("max_ms", 2000), "max_ms", 10, 5000)
        if not 1 <= max_results <= 100 or not 1 <= max_nodes <= 1500 or max_depth > 12: raise ValueError("Browser search limit out of range")
        categories = ("instruments", "sounds", "drums", "audio_effects", "midi_effects", "plugins", "packs", "samples", "max_for_live", "user_library")
        category = params.get("category")
        if category is not None and category not in categories: raise ValueError("Unknown browser category")
        browser = self.application().browser
        roots, unavailable = [], []
        for name in ((category,) if category else categories):
            try: roots.append((getattr(browser, name), name, 0))
            except (AttributeError, RuntimeError): unavailable.append(name)
        stack = [iter(roots)]
        state = {"visited": 0, "results": [], "truncated": False, "reason": None}
        deadline = _command_clock() + max_ms / 1000.0
        def result(reason=None):
            return {"results": state["results"], "visited": state["visited"], "truncated": state["truncated"] or reason is not None,
                    "reason": reason or state["reason"], "unavailable_categories": unavailable}
        def step():
            tick_deadline = _command_clock() + .005
            for _ in range(32):
                if _command_clock() >= deadline: return result("time_limit")
                if _command_clock() >= tick_deadline: return _WAIT_FOR_TICK
                if state["visited"] >= max_nodes: return result("node_limit")
                if len(state["results"]) >= max_results: return result("result_limit")
                if not stack: return result()
                try: item, path, depth = next(stack[-1])
                except StopIteration:
                    stack.pop(); continue
                state["visited"] += 1
                try:
                    name = str(item.name)
                    if query.lower() in name.lower():
                        state["results"].append({"name": name[:256], "path": path[:1024], "uri": str(getattr(item, "uri", ""))[:2048], "is_loadable": bool(getattr(item, "is_loadable", False))})
                    if depth >= max_depth:
                        state["truncated"] = True; state["reason"] = "depth_limit"
                    else:
                        # Capture parent path/depth now; do not close over mutable loop variables.
                        def children(source, parent_path, parent_depth):
                            for child in source:
                                yield child, parent_path + "/" + str(child.name)[:256], parent_depth + 1
                        stack.append(iter(children(getattr(item, "children", ()), path, depth)))
                except (AttributeError, RuntimeError):
                    state["truncated"] = True; state["reason"] = "unavailable_node"
            return _WAIT_FOR_TICK
        return DeferredOperation(step, max_ticks=100)


    def _addressed_clip(self, params, writing=False):
        track, kind, index = self._resolve_track(params, writing)
        if kind != "track": raise ValueError("Clips require a regular track")
        location = params.get("location")
        if location not in ("session", "arrangement"):
            raise ValueError("An explicit location (session or arrangement) is required")
        clip_index = strict_index(params.get("clip_index"), "clip_index")
        if location == "session":
            slots = track.clip_slots
            slot = slots[strict_index(clip_index, "clip_index", len(slots))]
            if not slot.has_clip: raise ValueError("Session slot is empty")
            clip = slot.clip
        else:
            try: clips = track.arrangement_clips
            except (AttributeError, RuntimeError): raise ValueError("Arrangement addressing is unsupported on this host")
            clip = clips[strict_index(clip_index, "clip_index", len(clips))]
        self._check_identity(clip, params.get("clip_id"), writing)
        if not getattr(clip, "is_midi_clip", False): raise ValueError("Clip is not MIDI")
        self._checked_midi_clip_type_for_write(clip)
        return clip

    def _bounded_native_notes(self, clip):
        method = getattr(clip, "get_all_notes_extended", None)
        if not callable(method): raise ValueError("Stable note IDs are unsupported on this host")
        notes = method()
        if len(notes) > 10000: raise ValueError("Clip exceeds 10000-note limit")
        return notes

    def _native_note_dict(self, note):
        result = {"note_id": int(note.note_id)}
        for field in ("pitch", "start_time", "duration", "velocity", "mute", "probability", "velocity_deviation", "release_velocity"):
            if hasattr(note, field): result[field] = getattr(note, field)
        return result

    def _cmd_get_notes(self, params):
        clip = self._addressed_clip(params)
        notes = self._bounded_native_notes(clip)
        return self._target_record(clip, location=params["location"], clip_index=params["clip_index"],
                                  notes=[self._native_note_dict(n) for n in notes], count=len(notes))

    def _cmd_modify_notes(self, params):
        edits = params.get("notes")
        if not isinstance(edits, list) or not 1 <= len(edits) <= 10000:
            raise ValueError("notes must contain 1..10000 ID-addressed edits")
        clip = self._addressed_clip(params, True)
        apply = getattr(clip, "apply_note_modifications", None)
        if not callable(apply): raise ValueError("ID-preserving note modifications are unsupported")
        native = self._bounded_native_notes(clip)
        by_id = {int(note.note_id): note for note in native}
        if len(by_id) != len(native): raise ValueError("Host returned duplicate note IDs")
        before, requested, seen = {}, {}, set()
        fields = set(NOTE_DEFAULTS) | {"pitch"}
        for edit in edits:
            if not isinstance(edit, dict): raise ValueError("Each note edit must be an object")
            nid = strict_index(edit.get("note_id"), "note_id")
            if nid in seen or nid not in by_id: raise ValueError("Duplicate or stale note_id")
            seen.add(nid)
            if set(edit) - fields - {"note_id"}: raise ValueError("Unknown note field")
            note = by_id[nid]
            original = self._native_note_dict(note)
            merged = dict(original); merged.update(edit)
            normalized = normalize_note_specs([merged])[0]
            updates = {key: normalized[key] for key in edit if key != "note_id"}
            if not updates: raise ValueError("Note edit has no changed fields")
            if any(not hasattr(note, key) for key in updates): raise ValueError("Requested note field is unsupported")
            before[nid] = {key: original[key] for key in updates}
            requested[nid] = updates
        def write_values(vector, values):
            mapping = {int(n.note_id): n for n in vector}
            if any(nid not in mapping for nid in values): raise ValueError("Note ID disappeared before restore")
            for nid, updates in values.items():
                for key, value in updates.items(): setattr(mapping[nid], key, value)
            apply(vector)
        state = {"error": None, "restoring": False}
        try: write_values(native, requested)
        except Exception as error: state["error"] = error
        def verify(values):
            current = {int(n.note_id): n for n in self._bounded_native_notes(clip)}
            for nid, updates in values.items():
                if nid not in current: raise ValueError("Note ID disappeared")
                for key, value in updates.items():
                    if not values_equal(getattr(current[nid], key), value): raise ValueError("Note readback mismatch")
        def cleanup(failed):
            if failed and not state["restoring"]:
                write_values(self._bounded_native_notes(clip), before)
        def step():
            if state["restoring"]:
                try:
                    verify(before)
                except Exception as error:
                    raise CommandFailure("note_mutation_failed", str(state["error"]), {"rollback_complete": False, "rollback_error": str(error)})
                raise CommandFailure("note_mutation_failed", str(state["error"]), {"rollback_complete": True})
            try:
                if state["error"]: raise state["error"]
                verify(requested)
                return {"modified_ids": sorted(requested), "location": params["location"], "clip_id": self._identity_for(clip)}
            except Exception as error:
                state["error"] = error; state["restoring"] = True
                try: write_values(self._bounded_native_notes(clip), before)
                except Exception as restore_error:
                    raise CommandFailure("note_mutation_failed", str(error), {"rollback_complete": False, "rollback_error": str(restore_error)})
                return _WAIT_FOR_TICK
        return DeferredOperation(step, cleanup, max_ticks=4)


    def _resolve_device(self, params, writing=False):
        track, kind, index = self._resolve_track(params, writing)
        path = params.get("device_path", [params.get("device_index", 0)])
        if not isinstance(path, list) or not path or len(path) > 9 or len(path) % 2 == 0:
            raise ValueError("device_path must be an odd-length list of device/chain indices, at most 9")
        parent = track
        device = None
        for offset, value in enumerate(path):
            if offset % 2 == 0:
                devices = parent.devices
                device = devices[strict_index(value, "device_index", len(devices))]
            else:
                if not getattr(device, "can_have_chains", False): raise ValueError("Device has no chains")
                chains = device.chains
                parent = chains[strict_index(value, "chain_index", len(chains))]
        self._check_identity(device, params.get("device_id"), writing)
        expected = params.get("expected_class")
        if expected is not None and device.class_name != expected:
            raise CommandFailure("stale_target", "Device class changed")
        return track, device, path

    def _device_record(self, device, path, budget, depth=0):
        if budget[0] <= 0: return {"truncated": True}
        budget[0] -= 1
        result = self._target_record(device, device_path=path, class_name=str(device.class_name))
        parameters = device.parameters
        result["parameters"] = [dict(self._parameter_report(p), parameter_index=i, name=str(p.name),
            parameter_id=self._identity_for(p), is_enabled=bool(getattr(p, "is_enabled", True))) for i, p in enumerate(parameters[:128])]
        result["parameters_truncated"] = len(parameters) > 128
        result["can_have_chains"] = bool(getattr(device, "can_have_chains", False))
        if result["can_have_chains"]:
            chains = device.chains
            result["chains"] = []
            if depth < 4:
                for ci, chain in enumerate(chains[:32]):
                    if budget[0] <= 0: break
                    children = []
                    for di, child in enumerate(chain.devices[:128]):
                        if budget[0] <= 0: break
                        children.append(self._device_record(child, path + [ci, di], budget, depth + 1))
                    result["chains"].append(self._target_record(chain, chain_index=ci, devices=children))
            result["chains_truncated"] = len(chains) > len(result["chains"]) or budget[0] <= 0
        return result

    def _cmd_get_device_chain(self, params):
        track, kind, index = self._resolve_track(params)
        budget = [128]
        devices = []
        for i, device in enumerate(track.devices[:128]):
            if budget[0] <= 0: break
            devices.append(self._device_record(device, [i], budget))
        return self._target_record(track, track_index=index, track_type=kind, devices=devices,
                                   truncated=budget[0] <= 0 or len(track.devices) > len(devices))

    def _parse_display(self, text):
        if not isinstance(text, str): raise ValueError("Display value must include explicit units")
        match = re.fullmatch(r"\s*([-+]?(?:\d+(?:\.\d+)?|\.\d+))\s*(Hz|kHz|ms|s|dB|%|)\s*", text, re.I)
        if not match: raise ValueError("Unsupported or ambiguous display unit")
        number = finite_number(float(match.group(1)), "display")
        unit = match.group(2).lower()
        scale, canonical = {"khz": (1000, "hz"), "ms": (.001, "s")}.get(unit, (1, unit))
        return number * scale, canonical

    def _value_for_display(self, param, wanted):
        if getattr(param, "is_quantized", False):
            items = list(param.value_items)
            matches = [i for i, item in enumerate(items) if str(item) == wanted]
            if len(matches) != 1: raise ValueError("Quantized display value is missing or ambiguous")
            return finite_number(param.min + matches[0], "parameter", param.min, param.max)
        target, unit = self._parse_display(wanted)
        def read(value):
            number, found_unit = self._parse_display(str(param.str_for_value(value)))
            if found_unit != unit: raise ValueError("Display units do not match")
            return number
        low, high = float(param.min), float(param.max)
        samples = [read(low + (high - low) * i / 32.0) for i in range(33)]
        increasing = samples[-1] > samples[0]
        if samples[-1] == samples[0] or any((b < a if increasing else b > a) for a, b in zip(samples, samples[1:])):
            raise ValueError("Nonmonotonic or ambiguous display mapping")
        if not min(samples) <= target <= max(samples): raise ValueError("Display value outside supported range")
        for _ in range(48):
            middle = (low + high) / 2
            if (read(middle) < target) == increasing: low = middle
            else: high = middle
        value = (low + high) / 2
        if abs(read(value) - target) > max(1e-6, abs(target) * .001):
            raise ValueError("Display value cannot be resolved without ambiguity")
        return value

    def _cmd_set_device_parameter_value(self, params):
        if set(params) - DEVICE_PARAMETER_EDIT_FIELDS:
            raise ValueError("Unknown device edit field")
        track, device, path = self._resolve_device(params, True)
        parameters = device.parameters
        index = strict_index(params.get("parameter_index"), "parameter_index", len(parameters))
        parameter = parameters[index]
        self._check_identity(parameter, params.get("parameter_id"), True)
        if not getattr(parameter, "is_enabled", True): raise ValueError("Parameter is disabled")
        if ("value" in params) == ("display_value" in params): raise ValueError("Give exactly one of value or display_value")
        value = (finite_number(params["value"], "parameter", parameter.min, parameter.max) if "value" in params
                 else self._value_for_display(parameter, params["display_value"]))
        if getattr(parameter, "is_quantized", False) and value != int(value): raise ValueError("Quantized value must be an integer")
        return self._transaction([(parameter, "value", value)], lambda: self._parameter_report(parameter))

    def _cmd_get_rack(self, params):
        _, rack, path = self._resolve_device(params)
        if not getattr(rack, "can_have_chains", False): raise ValueError("Selected device is not a rack")
        return self._device_record(rack, path, [128])

    def _cmd_set_rack_chain(self, params):
        if set(params) - {"track_index", "track_type", "target_id", "expected_track_name", "device_path", "device_index", "device_id", "expected_class", "chain_index", "chain_id", "mute", "solo", "volume", "panning"}:
            raise ValueError("Unknown device edit field")
        _, rack, path = self._resolve_device(params, True)
        if not getattr(rack, "can_have_chains", False): raise ValueError("Selected device is not a rack")
        index = strict_index(params.get("chain_index"), "chain_index", len(rack.chains))
        chain = rack.chains[index]
        self._check_identity(chain, params.get("chain_id"), True)
        changes = []
        for key in ("mute", "solo"):
            if key in params:
                if type(params[key]) is not bool: raise ValueError(key + " must be boolean")
                changes.append((chain, key, params[key]))
        for key in ("volume", "panning"):
            if key in params:
                p = getattr(chain.mixer_device, key)
                changes.append((p, "value", finite_number(params[key], key, p.min, p.max)))
        if not changes: raise ValueError("No rack chain change requested")
        return self._transaction(changes, lambda: self._target_record(chain, chain_index=index))

    def _cmd_get_simpler(self, params):
        _, dev, path = self._resolve_device(params)
        if getattr(dev, "class_name", "") != "OriginalSimpler": raise ValueError("Selected device is not Simpler")
        out = self._target_record(dev, device_path=path)
        for key in ("voices", "retrigger", "playback_mode"):
            try: out[key] = getattr(dev, key)
            except (AttributeError, RuntimeError): out[key] = None
        sample = getattr(dev, "sample", None)
        out["sample"] = None if sample is None else {"length": int(sample.length), "sample_rate": int(sample.sample_rate)}
        return out

    def _cmd_edit_simpler(self, params):
        _, dev, path = self._resolve_device(params, True)
        if getattr(dev, "class_name", "") != "OriginalSimpler": raise ValueError("Selected device is not Simpler")
        selector_keys = {"track_index", "track_type", "target_id", "device_path", "device_index", "device_id", "expected_class"}
        if set(params) - selector_keys - {"voices", "retrigger", "playback_mode"}: raise ValueError("Unsupported Simpler edit; sample/warp editing is deferred")
        changes = []
        for key, low, high in (("voices", 1, 32), ("playback_mode", 0, 2)):
            if key in params:
                value = strict_index(params[key], key)
                if not low <= value <= high: raise ValueError(key + " out of range")
                getattr(dev, key)
                changes.append((dev, key, value))
        if "retrigger" in params:
            if type(params["retrigger"]) is not bool: raise ValueError("retrigger must be boolean")
            changes.append((dev, "retrigger", params["retrigger"]))
        if not changes: raise ValueError("No Simpler change requested")
        return self._transaction(changes, lambda: self._cmd_get_simpler(params))

    # ── Device order: move to a chain position, guarded delete ──────────────

    def _device_position(self, holder, device):
        """Index of `device` in holder.devices by identity; None when absent or ambiguous."""
        matches = [i for i, current in enumerate(holder.devices) if same_live_object(current, device)]
        return matches[0] if len(matches) == 1 else None

    def _chain_positions(self, holder):
        """Compact listing of a track's (or rack chain's) devices, in chain order."""
        return [{"position": i, "name": str(d.name), "class_name": str(getattr(d, "class_name", "")),
                 "device_id": self._identity_for(d)} for i, d in enumerate(list(holder.devices)[:128])]

    def _require_move_device(self):
        if not callable(getattr(self._song, "move_device", None)):
            raise CommandFailure("unsupported", "Song.move_device is unavailable on this Live version; "
                                 "devices cannot be reordered here")

    def _device_move_step(self, track, device, position):
        """Move a top-level device of `track` to the final index `position`, checking it at once.

        Returns (step, cancel, failure). failure is an outcome dict when the
        immediate check, right after Song.move_device, saw the move fail (a
        device that landed elsewhere is put back first), else None. step() is
        the second check on a later tick: _WAIT_FOR_TICK, then an outcome dict
        (moved / unchanged, or code + error + rollback_complete). cancel(failed)
        puts an unsettled device back where it was (request cancelled or timed out).

        Song.move_device takes an insertion slot of the current chain (0 = before
        the first device, len = after the last), so a move to the right needs the
        final index + 1; Live's own Push2 script moves right with index + 2 and left
        with index - 1. Its 12.2.2 docstring: "If the device cannot be moved to this
        position, the nearest possible position is chosen. If the device type is not
        valid, a runtime error is raised. Returns the index, where the device was
        moved to."

        The immediate check reads the chain right after the call (LOM structure
        edits are visible at once) and fails synchronously, so a batch stops
        before its next entry. It only fails on evidence: an exception, a device
        seen elsewhere, or a chain still unchanged while Live's own return value
        says the device stayed. A chain still unchanged while the return value
        claims the requested index (or is not an index) is left to the next tick,
        so a host that updates the chain late gets no false failure. After a move
        confirmed at once, the later check only requires the device to still be
        on the track: later entries of the same batch may reorder the chain
        around it.
        """
        origin = self._device_position(track, device)
        if origin is None:
            raise CommandFailure("stale_target", "Device is no longer a top-level device of this track")
        state = {"mode": "confirmed", "waits": 0, "error": None, "settled": False}

        def issue(final):
            current = self._device_position(track, device)
            if current is None:
                raise ValueError("the device left the track")
            return self._song.move_device(device, track, final + 1 if final > current else final)

        def outcome(**fields):
            state["settled"] = True
            fields["from_position"] = origin
            return fields

        def lost():
            return outcome(moved=False, code="move_unverified", rollback_complete=False, position=None,
                           error="The device is no longer a top-level device of this track; inspect the chain")

        def refused(reason):
            return outcome(moved=False, code="move_refused", rollback_complete=True, position=origin,
                           error="%s; nothing changed" % reason)

        def misplaced(current):
            return "Live placed the device at position %d instead of %d%s" % (current, position, MOVE_ORDER_HINT)

        def back_text(message, current):
            back = current == origin
            return back, message + ("; the device is at position %d, where it started" % origin if back else
                                    "; it could not be put back at position %d, inspect the chain" % origin)

        def put_back_now(current, message):
            try:
                issue(origin)
            except Exception as error:
                return outcome(moved=False, code="move_failed", rollback_complete=False, position=current,
                               error=message + "; moving it back failed: " + lom_error_text(error))
            now = self._device_position(track, device)
            back, text = back_text(message, now)
            return outcome(moved=False, code="move_failed", rollback_complete=back, position=now, error=text)

        def check_now(returned, error):
            current = self._device_position(track, device)
            if current == position:
                return None
            if current is None:
                return lost()
            if current != origin:
                return put_back_now(current, misplaced(current))
            if error is not None:
                return outcome(moved=False, code="move_failed", rollback_complete=True, position=origin,
                               error="Live refused the move: %s; the device is at position %d, where it started"
                               % (error, origin))
            if isinstance(returned, int) and not isinstance(returned, bool) and returned == origin:
                return refused("Live kept the device at position %d instead of %d%s" % (origin, position, MOVE_ORDER_HINT))
            state["mode"] = "late"  # Live may show the new order only on a later tick
            return None

        def step():
            current = self._device_position(track, device)
            if state["mode"] == "confirmed":
                return lost() if current is None else outcome(moved=True, position=current)
            if state["mode"] == "restore":
                back, text = back_text(state["error"], current)
                return outcome(moved=False, code="move_failed", rollback_complete=back, position=current, error=text)
            if current == position:
                return outcome(moved=True, position=position)
            if current == origin and state["waits"] < 1:
                state["waits"] += 1  # one extra tick in case the host updates late
                return _WAIT_FOR_TICK
            if current == origin:
                return refused("Live kept the device at position %d instead of %d%s" % (origin, position, MOVE_ORDER_HINT))
            if current is None:
                return lost()
            state["error"] = misplaced(current)
            try:
                issue(origin)
            except Exception as error:
                return outcome(moved=False, code="move_failed", rollback_complete=False, position=current,
                               error=state["error"] + "; moving it back failed: " + lom_error_text(error))
            state["mode"] = "restore"
            return _WAIT_FOR_TICK

        def cancel(failed_request):
            if failed_request and not state["settled"]:
                current = self._device_position(track, device)
                if current is not None and current != origin:
                    issue(origin)

        if origin == position:
            return (lambda: outcome(moved=False, unchanged=True, position=origin)), cancel, None
        returned = error = None
        try:
            returned = issue(position)
        except Exception as caught:
            error = lom_error_text(caught)
        failure = check_now(returned, error)
        if failure is not None:
            return (lambda: failure), cancel, failure
        return step, cancel, None

    def _move_failure(self, result, track):
        return CommandFailure(result["code"], result["error"], {
            "rollback_complete": result["rollback_complete"], "position": result["position"],
            "from_position": result["from_position"], "devices": self._chain_positions(track)})

    def _cmd_move_device(self, params):
        """Move one top-level device to a final index of its own track's chain.

        A failure seen right after Song.move_device is raised at once (the device
        is put back first); the result is read again on the next tick.
        """
        unknown = set(params) - MOVE_DEVICE_FIELDS
        if unknown:
            raise ValueError("Unknown move_device field(s): " + ", ".join(sorted(unknown)))
        path = params.get("device_path")
        if isinstance(path, list) and len(path) > 1:
            raise CommandFailure("unsupported", RACK_MOVE_REFUSAL)
        if "position" not in params:
            raise ValueError("position is required: the device's final index in the track's chain (0 = first)")
        position = strict_index(params["position"], "position")
        track, device, path = self._resolve_device(params, True)
        count = len(track.devices)
        if position >= count:
            raise IndexError("position %d is out of range: the chain has %d device(s), so use 0..%d"
                             % (position, count, count - 1))
        self._require_move_device()
        step, cancel, failure = self._device_move_step(track, device, position)
        if failure is not None:
            raise self._move_failure(failure, track)

        def finish():
            result = step()
            if result is _WAIT_FOR_TICK:
                return result
            if result.get("code"):
                raise self._move_failure(result, track)
            # position is where the device is now: later entries of a batch may have shifted it.
            return {"moved": result["moved"], "position": result["position"],
                    "from_position": result["from_position"], "device_name": str(device.name),
                    "device_id": self._identity_for(device), "track_index": params.get("track_index", 0),
                    "track_type": params.get("track_type", "track"), "target_id": self._identity_for(track),
                    "requested_position": position, "devices": self._chain_positions(track)}
        return DeferredOperation(finish, cancel, max_ticks=4)

    def _cmd_delete_device(self, params):
        """Remove one identified device, also inside rack chains.

        Adapted from upstream PR #156 ("Add guarded delete_device", dowagercode,
        MIT). Deletion runs under the delete safety category, off by default.
        The removal is only checked on the next tick: delete_device returns
        nothing, so a device still listed right after the call cannot be told
        apart from a host that updates the chain late, and failing at once
        could report a deletion that does happen.
        """
        unknown = set(params) - DEVICE_SELECTOR_FIELDS
        if unknown:
            raise ValueError("Unknown delete_device field(s): " + ", ".join(sorted(unknown)))
        track, device, path = self._resolve_device(params, True)
        parent = track
        for offset in range(1, len(path), 2):
            parent = parent.devices[path[offset - 1]].chains[path[offset]]
        delete = getattr(parent, "delete_device", None)
        if not callable(delete):
            raise CommandFailure("unsupported", "This Live version cannot delete devices here")
        name = str(device.name)
        delete(path[-1])

        def deleted():
            if any(same_live_object(device, current) for current in parent.devices):
                raise CommandFailure("delete_unverified", "Device deletion not observed; do not automatically retry")
            return {"deleted": True, "device_name": name, "device_path": path,
                    "devices": self._chain_positions(parent)}
        return DeferredOperation(deleted)


    def _cmd_get_structure(self, params):
        limit = strict_index(params.get("limit", 128), "limit")
        if not 1 <= limit <= 128:
            raise ValueError("limit must be 1..128")
        tracks, scenes = list(self._song.tracks), list(self._song.scenes)
        return {"tracks": [self._target_record(t, track_index=i, track_type="track") for i, t in enumerate(tracks[:limit])],
                "scenes": [self._target_record(s, scene_index=i) for i, s in enumerate(scenes[:limit])],
                "truncated": len(tracks) > limit or len(scenes) > limit}

    def _resolve_scene(self, params):
        scenes = self._song.scenes
        index = strict_index(params.get("scene_index"), "scene_index", len(scenes))
        scene = scenes[index]
        self._check_identity(scene, params.get("scene_id"), True)
        return scene, index

    def _owned_track_cleanup(self, track):
        matches = [i for i, current in enumerate(self._song.tracks) if same_live_object(current, track)]
        if len(matches) == 1:
            self._song.delete_track(matches[0])
        elif matches:
            raise CommandFailure("cleanup_failed", "Owned track identity is ambiguous")

    def _create_owned(self, collection, create, remove):
        before = list(collection())
        try:
            create()
        except Exception as error:
            fresh = [obj for obj in collection() if not any(same_live_object(obj, old) for old in before)]
            details = {"rollback_requested": False, "rollback_complete": not fresh}
            if len(fresh) == 1:
                try:
                    remove(fresh[0])
                    details["rollback_requested"] = True
                    details["rollback_complete"] = not any(same_live_object(fresh[0], obj) for obj in collection())
                except Exception as cleanup_error:
                    details["cleanup_error"] = str(cleanup_error)
            raise CommandFailure("create_failed", str(error), details)
        fresh = [obj for obj in collection() if not any(same_live_object(obj, old) for old in before)]
        if len(fresh) != 1:
            raise CommandFailure("ownership_unknown", "Cannot identify created object; inspect the set before retrying")
        return fresh[0]

    def _cmd_edit_structure(self, params):
        action = params.get("action")
        if not isinstance(action, str) or action not in STRUCTURE_ACTIONS:
            raise ValueError("Unsupported structural action")
        if set(params) - STRUCTURE_FIELDS:
            raise ValueError("Unknown structural field")
        self._check_safety("edit_structure", category=structure_category(action))
        name = params.get("name")
        if name is not None and (not isinstance(name, str) or len(name) > 256):
            raise ValueError("name must be a string of at most 256 characters")
        if action.startswith("rename_") and name is None:
            raise ValueError("name is required")
        if action == "create_track":
            kind = params.get("kind", "midi")
            if kind not in ("midi", "audio"):
                raise ValueError("kind must be midi or audio")
            length = finite_number(params["clip_length"], "clip_length", .001, 65536) if "clip_length" in params else None
            if length is not None and (kind != "midi" or not self._song.scenes):
                raise ValueError("Compound clip creation needs a MIDI track and an existing scene")
            track = self._create_owned(lambda: self._song.tracks,
                lambda: getattr(self._song, "create_" + kind + "_track")(-1), self._owned_track_cleanup)
            try:
                if name is not None: track.name = name
                if length is not None:
                    if track.clip_slots[0].has_clip: raise ValueError("New track slot unexpectedly occupied")
                    track.clip_slots[0].create_clip(length)
            except Exception as error:
                try:
                    self._owned_track_cleanup(track)
                except Exception as cleanup_error:
                    raise CommandFailure("compound_create_failed", str(error), {"rollback_complete": False, "cleanup_error": str(cleanup_error)})
                raise CommandFailure("compound_create_failed", str(error), {"rollback_requested": True})
            def report():
                index = next((i for i, current in enumerate(self._song.tracks) if same_live_object(current, track)), None)
                if index is None: raise CommandFailure("stale_target", "Created track disappeared")
                return self._target_record(track, track_index=index, track_type="track")
            return DeferredOperation(report, lambda failed: self._owned_track_cleanup(track) if failed else None)
        if action in ("create_scene", "duplicate_scene", "delete_scene", "rename_scene"):
            if action != "create_scene": scene, index = self._resolve_scene(params)
            if action == "rename_scene":
                return self._transaction([(scene, "name", name)], lambda: self._target_record(scene, scene_index=index))
            if action == "delete_scene":
                self._song.delete_scene(index)
                def deleted():
                    if any(same_live_object(scene, current) for current in self._song.scenes):
                        raise CommandFailure("delete_unverified", "Scene deletion not observed; do not automatically retry")
                    return {"deleted": True}
                return DeferredOperation(deleted)
            def remove_scene(owned):
                matches = [i for i, scene in enumerate(self._song.scenes) if same_live_object(scene, owned)]
                if len(matches) == 1: self._song.delete_scene(matches[0])
            owned = self._create_owned(lambda: self._song.scenes,
                lambda: self._song.create_scene(-1) if action == "create_scene" else self._song.duplicate_scene(index), remove_scene)
            def cleanup(failed):
                if failed:
                    matches = [i for i, s in enumerate(self._song.scenes) if same_live_object(s, owned)]
                    if len(matches) == 1: self._song.delete_scene(matches[0])
            try:
                if name is not None: owned.name = name
            except Exception:
                cleanup(True)
                raise
            return DeferredOperation(lambda: self._target_record(owned, scene_index=next(i for i, s in enumerate(self._song.scenes) if same_live_object(s, owned))), cleanup)
        track, kind, index = self._resolve_track(params, True)
        if kind != "track": raise ValueError("Structural edits require a regular track")
        if action == "rename_track":
            return self._transaction([(track, "name", name)], lambda: self._target_record(track, track_index=index))
        if action == "delete_track":
            self._song.delete_track(index)
            def deleted():
                if any(same_live_object(track, current) for current in self._song.tracks):
                    raise CommandFailure("delete_unverified", "Track deletion not observed; do not automatically retry")
                return {"deleted": True}
            return DeferredOperation(deleted)
        if action == "duplicate_track":
            owned = self._create_owned(lambda: self._song.tracks,
                lambda: self._song.duplicate_track(index), self._owned_track_cleanup)
            return DeferredOperation(lambda: self._target_record(owned, track_index=next(i for i, t in enumerate(self._song.tracks) if same_live_object(t, owned))), lambda failed: self._owned_track_cleanup(owned) if failed else None)
        slots = track.clip_slots
        slot = slots[strict_index(params.get("clip_index"), "clip_index", len(slots))]
        if not slot.has_clip: raise ValueError("Source clip slot is empty")
        clip = slot.clip
        self._check_identity(clip, params.get("clip_id"), True)
        if action == "rename_clip":
            return self._transaction([(clip, "name", name)], lambda: self._target_record(clip))
        if action == "delete_clip":
            slot.delete_clip()
            def deleted():
                if slot.has_clip: raise CommandFailure("delete_unverified", "Clip slot is still occupied")
                return {"deleted": True}
            return DeferredOperation(deleted)
        dest = slots[strict_index(params.get("destination_index"), "destination_index", len(slots))]
        self._check_identity(dest, params.get("destination_slot_id"), True)
        if dest.has_clip: raise ValueError("Destination clip slot is occupied")
        owned = self._create_owned(lambda: [dest.clip] if dest.has_clip else [],
            lambda: slot.duplicate_clip_to(dest),
            lambda obj: dest.delete_clip() if dest.has_clip and same_live_object(dest.clip, obj) else None)
        def cleanup(failed):
            if failed and dest.has_clip and same_live_object(dest.clip, owned): dest.delete_clip()
        return DeferredOperation(lambda: self._target_record(owned), cleanup)


    def _routing_record(self, track, kind, index):
        result = self._target_record(track, track_type=kind, track_index=index)
        for key, attr in ROUTING_FIELDS:
            try:
                options = list(getattr(track, "available_" + attr + "s"))
                if len(options) > 256:
                    raise ValueError("Too many routing choices")
                current = getattr(track, attr)
                result[key] = str(current.display_name)
                result["available_" + key] = [str(option.display_name) for option in options]
            except (AttributeError, RuntimeError, ValueError) as error:
                result[key] = None
                result.setdefault("unavailable", {})[key] = str(error)
        return result

    def _cmd_get_track_routing(self, params):
        return self._routing_record(*self._resolve_track(params))

    def _routing_choice(self, wanted, options):
        if not isinstance(wanted, str):
            raise ValueError("Routing choices must be exact display-name strings")
        matches = [choice for choice in options if choice.display_name == wanted]
        if len(matches) != 1:
            raise ValueError("Routing choice is missing or ambiguous; use the current available list")
        return matches[0]

    def _cmd_set_track_routing(self, params):
        fields = dict(ROUTING_FIELDS)
        if set(params) - set(fields) - {"track_index", "track_type", "target_id", "expected_track_name"}:
            raise ValueError("Unknown routing field")
        track, kind, index = self._resolve_track(params, True)
        changes = []
        restore = []
        for direction in ("input", "output"):
            type_key, channel_key = direction + "_type", direction + "_channel"
            if type_key not in params and channel_key not in params:
                continue
            type_attr, channel_attr = fields[type_key], fields[channel_key]
            old_type, old_channel = getattr(track, type_attr), getattr(track, channel_attr)
            restore.extend([(track, type_attr, old_type), (track, channel_attr, old_channel)])
            new_type = old_type
            if type_key in params:
                options = list(getattr(track, "available_" + type_attr + "s"))
                if len(options) > 256: raise ValueError("Too many routing choices")
                new_type = self._routing_choice(params[type_key], options)
                changes.append((track, type_attr, new_type))
            if channel_key in params:
                if not same_live_object(new_type, old_type):
                    raise ValueError("Change routing type first, then read its channels before selecting a channel")
                options = list(getattr(track, "available_" + channel_attr + "s"))
                if len(options) > 256: raise ValueError("Too many routing choices")
                changes.append((track, channel_attr, self._routing_choice(params[channel_key], options)))
        if not changes:
            raise ValueError("No routing change requested")
        return self._transaction(changes, lambda: self._routing_record(track, kind, index), restore_changes=restore)


    def _parameter_report(self, param, unit=None):
        value = finite_number(param.value, "parameter value")
        display = str(param.str_for_value(value)) if callable(getattr(param, "str_for_value", None)) else str(param)
        out = {"value": value, "min": float(param.min), "max": float(param.max), "display": display}
        if unit == "dB":
            match = re.fullmatch(r"\s*(-?inf|[-+]?\d+(?:\.\d+)?)\s*dB\s*", display, re.I)
            if match:
                db = float(match.group(1))
                out.update({"db": db if math.isfinite(db) else None, "silence": db == float("-inf")})
        elif unit == "pan":
            match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([LR])\s*", display, re.I)
            if match:
                out["pan_percent"] = float(match.group(1)) * (-1 if match.group(2).upper() == "L" else 1)
        return out

    def _value_for_db(self, param, requested):
        lo, hi = float(param.min), float(param.max)
        if requested in ("-inf", "silence"):
            return lo
        wanted = finite_number(requested, "volume_db")
        def read(value):
            text = str(param.str_for_value(value))
            match = re.fullmatch(r"\s*(-?inf|[-+]?\d+(?:\.\d+)?)\s*dB\s*", text, re.I)
            if not match:
                raise ValueError("Parameter does not expose an unambiguous dB display")
            return float(match.group(1))
        samples = [read(lo + (hi - lo) * i / 16.0) for i in range(17)]
        if any(math.isnan(v) for v in samples) or any(a > b for a, b in zip(samples, samples[1:])):
            raise ValueError("Nonmonotonic dB display mapping")
        if wanted < samples[0] or wanted > samples[-1]:
            raise ValueError("Requested dB is outside parameter range")
        for _ in range(40):
            mid = (lo + hi) / 2.0
            if read(mid) < wanted:
                lo = mid
            else:
                hi = mid
        return hi

    def _mixer_record(self, track, kind, index):
        mixer = track.mixer_device
        out = self._target_record(track, track_type=kind, track_index=index,
            volume=self._parameter_report(mixer.volume, "dB"), panning=self._parameter_report(mixer.panning, "pan"))
        out["sends"] = [dict(self._parameter_report(p, "dB"), send_index=i) for i, p in enumerate(getattr(mixer, "sends", ()))] if kind != "master" else []
        if kind != "master":
            out.update({"mute": bool(track.mute), "solo": bool(track.solo), "arm": self._safe_arm(track)})
        return out

    def _cmd_get_mixer_state(self, params):
        track, kind, index = self._resolve_track(params)
        return self._mixer_record(track, kind, index)

    def _cmd_set_track_mixer(self, params):
        if set(params) - MIXER_EDIT_FIELDS:
            raise ValueError("Unknown mixer fields")
        track, kind, index = self._resolve_track(params, True)
        mixer = track.mixer_device
        changes = []
        if "volume" in params and "volume_db" in params:
            raise ValueError("Specify volume or volume_db, not both")
        for field in ("volume", "panning"):
            if field in params:
                parameter = getattr(mixer, field)
                value = finite_number(params[field], field, parameter.min, parameter.max)
                changes.append((parameter, "value", value))
        if "volume_db" in params:
            changes.append((mixer.volume, "value", self._value_for_db(mixer.volume, params["volume_db"])))
        sends = params.get("sends", {})
        if not isinstance(sends, dict) or len(sends) > 64:
            raise ValueError("sends must be an object with at most 64 indices")
        for key, value in sends.items():
            if kind == "master":
                raise ValueError("Master track has no sends")
            if not isinstance(key, str) or not key.isdigit():
                raise ValueError("Send keys must be decimal indices")
            send = mixer.sends[strict_index(int(key), "send_index", len(mixer.sends))]
            changes.append((send, "value", finite_number(value, "send", send.min, send.max)))
        for field in ("mute", "solo", "arm"):
            if field in params:
                if type(params[field]) is not bool:
                    raise ValueError(field + " must be boolean")
                if kind == "master" or field == "arm" and (kind != "track" or not track.can_be_armed):
                    raise ValueError(field + " is unsupported on this track")
                changes.append((track, field, params[field]))
        exclusive = params.get("exclusive_solo", False)
        if type(exclusive) is not bool:
            raise ValueError("exclusive_solo must be boolean")
        if exclusive and params.get("solo") is not True:
            raise ValueError("exclusive_solo requires solo=true")
        if exclusive:
            for other in list(self._song.tracks) + list(self._song.return_tracks):
                if not same_live_object(other, track) and other.solo:
                    changes.append((other, "solo", False))
        if not changes:
            raise ValueError("No mixer changes requested")
        return self._transaction(changes, lambda: self._mixer_record(track, kind, index))


    # ── Batches and undo history ───────────────────────────────────────────

    def _cmd_batch_commands(self, params):
        """Apply every entry now, in this tick and one undo step; verify on later ticks."""
        entries, stop_on_error = self._preflight_batch(params)
        run = _BatchRun(self, entries, stop_on_error)
        run.apply()
        if run.pending:
            return DeferredOperation(run.verify, run.cleanup, max_ticks=BATCH_MAX_TICKS)
        return run.finish()

    def _batch_refusal(self, command_type):
        if command_type in BATCH_COMMAND_SPECS:
            return None
        if command_type == "batch_commands":
            return "batch_commands cannot be nested"
        if command_type in ("undo", "redo"):
            return command_type + " cannot run inside a batch; the batch opens its own undo step"
        if command_type not in SCRIPT_CAPABILITIES:
            return "Unknown command: " + command_type[:64]
        if not self._is_mutating_command(command_type):
            return "Read commands are not batchable; call " + command_type + " on its own"
        return (command_type + " is not batchable (playback, transport, browser loads, routing "
                "and audio import run as separate calls)")

    def _preflight_batch(self, params):
        """Validate every entry before any runs; return ([(type, params)], stop_on_error)."""
        if set(params) - {"commands", "stop_on_error"}:
            raise ValueError("batch_commands accepts only commands and stop_on_error")
        commands = params.get("commands")
        if not isinstance(commands, list) or not 1 <= len(commands) <= BATCH_MAX_COMMANDS:
            raise ValueError("commands must be a list of 1..%d entries" % BATCH_MAX_COMMANDS)
        stop_on_error = params.get("stop_on_error", True)
        if type(stop_on_error) is not bool:
            raise ValueError("stop_on_error must be a JSON boolean")
        entries, errors, notes, written = [], [], 0, {}
        for index, entry in enumerate(commands):
            command_type = entry.get("type") if isinstance(entry, dict) else None
            try:
                if not isinstance(entry, dict) or set(entry) - {"type", "params"} or not isinstance(command_type, str):
                    raise ValueError('Each entry must be {"type": <command>, "params": {...}}')
                entry_params = entry.get("params", {})
                if not isinstance(entry_params, dict):
                    raise ValueError("params must be an object")
                command_type = BATCH_COMMAND_ALIASES.get(command_type, command_type)
                refusal = self._batch_refusal(command_type)
                if refusal:
                    raise ValueError(refusal)
                run_params, entry_notes = batch_entry_check(command_type, entry_params)
                notes += entry_notes
                category = structure_category(entry_params["action"]) if command_type == "edit_structure" else None
                self._check_safety(command_type, category)
                targets = batch_verified_targets(command_type, entry_params)
                clash = next((written[key] for key in targets if key in written), None)
                if clash is not None:
                    raise ValueError("writes a target already written by command %d; that command's readback "
                                     "check runs after the whole batch and would fail" % clash)
                written.update((key, index) for key in targets)
                entries.append((command_type, run_params))
            except Exception as error:
                # Fail closed: anything unexpected while validating also rejects the batch.
                errors.append({"index": index, "type": command_type[:64] if isinstance(command_type, str) else None,
                               "code": getattr(error, "code", "invalid_request"),
                               "message": str(error)[:BATCH_MESSAGE_LIMIT]})
        if errors:
            first = errors[0]
            more = "" if len(errors) == 1 else " (+%d more invalid command(s))" % (len(errors) - 1)
            raise CommandFailure("batch_invalid", "Batch rejected before execution; nothing was executed. "
                                 "Command %d (%s): %s%s" % (first["index"], first["type"], first["message"], more),
                                 {"executed": 0, "errors": errors})
        if notes > BATCH_MAX_NOTES:
            raise CommandFailure("batch_invalid", "Batch writes %d notes; at most %d per batch. Split it; "
                                 "nothing was executed" % (notes, BATCH_MAX_NOTES), {"executed": 0, "note_count": notes})
        return entries, stop_on_error

    def _history_state(self):
        """Undo availability and recording state; unreadable values are null and listed."""
        song = self._song
        state, unavailable = {}, {}
        for key in ("can_undo", "can_redo", "record_mode", "session_record"):
            try:
                value = getattr(song, key)
                if callable(value):
                    raise TypeError("Song.%s is not a property on this host" % key)
                state[key] = bool(value)
            except (AttributeError, RuntimeError, TypeError) as error:
                state[key] = None
                unavailable[key] = lom_error_text(error)
        def slot_recording(slot):
            try:
                return bool(slot.is_recording)
            except AttributeError:  # older hosts: ask the clip being written instead
                return bool(slot.has_clip and slot.clip.is_recording)
        try:
            tracks = list(song.tracks)
            if len(tracks) > UNDO_SCAN_MAX_TRACKS:
                raise ValueError("more than %d tracks to scan" % UNDO_SCAN_MAX_TRACKS)
            recording = []
            for index, track in enumerate(tracks):
                slot_index = track.playing_slot_index
                if isinstance(slot_index, int) and slot_index >= 0:
                    slots = track.clip_slots
                    if slot_index < len(slots) and slot_recording(slots[slot_index]):
                        recording.append(index)
            state["recording_tracks"] = recording
        except (AttributeError, RuntimeError, ValueError, IndexError, TypeError) as error:
            state["recording_tracks"] = None
            unavailable["recording_tracks"] = lom_error_text(error)
        flags = (state["record_mode"], state["session_record"],
                 None if state["recording_tracks"] is None else bool(state["recording_tracks"]))
        state["recording"] = True if True in flags else None if None in flags else False
        if unavailable:
            state["unavailable"] = unavailable
        return state

    def _cmd_get_undo_state(self, params):
        if params:
            raise ValueError("get_undo_state takes no parameters")
        return self._history_state()

    def _history_step(self, params, kind):
        """Undo or redo Live's top history entry, refusing while recording or when empty."""
        if params:
            raise ValueError(kind + " takes no parameters")
        state = self._history_state()
        if state["recording"] is None:
            raise CommandFailure("recording_state_unknown", "Refusing to %s: Live's recording state could not "
                                 "be read" % kind, {"unavailable": state.get("unavailable", {})})
        if state["recording"]:
            raise CommandFailure("recording_active", "Refusing to %s while Live is recording (Arrangement Record, "
                                 "Session Record or a recording clip slot); stop recording first" % kind)
        flag = "can_" + kind
        if state[flag] is None:
            raise CommandFailure("unsupported", "Song.%s is unavailable on this host; refusing to %s blindly" % (flag, kind))
        if not state[flag]:
            raise CommandFailure("nothing_to_" + kind, "Nothing to %s: Live's %s history is empty" % (kind, kind))
        getattr(self._song, kind)()
        opposite = "can_redo" if kind == "undo" else "can_undo"
        def report():
            after = self._history_state()
            return {"action": kind, "can_undo": after["can_undo"], "can_redo": after["can_redo"],
                    "confirmed": after[opposite] is True}
        # Read the history back on the next tick, after Live applied the step.
        return DeferredOperation(report, max_ticks=2)

    def _cmd_undo(self, params):
        return self._history_step(params, "undo")

    def _cmd_redo(self, params):
        return self._history_step(params, "redo")


    # ── Resample capture (see _CaptureJob) ─────────────────────────────────

    def _cmd_start_capture(self, params):
        """Check every precondition, snapshot the set, create the temporary track; the job does the rest."""
        if set(params) - CAPTURE_START_FIELDS:
            raise ValueError("start_capture accepts only " + ", ".join(sorted(CAPTURE_START_FIELDS)))
        job = getattr(self, "_capture_job", None)
        if job is not None and job.active:
            raise CommandFailure("capture_in_progress", "Capture %s is still %s" % (job.job_id, job.state))
        for category in ("playback", "structure"):
            self._check_safety("start_capture", category=category)
        method = params.get("method", "slot")
        if method not in CAPTURE_METHODS:
            raise ValueError("method must be one of " + ", ".join(CAPTURE_METHODS))
        to_arrangement = params.get("return_to_arrangement", False)
        if type(to_arrangement) is not bool:
            raise ValueError("return_to_arrangement must be a JSON boolean")
        start = finite_number(params.get("start_beat"), "start_beat", 0, 1e6)
        tail = finite_number(params.get("tail_beats", 0.0), "tail_beats", 0, CAPTURE_MAX_TAIL_BEATS)
        song = self._song
        if capture_read(song, "is_playing", False):
            raise CommandFailure("transport_running", "Stop playback first: the capture starts the transport itself "
                                 "(it never stops playback it did not start)")
        history = self._history_state()
        if history["recording"] is None:
            raise CommandFailure("recording_state_unknown", "Live's recording state could not be read; refusing to capture",
                                 {"unavailable": history.get("unavailable", {})})
        if history["recording"]:
            raise CommandFailure("recording_armed", "Arrangement Record, Session Record or a recording clip slot is on; "
                                 "switch it off before capturing")
        if capture_read(song, "is_counting_in", False):
            raise CommandFailure("counting_in", "Live is counting in; wait for it to stop before capturing")
        tracks = list(song.tracks)
        if len(tracks) > CAPTURE_MAX_TRACKS:
            raise CommandFailure("too_many_tracks", "Captures support at most %d tracks" % CAPTURE_MAX_TRACKS)
        if capture_read(song, "back_to_arranger", False) and not to_arrangement:
            detached = [{"track_index": i, "name": capture_text(t.name)} for i, t in enumerate(tracks)
                        if capture_read(t, "back_to_arranger", False)]
            raise CommandFailure("arrangement_detached", "Back to Arrangement is lit: some tracks play Session clips "
                                 "instead of the Arrangement. Press it in Live, or pass return_to_arrangement=true "
                                 "(that press cannot be undone)", {"detached_tracks": detached[:32]})
        end = params.get("end_beat")
        end = self._capture_arrangement_end() if end is None else finite_number(end, "end_beat", 0, 1e6)
        end += tail
        if end <= start:
            raise CommandFailure("empty_range", "Nothing to capture: end beat %g is not after start beat %g" % (end, start))
        tempo = finite_number(song.tempo, "tempo", 1, 1000)
        seconds = (end - start) * 60.0 / tempo
        if seconds > CAPTURE_MAX_SECONDS + 1e-9:
            longest = start + CAPTURE_MAX_SECONDS * tempo / 60.0
            raise CommandFailure("capture_too_long", "A capture records at most %g s (the analysis reads about 62 s "
                                 "of 48 kHz stereo); beats %g-%g last %.1f s at %g BPM. Capture up to beat %g, or "
                                 "split the range" % (CAPTURE_MAX_SECONDS, start, end, seconds, tempo, math.floor(longest * 1000) / 1000),
                                 {"seconds": round(seconds, 3), "max_seconds": CAPTURE_MAX_SECONDS, "max_end_beat": longest})
        leftovers = [{"track_index": i, "name": capture_text(t.name)} for i, t in enumerate(tracks)
                     if capture_text(capture_read(t, "name", "")).startswith(CAPTURE_TRACK_PREFIX)]
        if leftovers:
            raise CommandFailure("leftover_capture_track", "A track named '%s...' is in the set (left by an earlier "
                                 "capture?). Check it and delete it in Live; it is never deleted automatically"
                                 % CAPTURE_TRACK_PREFIX, {"tracks": leftovers[:8]})
        if not list(song.scenes):
            raise CommandFailure("no_scene", "The set has no scene, so a new track has no clip slot to record into")
        snapshot = self._capture_snapshot(tracks, tempo)
        job = _CaptureJob(self, uuid.uuid4().hex, {"start_beat": start, "end_beat": end, "method": method,
                                                   "return_to_arrangement": to_arrangement}, snapshot)
        track = self._create_owned(lambda: self._song.tracks, lambda: self._song.create_audio_track(-1),
                                   self._owned_track_cleanup)
        try:
            track.name = job.track_name
        except Exception as error:
            self._owned_track_cleanup(track)
            raise CommandFailure("create_failed", "Could not name the capture track: " + str(error),
                                 {"rollback_requested": True})
        if capture_read(track, "is_grouped", False):
            job.warn("capture_track_grouped", "The temporary track landed inside a group (cosmetic only)")
        job.track = track
        self._capture_job = job
        return DeferredOperation(job.start_report, job.request_closed, max_ticks=CAPTURE_SETUP_TICKS)

    def _capture_job_for(self, params):
        if set(params) - {"job_id"}:
            raise ValueError("Only job_id is accepted")
        job = getattr(self, "_capture_job", None)
        wanted = params.get("job_id")
        if wanted is not None and (not isinstance(wanted, str) or job is None or wanted != job.job_id):
            raise CommandFailure("unknown_job", "No capture with that job_id; only the most recent capture is kept")
        return job

    def _cmd_get_capture_status(self, params):
        job = self._capture_job_for(params)
        return {"state": "idle", "active": False} if job is None else job.status()

    def _cmd_cancel_capture(self, params):
        """Ask the job to stop and restore; answers once its teardown ended. Idempotent."""
        job = self._capture_job_for(params)
        if job is None:
            return {"state": "idle", "active": False, "cancelled": False}
        if not job.active:
            return dict(job.status(), cancelled=False)
        job.cancel_requested = True
        def finished():
            return _WAIT_FOR_TICK if job.active else dict(job.status(), cancelled=job.state == "cancelled")
        return DeferredOperation(finished, max_ticks=CAPTURE_CANCEL_TICKS)

    def _advance_capture_job(self):
        """One tick of the active capture; runs before the command queue in update_display()."""
        job = getattr(self, "_capture_job", None)
        if job is None or not job.active:
            return
        try:
            job.advance()
        except Exception as error:
            self._log_command_error("Capture job failed", error)
            try:
                job.teardown_now("capture_error", "Capture job failed: " + str(error))
            except Exception as teardown_error:
                self._log_command_error("Capture teardown failed", teardown_error)

    def _capture_refusal(self, command_type):
        """While a capture is active every write is refused except cancel_capture (a read command)."""
        job = getattr(self, "_capture_job", None)
        if job is None or not job.active or not self._is_mutating_command(command_type):
            return None
        return {"status": "error", "message": "A resample capture is running (job %s, %s); writes are refused until "
                "it ends. Wait for it, or call cancel_capture." % (job.job_id, job.state),
                "error": {"code": "capture_in_progress", "command": command_type,
                          "details": {"job_id": job.job_id, "state": job.state}}}

    def _capture_disconnect(self):
        job = getattr(self, "_capture_job", None)
        if job is not None and job.active:
            try:
                job.teardown_now("disconnected", "The Remote Script was disconnected during the capture")
            except Exception as error:
                self._log_command_error("Capture teardown on disconnect failed", error)

    def _capture_arrangement_end(self):
        """End of the last Arrangement clip (idea from PR #143), else the song length."""
        end = 0.0
        for track in list(self._song.tracks)[:CAPTURE_MAX_TRACKS]:
            try:
                clips = list(track.arrangement_clips)
            except Exception:
                continue  # group tracks have no arrangement clips of their own
            for clip in clips:
                value = capture_number(capture_read(clip, "end_time"), 6)
                if value is not None:
                    end = max(end, value)
        if end <= 0.0:
            end = capture_number(capture_read(self._song, "song_length"), 6) or 0.0
        return end

    def _capture_mixer_fingerprint(self):
        song = self._song
        rows = []
        for track in list(song.tracks)[:CAPTURE_MAX_TRACKS] + list(song.return_tracks)[:64]:
            mixer = capture_read(track, "mixer_device")
            rows.append((track, capture_number(capture_read(capture_read(mixer, "volume"), "value"), 6),
                         capture_read(track, "mute"), capture_read(track, "solo")))
        master = capture_read(song, "master_track")
        rows.append((master, capture_number(capture_read(capture_read(capture_read(master, "mixer_device"), "volume"), "value"), 6),
                     None, None))
        return rows

    def _capture_mixer_changes(self, fingerprint):
        """Names of tracks whose volume/mute/solo differ from the fingerprint (deleted tracks are skipped)."""
        current = self._capture_mixer_fingerprint()
        changed = []
        for track, volume, mute, solo in fingerprint:
            now = next((row for row in current if same_live_object(row[0], track)), None)
            if now is not None and now[1:] != (volume, mute, solo):
                changed.append(capture_text(capture_read(track, "name", "Main")) or "?")
        return changed

    def _capture_snapshot(self, tracks, tempo):
        """State the teardown restores (live objects, private) plus the JSON report parts."""
        song = self._song
        numerator = capture_read(song, "signature_numerator", 4)
        denominator = capture_read(song, "signature_denominator", 4)
        if not isinstance(numerator, int) or not isinstance(denominator, int) or numerator < 1 or denominator < 1:
            numerator, denominator = 4, 4
        count_in = capture_read(song, "count_in_duration", 0)
        try:
            count_in_bars = CAPTURE_COUNT_IN_BARS.get(int(count_in), 0)
        except (TypeError, ValueError):
            count_in_bars = 0
        view = capture_read(song, "view")
        armed, implicit, monitored, muted, soloed = [], [], [], [], []
        for index, track in enumerate(tracks):
            name = capture_text(capture_read(track, "name", "")) or ""
            if self._safe_arm(track):
                armed.append((track, index, name))
            if capture_read(track, "implicit_arm", False):
                implicit.append(name)
            if capture_read(track, "current_monitoring_state") == 0:
                source = capture_text(capture_read(capture_read(track, "input_routing_type"), "display_name", ""))
                if source and source != "No Input":
                    monitored.append(name)
            if capture_read(track, "mute", False):
                muted.append(name)
            if capture_read(track, "solo", False):
                soloed.append(name)
        soloed += [capture_text(capture_read(t, "name", "")) for t in list(song.return_tracks)[:64]
                   if capture_read(t, "solo", False)]
        master = capture_read(song, "master_track")
        volume = None
        try:
            volume = self._parameter_report(master.mixer_device.volume, "dB")
        except Exception:
            pass
        devices = []
        for device in list(capture_read(master, "devices", []) or [])[:32]:
            devices.append({"name": capture_text(capture_read(device, "name", "")),
                            "class_name": capture_text(capture_read(device, "class_name", "")),
                            "active": capture_read(device, "is_active")})
        file_path = capture_text(capture_read(song, "file_path", "") or "", 4096)
        warnings = []
        def warn(code, message):
            warnings.append({"code": code, "message": message})
        db = (volume or {}).get("db")
        if volume is None or volume.get("silence") or db is None or abs(db) > 0.05:
            warn("master_not_unity", "The Main fader is at %s, not 0 dB; Resampling records after it"
                 % ((volume or {}).get("display") or "an unknown level"))
        active = [d["name"] for d in devices if d["active"] is not False]
        if active:
            warn("master_chain", "Devices on the Main track shape the capture: " + ", ".join(active[:8])
                 + ". Switch them off to measure the mix before mastering")
        if monitored:
            warn("live_input_monitored", "Tracks monitoring a live input (In) feed the capture: " + ", ".join(monitored[:8]))
        if implicit:
            warn("implicit_armed", "Auto-armed tracks (" + ", ".join(implicit[:8]) + ") cannot record during the capture, "
                 "but playing the keyboard would be heard in it")
        if soloed:
            warn("solo_active", "Solo is on (" + ", ".join(soloed[:8]) + "): only soloed tracks are captured")
        if muted:
            warn("muted_tracks", "Muted tracks are not in the capture: " + ", ".join(muted[:8]))
        if not file_path:
            warn("unsaved_set", "The set is not saved: Live records into its temporary folder")
        selected = capture_read(view, "selected_track")
        return {
            "tempo": tempo, "signature": (numerator, denominator), "bar_beats": numerator * 4.0 / denominator,
            "count_in_bars": count_in_bars,
            "back_to_arranger": bool(capture_read(song, "back_to_arranger", False)),
            "armed": armed,
            "selected_track": selected, "selected_scene": capture_read(view, "selected_scene"),
            "detail_clip": capture_read(view, "detail_clip"),
            "fingerprint": self._capture_mixer_fingerprint(),
            "warnings": warnings,
            "set": {"file_path": file_path or None, "name": capture_text(capture_read(song, "name", "") or "") or None,
                    "saved": bool(file_path)},
            "master": {"volume_db": db, "volume_display": (volume or {}).get("display"), "devices": devices},
            "restore_plan": {
                "loop": capture_read(song, "loop"), "metronome": capture_read(song, "metronome"),
                "start_time": capture_number(capture_read(song, "start_time"), 6),
                "current_song_time": capture_number(capture_read(song, "current_song_time"), 6),
                "back_to_arranger": bool(capture_read(song, "back_to_arranger", False)),
                "armed_tracks": [{"track_index": i, "name": n} for _, i, n in armed],
                "implicit_armed": implicit,
                "selected_track": capture_text(capture_read(selected, "name", "")) if selected is not None else None,
            },
        }


    # ── Live Object Model probe (developer tooling; read-only) ─────────────

    def _lom_live_version(self):
        """Live's version via the read-only Application version getters."""
        version, errors = {}, {}
        try:
            app = self.application()
        except Exception as error:
            app = None
            errors["application"] = lom_error_text(error)
        for key in ("major", "minor", "bugfix"):
            version[key] = None
            if app is None:
                continue
            try:
                value = getattr(app, "get_%s_version" % key)()
                if isinstance(value, int) and not isinstance(value, bool):
                    version[key] = int(value)
                else:
                    errors[key] = "unexpected " + type(value).__name__
            except Exception as error:
                errors[key] = lom_error_text(error)
        parts = (version["major"], version["minor"], version["bugfix"])
        version["text"] = "%d.%d.%d" % parts if None not in parts else None
        if errors:
            version["errors"] = errors
        return version

    def _lom_resolve(self, root, segments):
        """Walk a parsed path: properties are read, methods are never called."""
        current = self._song if root == "song" else self.application()
        walked = root
        if current is None:
            raise ValueError(root + " is unavailable")
        for kind, value in segments:
            if kind == "attribute":
                member = lom_member_kind(current, value)
                if member == "unresolved":
                    raise ValueError("%s has no public attribute %r" % (walked, value))
                if member == "callable":
                    raise ValueError("%s.%s is a method; lom_probe never calls methods" % (walked, value))
                if member == "type":
                    raise ValueError("%s.%s is a class, not an object; probe an instance" % (walked, value))
                try:
                    current = getattr(current, value)
                except Exception as error:
                    raise ValueError("Reading %s.%s failed: %s" % (walked, value, lom_error_text(error)))
                walked += "." + value
            else:
                if not lom_is_sequence(current):
                    raise ValueError("%s is not a sequence; [index] does not apply" % walked)
                try:
                    count = len(current)
                except Exception as error:
                    raise ValueError("Reading the length of %s failed: %s" % (walked, lom_error_text(error)))
                if value >= count:
                    raise IndexError("%s has %d items; index %d is out of range" % (walked, count, value))
                try:
                    current = current[value]
                except Exception as error:
                    raise ValueError("Reading %s[%d] failed: %s" % (walked, value, lom_error_text(error)))
                walked += "[%d]" % value
            if current is None:
                raise ValueError(walked + " is None; nothing to probe")
        return current

    def _cmd_lom_probe(self, params):
        unknown = set(params) - {"path", "include_values", "max_items", "max_ms", "doc_chars"}
        if unknown:
            raise ValueError("Unknown lom_probe fields: " + ", ".join(sorted(str(k) for k in unknown)))
        include_values = params.get("include_values", False)
        if type(include_values) is not bool:
            raise ValueError("include_values must be a JSON boolean")
        max_items = strict_index(params.get("max_items", LOM_PROBE_DEFAULT_ITEMS), "max_items")
        if not 1 <= max_items <= LOM_PROBE_MAX_ITEMS:
            raise ValueError("max_items must be 1..%d" % LOM_PROBE_MAX_ITEMS)
        max_ms = finite_number(params.get("max_ms", 2000), "max_ms", 10, 5000)
        doc_chars = self._lom_doc_chars(params)
        root, segments = parse_lom_path(params.get("path", "song"))
        path = format_lom_path(root, segments)
        target = self._lom_resolve(root, segments)
        if isinstance(target, (bool, int, float, str)):
            raise ValueError("%s is a plain %s value; probe its owner with include_values=true"
                             % (path, type(target).__name__))
        try:
            names = sorted(n for n in dir(target) if isinstance(n, str) and not n.startswith("_"))
        except Exception as error:
            raise ValueError("dir() failed for %s: %s" % (path, lom_error_text(error)))
        listed = names[:max_items]
        report = {"path": path, "live_version": self._lom_live_version(),
                  "object": lom_describe_type(target), "total_public_names": len(names),
                  "names_listed": len(listed), "names_truncated": len(names) > len(listed),
                  "callable": [], "non_callable": [], "nested_types": [], "unresolved": [],
                  "include_values": include_values}
        if lom_is_sequence(target):
            try:
                report["sequence_length"] = len(target)
            except Exception as error:
                report["sequence_length"] = None
                report["sequence_error"] = lom_error_text(error)
        readable, documented, listeners = [], [], []
        buckets = {"callable": "callable", "type": "nested_types", "unresolved": "unresolved"}
        for name in listed:
            where, raw = lom_static_lookup(target, name)
            kind = "unresolved" if where is None else lom_raw_kind(raw, where == "class")
            bucket = buckets.get(kind, "non_callable")
            report[bucket].append(name)
            if bucket == "non_callable":
                readable.append(("value", name, where, raw))
            elif bucket == "callable":
                # Listener boilerplate last, so the doc budget favours real methods.
                (listeners if _LOM_LISTENER_NAME.match(name) else documented).append(("doc", name, where, raw))
        if not include_values:
            return report
        return self._lom_read_values(target, report, readable + documented + listeners, max_ms, doc_chars)

    def _lom_doc_chars(self, params):
        doc_chars = strict_index(params.get("doc_chars", LOM_DOC_DEFAULT_CHARS), "doc_chars")
        if doc_chars > LOM_DOC_MAX_CHARS:
            raise ValueError("doc_chars must be 0..%d" % LOM_DOC_MAX_CHARS)
        return doc_chars

    def _lom_read_values(self, target, report, items, max_ms, doc_chars):
        """Read non-callable properties, then callables' docstrings, across
        ticks. One failing getter never aborts the rest; nothing is called."""
        report.update({"values": {}, "enums": {}, "non_finite": {}, "lengths": {}, "objects": {},
                       "errors": {}, "truncated_strings": [], "values_read": 0,
                       "docs": {}, "docs_read": 0, "docs_skipped": 0,
                       "values_complete": False, "values_reason": None})
        pending = iter(items)
        state = {"ticks": 0, "doc_chars": 0}
        deadline = _command_clock() + max_ms / 1000.0

        def finish(reason=None):
            report["values_complete"] = reason is None
            report["values_reason"] = reason
            return report

        def step():
            state["ticks"] += 1
            if state["ticks"] >= LOM_MAX_TICKS:
                return finish("tick_limit")
            tick_deadline = _command_clock() + LOM_TICK_BUDGET
            for done in range(LOM_WORK_PER_TICK):
                if _command_clock() >= deadline:
                    return finish("time_limit")
                if done and _command_clock() >= tick_deadline:
                    return _WAIT_FOR_TICK  # at least one read per tick
                try:
                    item, name, where, raw = next(pending)
                except StopIteration:
                    return finish()
                if item == "doc":
                    if state["doc_chars"] >= LOM_DOC_BUDGET:
                        report["docs_skipped"] += 1
                        continue
                    doc = lom_doc(raw, doc_chars)
                    if doc:
                        report["docs"][name] = doc
                        state["doc_chars"] += len(doc)
                    report["docs_read"] += 1
                    continue
                try:
                    lom_record_value(report, name, raw if where == "instance" else getattr(target, name))
                except Exception as error:
                    report["errors"][name] = lom_error_text(error)
                report["values_read"] += 1
            return _WAIT_FOR_TICK
        return DeferredOperation(step, max_ticks=LOM_MAX_TICKS)

    def _lom_extra_checks(self, raw):
        if not isinstance(raw, list) or len(raw) > LOM_MAX_EXTRA_CHECKS:
            raise ValueError("extra_checks must be a list of at most %d 'Owner.attribute' strings" % LOM_MAX_EXTRA_CHECKS)
        known = set((owner, attribute) for owner, attribute, note in LOM_API_CHECKS)
        extra = []
        for item in raw:
            if not isinstance(item, str) or "." not in item or len(item) > 128:
                raise ValueError("Each extra check must be an 'Owner.attribute' string")
            owner, attribute = item.rsplit(".", 1)
            if owner not in LOM_API_CLASSES:
                raise ValueError("Unknown owner %r; use one of: %s" % (owner, ", ".join(sorted(LOM_API_CLASSES))))
            if not _LOM_PUBLIC_NAME.match(attribute):
                raise ValueError("Attribute names must be public identifiers: " + attribute)
            if (owner, attribute) not in known:
                known.add((owner, attribute))
                extra.append((owner, attribute, "extra check"))
        return extra

    def _lom_locate_fixed_owners(self, found, errors):
        """Song/Application objects that need no scan (plain property reads)."""
        def locate(owner, path, read):
            try:
                obj = read()
            except Exception as error:
                errors[owner] = lom_error_text(error)
                return None
            if obj is not None:
                found[owner] = (path, obj)
            return obj
        app = locate("Application", "application", self.application)
        if app is not None:
            locate("Application.View", "application.view", lambda: app.view)
            locate("Browser", "application.browser", lambda: app.browser)
        song = locate("Song", "song", lambda: self._song)
        if song is None:
            return
        locate("Song.View", "song.view", lambda: song.view)

        def first_track():
            tracks = song.tracks
            return tracks[0] if len(tracks) else None
        track = locate("Track", "song.tracks[0]", first_track)
        if track is None:
            track = locate("Track", "song.master_track", lambda: song.master_track)
        if track is not None:
            locate("Track.View", found["Track"][0] + ".view", lambda: track.view)

    def _lom_scan_device_list(self, owner, base, depth, errors):
        try:
            devices = owner.devices[:LOM_SCAN_MAX_DEVICES]
        except Exception as error:
            errors.append(base + ".devices: " + lom_error_text(error))
            return
        for index, device in enumerate(devices):
            path = "%s.devices[%d]" % (base, index)
            yield "Device", path, device
            if depth >= LOM_SCAN_MAX_DEPTH:
                continue
            try:
                chains = device.chains[:LOM_SCAN_MAX_CHAINS] if getattr(device, "can_have_chains", False) else ()
            except Exception as error:
                errors.append(path + ".chains: " + lom_error_text(error))
                continue
            for chain_index, chain in enumerate(chains):
                for node in self._lom_scan_device_list(chain, "%s.chains[%d]" % (path, chain_index), depth + 1, errors):
                    yield node

    def _lom_scan_tracks(self, errors, include_returns):
        song = self._song
        groups = [("song.tracks", "tracks")]
        if include_returns:
            groups += [("song.return_tracks", "return_tracks"), ("song.master_track", "master_track")]
        for prefix, attribute in groups:
            try:
                value = getattr(song, attribute)
                tracks = [(prefix, value)] if attribute == "master_track" else [
                    ("%s[%d]" % (prefix, i), track) for i, track in enumerate(value[:LOM_SCAN_MAX_TRACKS])]
            except Exception as error:
                errors.append(prefix + ": " + lom_error_text(error))
                continue
            for base, track in tracks:
                yield base, track

    def _lom_scan_devices(self, errors):
        for base, track in self._lom_scan_tracks(errors, True):
            for node in self._lom_scan_device_list(track, base, 0, errors):
                yield node

    def _lom_scan_clips(self, errors):
        for base, track in self._lom_scan_tracks(errors, False):
            try:
                slots = track.clip_slots[:LOM_SCAN_MAX_SLOTS]
            except Exception as error:
                errors.append(base + ".clip_slots: " + lom_error_text(error))
                slots = ()
            for index, slot in enumerate(slots):
                path = "%s.clip_slots[%d]" % (base, index)
                yield "ClipSlot", path, slot
                try:
                    clip = slot.clip if slot.has_clip else None
                except Exception as error:
                    errors.append(path + ".clip: " + lom_error_text(error))
                    clip = None
                if clip is not None:
                    yield "Clip", path + ".clip", clip
            try:
                arrangement = track.arrangement_clips[:1]
            except Exception:
                arrangement = ()  # Hosts without Arrangement clip access.
            for index, clip in enumerate(arrangement):
                yield "Clip", "%s.arrangement_clips[%d]" % (base, index), clip

    def _cmd_lom_check_apis(self, params):
        unknown = set(params) - {"extra_checks", "max_nodes", "max_ms", "doc_chars"}
        if unknown:
            raise ValueError("Unknown lom_check_apis fields: " + ", ".join(sorted(str(k) for k in unknown)))
        max_nodes = strict_index(params.get("max_nodes", LOM_SCAN_DEFAULT_NODES), "max_nodes")
        if not 1 <= max_nodes <= LOM_SCAN_MAX_NODES:
            raise ValueError("max_nodes must be 1..%d" % LOM_SCAN_MAX_NODES)
        max_ms = finite_number(params.get("max_ms", 2000), "max_ms", 10, 5000)
        doc_chars = self._lom_doc_chars(params)
        checks = list(LOM_API_CHECKS) + self._lom_extra_checks(params.get("extra_checks", []))
        live = lom_live_module()
        classes = dict((owner, lom_live_class(live, dotted)) for owner, dotted in LOM_API_CLASSES.items())
        version = self._lom_live_version()
        found, owner_errors, scan_errors = {}, {}, []
        self._lom_locate_fixed_owners(found, owner_errors)
        input_routing = self._lom_input_routing_names()
        passes = [[self._lom_scan_devices(scan_errors), ("PluginDevice", "RackDevice")],
                  [self._lom_scan_clips(scan_errors), ("ClipSlot", "Clip")]]
        state = {"visited": 0, "ticks": 0}
        deadline = _command_clock() + max_ms / 1000.0

        def finish(reason=None):
            scan = {"visited": state["visited"], "truncated": reason is not None, "reason": reason,
                    "errors": scan_errors[:20], "error_count": len(scan_errors)}
            report = self._lom_check_report(checks, found, owner_errors, classes, live, version, scan, doc_chars)
            report["input_routing"] = input_routing
            return report

        def step():
            state["ticks"] += 1
            if state["ticks"] >= LOM_MAX_TICKS:
                return finish("tick_limit")
            tick_deadline = _command_clock() + LOM_TICK_BUDGET
            for done in range(LOM_WORK_PER_TICK):
                while passes and all(owner in found for owner in passes[0][1]):
                    passes.pop(0)
                if not passes:
                    return finish()
                if _command_clock() >= deadline:
                    return finish("time_limit")
                if done and _command_clock() >= tick_deadline:
                    return _WAIT_FOR_TICK  # at least one node per tick
                if state["visited"] >= max_nodes:
                    return finish("node_limit")
                try:
                    node_kind, path, obj = next(passes[0][0])
                except StopIteration:
                    passes.pop(0)
                    continue
                except Exception as error:
                    # A host error ends this pass, never the whole report.
                    scan_errors.append(lom_error_text(error))
                    passes.pop(0)
                    continue
                state["visited"] += 1
                for owner in passes[0][1]:
                    if owner not in found and lom_matches_owner(owner, node_kind, obj, classes[owner]):
                        found[owner] = (path, obj)
            return _WAIT_FOR_TICK
        return DeferredOperation(step, max_ticks=LOM_MAX_TICKS)

    def _lom_input_routing_names(self):
        """Input routing names of the first non-group audio track (bounded
        property reads), to tell whether a Resampling input exists."""
        result = {"track_path": None, "count": None, "names": [], "names_truncated": False,
                  "has_resampling": None}
        try:
            tracks = self._song.tracks[:LOM_SCAN_MAX_TRACKS]
        except Exception as error:
            result["error"] = lom_error_text(error)
            return result
        for index, track in enumerate(tracks):
            path = "song.tracks[%d]" % index
            try:
                if not getattr(track, "has_audio_input", False) or getattr(track, "is_foldable", False):
                    continue
                if lom_member_kind(track, "available_input_routing_types") != "property":
                    result.update(track_path=path, reason="unsupported")
                    return result
                routes = track.available_input_routing_types
                result.update(track_path=path, count=len(routes))
                routes = routes[:LOM_ROUTING_MAX_NAMES]
            except Exception as error:
                result.update(track_path=path, error=lom_error_text(error))
                return result
            names, errors = [], []
            for route in routes:
                try:
                    names.append(lom_text(route.display_name, 128))
                except Exception as error:
                    errors.append(lom_error_text(error))
            matched = any("resampling" in name.lower() for name in names)
            complete = not errors and result["count"] == len(names)
            result.update(names=names, names_truncated=result["count"] > len(routes),
                          has_resampling=True if matched else False if complete else None)
            if errors:
                result["name_errors"] = errors[:5]
            return result
        result["reason"] = "no_audio_track"
        return result

    def _lom_check_report(self, checks, found, owner_errors, classes, live, version, scan, doc_chars):
        """hasattr-style answers from static lookups: no checked attribute is
        read or called; docstrings come from the descriptor objects."""
        results = []
        summary = {"exists": [], "missing": [], "unknown": []}
        for owner, attribute, note in checks:
            located = found.get(owner)
            klass = classes.get(owner)
            instance_kind, instance_raw = lom_member_raw(located[1], attribute) if located else (None, None)
            class_kind, class_raw = lom_class_member_raw(klass, attribute) if klass is not None else (None, None)
            on_instance = None if instance_kind is None else instance_kind != "unresolved"
            on_class = None if class_kind is None else class_kind != "unresolved"
            if on_instance or on_class:
                exists = True
            elif on_instance is False or on_class is False:
                exists = False
            else:
                exists = None
            api = owner + "." + attribute
            kind = instance_kind if on_instance else class_kind if on_class else None
            entry = {"api": api, "exists": exists, "kind": kind,
                     "on_instance": on_instance, "on_class": on_class,
                     "object_path": located[0] if located else None, "note": note}
            if kind in ("callable", "property"):
                doc = lom_doc(instance_raw if on_instance else class_raw, doc_chars)
                if doc:
                    entry["doc"] = doc
            if exists is None:
                entry["reason"] = "no_object"
            results.append(entry)
            summary["exists" if exists else "missing" if exists is False else "unknown"].append(api)
        objects = {}
        for owner in sorted(LOM_API_CLASSES):
            if owner in found:
                path, obj = found[owner]
                objects[owner] = {"path": path, "class": lom_class_label(type(obj))}
            else:
                objects[owner] = {"path": None, "reason": owner_errors.get(owner, "no_object")}
        return {"live_version": version, "live_module": live is not None,
                "live_classes": dict((owner, klass is not None) for owner, klass in sorted(classes.items())),
                "objects": objects, "scan": scan, "checks": results, "summary": summary}


    def _transaction(self, changes, report=None, restore_changes=None):
        """Verify async Live property writes after a tick; rollback is also verified later."""
        snapshots = preflight_changes(changes)
        if restore_changes is not None:
            preflight_changes(restore_changes)
        state = {"error": None, "phase": "verify", "attempted": [], "restoring": False}
        def restore():
            failures = []
            restore_entries = restore_changes if restore_changes is not None else [(o, a, old) for o, a, old, value in reversed(state["attempted"])]
            for owner, attr, old in restore_entries:
                try:
                    setattr(owner, attr, old)
                except Exception as error:
                    failures.append({"field": attr, "message": str(error)})
            return failures
        def cleanup(failed):
            if failed and not state["restoring"]:
                failures = restore()
                if failures:
                    raise CommandFailure("rollback_failed", "Restore failed", {"rollback_complete": False, "rollback_failures": failures})
        def step():
            if state["phase"] == "verify":
                try:
                    if state["error"]:
                        raise state["error"]
                    for owner, attr, old, value in snapshots:
                        if not values_equal(getattr(owner, attr), value):
                            raise ValueError("Readback mismatch for " + attr)
                    return report() if report else {"changed_fields": len(snapshots), "verified": True}
                except Exception as error:
                    state["error"] = error
                    state["restoring"] = True
                    state["failures"] = restore()
                    state["phase"] = "rollback"
                    return _WAIT_FOR_TICK
            failures = state["failures"]
            verify_entries = restore_changes if restore_changes is not None else [(o, a, old) for o, a, old, value in state["attempted"]]
            for owner, attr, old in verify_entries:
                try:
                    if not values_equal(getattr(owner, attr), old):
                        raise ValueError("restore readback mismatch")
                except Exception as error:
                    failures.append({"field": attr, "message": str(error)})
            raise CommandFailure("mutation_failed", str(state["error"]), {
                "rollback_complete": not failures, "rollback_failures": failures,
                "attempted_fields": len(state["attempted"])})
        for entry in snapshots:
            owner, attr, old, value = entry
            state["attempted"].append(entry)
            try:
                setattr(owner, attr, value)
            except Exception as error:
                state["error"] = error
                break
        return DeferredOperation(step, cleanup, max_ticks=4)


    def _identity_for(self, obj):
        # Equality matters: Live may return distinct Python wrappers for one LOM object.
        if not hasattr(self, "_target_identities"):
            self._target_identities = []
        for token, known in self._target_identities:
            if same_live_object(known, obj):
                return token
        token = uuid.uuid4().hex
        self._target_identities.append((token, obj))
        if len(self._target_identities) > MAX_TARGET_IDENTITIES:
            self._target_identities.pop(0)
        return token

    def _check_identity(self, obj, token, required=False):
        if token is None and not required:
            return
        if not isinstance(token, str) or not token:
            raise CommandFailure("identity_required", "Read the target identity before this operation")
        known = next((known for key, known in getattr(self, "_target_identities", []) if key == token), None)
        if known is None or not same_live_object(known, obj):
            raise CommandFailure("stale_target", "Target identity changed; read the target again")

    def _resolve_track(self, params, require_identity=False):
        kind = params.get("track_type", "track")
        if kind not in ("track", "return", "master"):
            raise ValueError("track_type must be track, return or master")
        tracks = ((self._song.master_track,) if kind == "master" else
                  self._song.return_tracks if kind == "return" else self._song.tracks)
        index = strict_index(params.get("track_index", 0), "track_index", len(tracks))
        track = tracks[index]
        expected = params.get("expected_track_name")
        if expected is not None and track.name != expected:
            raise CommandFailure("stale_target", "Track name changed")
        self._check_identity(track, params.get("target_id"), require_identity)
        return track, kind, index

    def _target_record(self, obj, **fields):
        fields.update({"target_id": self._identity_for(obj), "name": str(getattr(obj, "name", ""))})
        return fields

    def _get_target_identity(self, params):
        track, kind, index = self._resolve_track(params)
        record = self._target_record(track, track_type=kind, track_index=index)
        if "clip_index" in params:
            slots = getattr(track, "clip_slots", ())
            clip_index = strict_index(params["clip_index"], "clip_index", len(slots))
            slot = slots[clip_index]
            record["slot_id"] = self._identity_for(slot)
            record["clip"] = self._target_record(slot.clip, clip_index=clip_index) if slot.has_clip else None
        return record


    def _safe_arm(self, track):
        """Read track.arm, returning False for tracks that have no arm state.

        Live raises RuntimeError("Master and Return Tracks have no 'Arm'
        state!") for group tracks as well as return and main tracks. A
        `getattr(track, "arm", False)` does not guard this: the attribute
        exists, so getattr's default never applies -- reading it is what
        throws, and the error is a RuntimeError rather than an AttributeError.

        Check can_be_armed first so the common path does not rely on raising,
        and keep a narrow catch for Live versions that do not expose that
        property on every track type.
        """
        try:
            if not getattr(track, "can_be_armed", False):
                return False
            return bool(track.arm)
        except (AttributeError, RuntimeError):
            return False

    def _create_midi_track(self, index):
        """Create a new MIDI track at the specified index"""
        try:
            # Create the track
            self._song.create_midi_track(index)
            
            # Get the new track
            new_track_index = len(self._song.tracks) - 1 if index == -1 else index
            new_track = self._song.tracks[new_track_index]
            
            result = {
                "index": new_track_index,
                "name": new_track.name
            }
            return result
        except Exception as e:
            self.log_message("Error creating MIDI track: " + str(e))
            raise

    def _create_audio_track(self, index):
        """Create a new audio track at the specified index"""
        try:
            # Create the track
            self._song.create_audio_track(index)

            # Get the new track
            new_track_index = len(self._song.tracks) - 1 if index == -1 else index
            new_track = self._song.tracks[new_track_index]

            result = {
                "index": new_track_index,
                "name": new_track.name
            }
            return result
        except Exception as e:
            self.log_message("Error creating audio track: " + str(e))
            raise


    def _set_track_name(self, track_index, name):
        """Set the name of a track"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            # Set the name
            track = self._song.tracks[track_index]
            track.name = name
            
            result = {
                "name": track.name
            }
            return result
        except Exception as e:
            self.log_message("Error setting track name: " + str(e))
            raise
    
    def _create_clip(self, track_index, clip_index, length):
        """Create a new MIDI clip in the specified track and clip slot"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            # Check if the clip slot already has a clip
            if clip_slot.has_clip:
                raise Exception("Clip slot already has a clip")
            
            # Create the clip
            clip_slot.create_clip(length)
            
            result = {
                "name": clip_slot.clip.name,
                "length": clip_slot.clip.length
            }
            return result
        except Exception as e:
            self.log_message("Error creating clip: " + str(e))
            raise

    def _create_audio_clip(self, track_index, clip_index, path):
        """Create an audio clip in the specified audio track clip slot by importing a file.

        Requires Ableton Live 12.0.5 or newer (the underlying
        ClipSlot.create_audio_clip Live API was introduced in 12.0.5 — it is
        not available in earlier 12.0.x releases).
        """
        try:
            if not path:
                raise ValueError("Audio file path is required")

            if not os.path.isabs(path):
                raise ValueError("Audio file path must be absolute (got: %s)" % path)

            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")

            track = self._song.tracks[track_index]

            if getattr(track, "has_midi_input", False) or not getattr(track, "has_audio_input", True):
                raise ValueError("Track %d is not an audio track" % track_index)

            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")

            clip_slot = track.clip_slots[clip_index]

            if clip_slot.has_clip:
                raise Exception("Clip slot already has a clip")

            if not hasattr(clip_slot, "create_audio_clip"):
                raise Exception(
                    "ClipSlot.create_audio_clip is unavailable in this Ableton Live "
                    "version. Requires Live 12.0.5 or newer."
                )

            clip_slot.create_audio_clip(path)

            result = {
                "name": clip_slot.clip.name,
                "length": clip_slot.clip.length,
                "is_audio_clip": clip_slot.clip.is_audio_clip
            }
            return result
        except Exception as e:
            self.log_message("Error creating audio clip: " + str(e))
            raise

    def _add_notes_to_clip(self, track_index, clip_index, notes):
        """Add MIDI notes to a clip"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            if not clip_slot.has_clip:
                raise Exception("No clip in slot")
            
            clip = clip_slot.clip

            if not getattr(clip, "is_midi_clip", False):
                raise Exception("Clip is not a MIDI clip")

            # Refuse before touching the clip: notes written into a Step
            # Sequencer clip are accepted and read back but never shown/played.
            midi_clip_type = self._checked_midi_clip_type_for_write(clip)

            # Validate everything first so a bad note leaves the clip untouched.
            specs = notes.specs if isinstance(notes, ValidatedNotes) else normalize_note_specs(notes)

            try:
                import Live
                Spec = Live.Clip.MidiNoteSpecification
            except Exception:
                Spec = None

            ignored_fields = []
            if Spec is not None and hasattr(clip, "add_new_notes"):
                clip.add_new_notes(tuple(Spec(**s) for s in specs))
                api_used = "add_new_notes"
            else:
                # Pre-Live-11 fallback: the tuple format has no slot for the
                # extended fields, so report which ones were dropped.
                clip.set_notes(tuple(
                    (s["pitch"], s["start_time"], s["duration"],
                     s["velocity"], s["mute"]) for s in specs))
                api_used = "set_notes"
                ignored_fields = extended_fields_in(notes)

            result = {
                "note_count": len(specs),
                "api_used": api_used,
                "midi_clip_type": midi_clip_type,
            }
            if ignored_fields:
                result["ignored_fields"] = ignored_fields
            return result
        except Exception as e:
            self.log_message("Error adding notes to clip: " + str(e))
            raise

    
    def _set_clip_name(self, track_index, clip_index, name):
        """Set the name of a clip"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            if not clip_slot.has_clip:
                raise Exception("No clip in slot")
            
            clip = clip_slot.clip
            clip.name = name
            
            result = {
                "name": clip.name
            }
            return result
        except Exception as e:
            self.log_message("Error setting clip name: " + str(e))
            raise

    def _set_arrangement_clip_name(self, track_index, clip_index, name):
        """Set the name of a clip placed in the Arrangement timeline.

        clip_index indexes into track.arrangement_clips, in the same order
        as returned by _get_arrangement_clips (i.e. ordered by start_time).
        """
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")

            track = self._song.tracks[track_index]
            arrangement_clips = list(track.arrangement_clips)

            if clip_index < 0 or clip_index >= len(arrangement_clips):
                raise IndexError("Clip index out of range")

            clip = arrangement_clips[clip_index]
            clip.name = name

            result = {
                "name": clip.name
            }
            return result
        except Exception as e:
            self.log_message("Error setting arrangement clip name: " + str(e))
            raise

    
    def _fire_clip(self, track_index, clip_index):
        """Fire a clip"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            if not clip_slot.has_clip:
                raise Exception("No clip in slot")
            
            clip_slot.fire()
            
            result = {
                "fired": True
            }
            return result
        except Exception as e:
            self.log_message("Error firing clip: " + str(e))
            raise
    
    def _stop_clip(self, track_index, clip_index):
        """Stop a clip"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            clip_slot.stop()
            
            result = {
                "stopped": True
            }
            return result
        except Exception as e:
            self.log_message("Error stopping clip: " + str(e))
            raise

    def _delete_clip(self, track_index, clip_index):
        """Delete the clip in the given clip slot, freeing the slot for reuse."""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")

            track = self._song.tracks[track_index]

            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")

            clip_slot = track.clip_slots[clip_index]

            if not clip_slot.has_clip:
                return {"deleted": False, "reason": "Clip slot was already empty"}

            clip_slot.delete_clip()

            return {"deleted": True}
        except Exception as e:
            self.log_message("Error deleting clip: " + str(e))
            raise


    
    
    # ── Arrangement view implementations ──────────────────────────────────────

    def _switch_to_arrangement_view(self):
        """Switch Ableton's main window to the Arrangement view"""
        try:
            self.application().view.show_view("Arranger")
            return {"view": "Arranger"}
        except Exception as e:
            self.log_message("Error switching to arrangement view: " + str(e))
            raise


    def _get_arrangement_clips(self, track_index):
        """Return all clips placed in the Arrangement timeline for a track.

        Each clip dict contains:
          name, start_time, end_time, length, color,
          is_midi_clip, is_audio_clip, is_playing
        """
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")

            track = self._song.tracks[track_index]
            clips = []

            # track.arrangement_clips is available in Live 11 / 12
            for clip in track.arrangement_clips:
                clips.append({
                    "name": clip.name,
                    "start_time": clip.start_time,
                    "end_time": clip.end_time,
                    "length": clip.length,
                    "color": clip.color,
                    "is_midi_clip": clip.is_midi_clip,
                    "is_audio_clip": clip.is_audio_clip,
                    "is_playing": clip.is_playing
                })

            return {
                "track_index": track_index,
                "track_name": track.name,
                "clip_count": len(clips),
                "clips": clips
            }
        except Exception as e:
            self.log_message("Error getting arrangement clips: " + str(e))
            raise

    def _clear_notes_from_clip(self, track_index, clip_index):
        """Remove all MIDI notes from a Session clip.

        Pairs with _add_notes_to_clip to make a real replace (clear, then add),
        which the write-only API otherwise can't do. Counts notes first so the
        result can report how many were removed.
        """
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")

            track = self._song.tracks[track_index]

            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")

            clip_slot = track.clip_slots[clip_index]

            if not clip_slot.has_clip:
                raise Exception("No clip in slot")

            clip = clip_slot.clip

            if not clip.is_midi_clip:
                raise Exception("Clip is not a MIDI clip; no notes to clear")

            self._checked_midi_clip_type_for_write(clip)

            length = clip.length

            # Count existing notes for the report (best-effort; never fatal).
            cleared = 0
            try:
                getter = getattr(clip, "get_notes_extended", None)
                if getter is not None:
                    cleared = len(list(getter(0, 128, 0.0, length)))
                else:
                    cleared = len(list(clip.get_notes(0.0, 0, length, 128)))
            except Exception:
                cleared = 0

            # Remove every note across the full pitch/time range. Prefer the
            # modern API (Live 11+); fall back to the legacy signature. Argument
            # order mirrors the get/remove _extended family:
            #   remove_notes_extended(from_pitch, pitch_span, from_time, time_span)
            # vs the legacy remove_notes(from_time, from_pitch, time_span, pitch_span).
            remover = getattr(clip, "remove_notes_extended", None)
            if remover is not None:
                remover(0, 128, 0.0, length)
            else:
                clip.remove_notes(0.0, 0, length, 128)

            return {
                "track_index": track_index,
                "clip_index": clip_index,
                "clip_name": clip.name,
                "cleared_count": cleared,
            }
        except Exception as e:
            self.log_message("Error clearing notes from clip: " + str(e))
            raise


    def _duplicate_session_clip_to_arrangement(self, track_index, clip_index, destination_time):
        """Copy a Session-view clip into the Arrangement timeline.

        Uses the real Live API:
          track.duplicate_clip_to_arrangement(clip, destination_time)

        Available in Live 11 / 12.  destination_time is in beats from the
        start of the arrangement.
        """
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")

            track = self._song.tracks[track_index]

            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip slot index out of range")

            clip_slot = track.clip_slots[clip_index]

            if not clip_slot.has_clip:
                raise Exception(
                    "No clip in slot " + str(clip_index) +
                    " on track " + str(track_index)
                )

            clip = clip_slot.clip

            # Duplicate to arrangement at the requested beat position
            track.duplicate_clip_to_arrangement(clip, float(destination_time))

            return {
                "success": True,
                "track_index": track_index,
                "track_name": track.name,
                "clip_name": clip.name,
                "destination_time": destination_time
            }
        except Exception as e:
            self.log_message("Error duplicating clip to arrangement: " + str(e))
            raise

    def _create_locator(self, name, time_val):
        """Move, toggle and discover on separate ticks; never toggle an existing cue."""
        target = finite_number(time_val, "time", 0, 1e9)
        if not isinstance(name, str) or len(name) > 256:
            raise ValueError("Locator name must be a string of at most 256 characters")
        song = self._song
        if song.is_playing:
            raise ValueError("Stop playback before creating a locator")
        original = float(song.current_song_time)
        existing = [cue for cue in song.cue_points if abs(cue.time - target) < 1e-3]
        if len(existing) > 1:
            raise ValueError("Multiple locators at this time")
        if existing:
            apply_changes([(existing[0], "name", name)])
            return {"success": True, "time": existing[0].time, "name": existing[0].name, "created": False}
        state = {"phase": "position", "cue": None, "toggled": False}
        before = list(song.cue_points)
        def cleanup(failed):
            # A cue toggle has no object-specific delete API. Only undo our cue
            # while both its identity and the stopped playhead remain owned.
            try:
                if failed and state["toggled"]:
                    matches = [cue for cue in song.cue_points if abs(cue.time - target) < 1e-3]
                    owned = [cue for cue in matches if not any(same_live_object(cue, old) for old in before)]
                    if matches:
                        if (len(matches) != 1 or len(owned) != 1 or song.is_playing or
                                abs(song.current_song_time - target) >= 1e-3):
                            raise CommandFailure("rollback_incomplete", "Created locator could not be safely removed; inspect the set")
                        song.set_or_delete_cue()
            finally:
                if not song.is_playing and abs(song.current_song_time - target) < 1e-3:
                    song.current_song_time = original
        def step():
            if song.is_playing:
                raise CommandFailure("state_changed", "Playback started during locator creation")
            if state["phase"] == "position":
                if abs(song.current_song_time - target) >= 1e-3:
                    return _WAIT_FOR_TICK
                if any(abs(cue.time - target) < 1e-3 for cue in song.cue_points):
                    raise CommandFailure("state_changed", "A locator appeared before creation")
                state["toggled"] = True
                song.set_or_delete_cue()
                state["phase"] = "lookup"
                return _WAIT_FOR_TICK
            matches = [cue for cue in song.cue_points if abs(cue.time - target) < 1e-3 and
                       not any(same_live_object(cue, old) for old in before)]
            if not matches:
                return _WAIT_FOR_TICK
            if len(matches) != 1:
                raise CommandFailure("ambiguous_target", "Cannot identify created locator")
            cue = matches[0]
            apply_changes([(cue, "name", name)])
            return {"success": True, "time": cue.time, "name": cue.name, "created": True}
        try:
            song.current_song_time = target
        except Exception:
            cleanup(True)
            raise
        return DeferredOperation(step, cleanup, max_ticks=20)

    def _get_locators(self, params):
        return {"locators": [self._target_record(cue, cue_index=i, time=float(cue.time)) for i, cue in enumerate(self._song.cue_points[:1024])]}



    # ── Browser implementations ───────────────────────────────────────────────

    def _get_browser_item(self, uri, path):
        """Get a browser item by URI or path"""
        try:
            # Access the application's browser instance instead of creating a new one
            app = self.application()
            if not app:
                raise RuntimeError("Could not access Live application")
                
            result = {
                "uri": uri,
                "path": path,
                "found": False
            }
            
            # Try to find by URI first if provided
            if uri:
                item = self._find_browser_item_by_uri(app.browser, uri)
                if item:
                    result["found"] = True
                    result["item"] = {
                        "name": item.name,
                        "is_folder": item.is_folder,
                        "is_device": item.is_device,
                        "is_loadable": item.is_loadable,
                        "uri": item.uri
                    }
                    return result
            
            # If URI not provided or not found, try by path
            if path:
                # Parse the path and navigate to the specified item
                path_parts = path.split("/")
                
                # Determine the root based on the first part
                current_item = None
                if path_parts[0].lower() == "instruments":
                    current_item = app.browser.instruments
                elif path_parts[0].lower() == "sounds":
                    current_item = app.browser.sounds
                elif path_parts[0].lower() == "drums":
                    current_item = app.browser.drums
                elif path_parts[0].lower() == "audio_effects":
                    current_item = app.browser.audio_effects
                elif path_parts[0].lower() == "midi_effects":
                    current_item = app.browser.midi_effects
                else:
                    # Default to instruments if not specified
                    current_item = app.browser.instruments
                    # Don't skip the first part in this case
                    path_parts = ["instruments"] + path_parts
                
                # Navigate through the path
                for i in range(1, len(path_parts)):
                    part = path_parts[i]
                    if not part:  # Skip empty parts
                        continue
                    
                    found = False
                    for child in current_item.children:
                        if child.name.lower() == part.lower():
                            current_item = child
                            found = True
                            break
                    
                    if not found:
                        result["error"] = "Path part '{0}' not found".format(part)
                        return result
                
                # Found the item
                result["found"] = True
                result["item"] = {
                    "name": current_item.name,
                    "is_folder": current_item.is_folder,
                    "is_device": current_item.is_device,
                    "is_loadable": current_item.is_loadable,
                    "uri": current_item.uri
                }
            
            return result
        except Exception as e:
            self._log_command_error("Error getting browser item", e)
            raise   
    
    
    
    def _load_instrument_or_effect(self, track_index, uri, position=None):
        """Load an instrument or effect onto a track by its browser URI.

        The command dispatcher above calls this method, but it was never
        defined — and "load_instrument_or_effect" was missing from the list of
        main-thread commands as well, so the command fell through to the final
        "Unknown command" branch. Loading a device is exactly what
        _load_browser_item does, so delegate to it; the only difference is the
        parameter name the MCP server uses ("uri" vs "item_uri").
        """
        return self._load_browser_item(track_index, uri, position)

    def _load_browser_item(self, track_index, item_uri, position=None):
        """Load a browser item onto a track; with `position`, then move the new
        device to that final index of the chain (see _positioned_load_step)."""
        strict_index(track_index, "track_index", len(self._song.tracks))
        track = self._song.tracks[track_index]
        app = self.application()
        item = self._find_browser_item_by_uri(app.browser, item_uri)
        if item is None or not getattr(item, "is_loadable", False):
            raise ValueError("Browser item is unavailable or not loadable")
        before = list(track.devices)
        if len(before) > 128:
            raise ValueError("Device chain exceeds completion-check bound")
        if position is not None:
            # Checked before anything loads: one new device can end at 0..len(before).
            position = strict_index(position, "position")
            if position > len(before):
                raise IndexError("position %d is out of range: after loading, the chain has %d device(s), "
                                 "so use 0..%d" % (position, len(before) + 1, len(before)))
            self._require_move_device()
        def fingerprint(devices):
            return [tuple(float(p.value) for p in list(d.parameters)[:256]) for d in devices]
        old_values = fingerprint(before)
        view = self._song.view
        selected = view.selected_track
        def cleanup(failed):
            if same_live_object(view.selected_track, track):
                view.selected_track = selected
        def step():
            if not any(same_live_object(track, current) for current in self._song.tracks):
                raise CommandFailure("stale_target", "Load target disappeared")
            after = list(track.devices)
            changed = len(after) != len(before) or any(not same_live_object(a, b) for a, b in zip(after, before))
            if not changed and fingerprint(after) == old_values:
                return _WAIT_FOR_TICK
            return {"loaded": True, "settled": True, "item_name": item.name,
                    "track_name": track.name, "uri": item_uri,
                    "new_devices": [d.name for d in after if not any(same_live_object(d, old) for old in before)]}
        try:
            view.selected_track = track
            app.browser.load_item(item)
        except Exception:
            cleanup(True)
            raise
        if position is not None:
            positioned, cancel_move = self._positioned_load_step(track, before, item, item_uri, position)
            def positioned_cleanup(failed):
                try:
                    cancel_move(failed)
                finally:
                    cleanup(failed)
            return DeferredOperation(positioned, positioned_cleanup, max_ticks=LOAD_POSITION_WAIT_TICKS + 4)
        # No change is not proof of completion (including identical preset reload).
        return DeferredOperation(step, cleanup, max_ticks=50)

    def _positioned_load_step(self, track, before, item, item_uri, position):
        """Step of a load with a position: find the new device, then move it.

        The item loads where Live puts it, as without a position (the end of the
        chain). The new device is the one whose identity was not in `before`; it is
        moved with _device_move_step. The load itself always stands and nothing is
        deleted: a device that does not appear within LOAD_POSITION_WAIT_TICKS (slow
        plug-in), several new devices, or a move Live does not complete are reported
        with moved=false instead of an error. Returns (step, cancel).
        """
        state = {"waited": 0, "device": None, "move": None, "cancel": None}

        def report(**fields):
            result = {"loaded": True, "settled": True, "item_name": item.name, "track_name": track.name,
                      "uri": item_uri, "position_requested": position, "moved": False, "positioned": False}
            result.update(fields)
            return result

        def step():
            if not any(same_live_object(track, current) for current in self._song.tracks):
                raise CommandFailure("stale_target", "Load target disappeared")
            if state["move"] is None:
                fresh = [d for d in track.devices if not any(same_live_object(d, old) for old in before)]
                if not fresh:
                    state["waited"] += 1
                    if state["waited"] < LOAD_POSITION_WAIT_TICKS:
                        return _WAIT_FOR_TICK
                    return report(loaded=None, settled=False, move_pending=True, new_devices=[],
                                  devices=self._chain_positions(track),
                                  note="Load requested, but no new device appeared within %d display ticks "
                                       "(a slow plug-in may still be loading), so nothing was moved yet. When "
                                       "get_device_chain shows the device (normally at the end of the chain), "
                                       "call move_device with its device_id." % LOAD_POSITION_WAIT_TICKS)
                names = [str(d.name) for d in fresh]
                if len(fresh) > 1:
                    return report(new_devices=names, devices=self._chain_positions(track),
                                  note="Several new devices appeared, so none was moved; move the right one "
                                       "with move_device.")
                device = state["device"] = fresh[0]
                count = len(track.devices)
                if position >= count:
                    return report(new_devices=names, device_id=self._identity_for(device),
                                  position=self._device_position(track, device), devices=self._chain_positions(track),
                                  note="Not moved: after loading the chain has %d device(s), so position %d does "
                                       "not exist (the load replaced a device?)." % (count, position))
                state["move"], state["cancel"], failure = self._device_move_step(track, device, position)
                if failure is None:
                    return _WAIT_FOR_TICK  # read the move back again on the next tick
            outcome = state["move"]()
            if outcome is _WAIT_FOR_TICK:
                return outcome
            device = state["device"]
            fields = {"new_devices": [str(device.name)], "device_id": self._identity_for(device),
                      "position": outcome["position"], "loaded_at": outcome["from_position"],
                      "devices": self._chain_positions(track)}
            if outcome.get("code"):
                fields.update(move_error=outcome["error"], rollback_complete=outcome["rollback_complete"],
                              note="Loaded, but not moved to position %d (see move_error)." % position)
                return report(**fields)
            return report(moved=outcome["moved"], positioned=True, **fields)

        def cancel(failed):
            if state["cancel"] is not None:
                state["cancel"](failed)
        return step, cancel


    
    # Substring markers that point a URI at a likely root. Unmatched URIs fall
    # back to the default search order.
    _URI_ROOT_HINTS = (
        ('plugins',       ('vst:', 'vst3:', 'au:', 'query:plugins', 'plugin#')),
        ('max_for_live',  ('max for live', 'maxforlive', 'm4l', 'query:max')),
        ('user_library',  ('user library', 'userlibrary', 'query:user library', 'query:user-library')),
        ('packs',         ('query:packs', '/packs/')),
        ('samples',       ('query:samples', 'sample:', '/samples/')),
        ('drums',         ('query:drums', '/drums/')),
        ('instruments',   ('query:instruments', '/instruments/')),
        ('sounds',        ('query:sounds', '/sounds/')),
        ('audio_effects', ('query:audio effects', 'audioeffects', '/audio_effects/')),
        ('midi_effects',  ('query:midi effects', 'midieffects', '/midi_effects/')),
    )

    def _order_roots_by_uri(self, roots, uri):
        """Reorder ``roots`` so the URI's likely root is walked first."""
        if not isinstance(uri, (bytes, str)) or not uri:
            return roots
        lowered = uri.lower()
        for attr, markers in self._URI_ROOT_HINTS:
            if any(m in lowered for m in markers):
                head = [(a, r) for (a, r) in roots if a == attr]
                tail = [(a, r) for (a, r) in roots if a != attr]
                return head + tail
        return roots

    def _find_browser_item_by_uri(self, browser_or_item, uri, max_depth=10, current_depth=0):
        """Find a browser item by its URI.

        Top-level lookups are memoised on ``self._uri_cache`` so repeated
        loads of the same URI don't re-walk the entire browser tree.
        """
        if current_depth == 0:
            cache = getattr(self, '_uri_cache', None)
            if cache is None:
                self._uri_cache = cache = {}
            if uri in cache:
                return cache[uri]
            result = self._walk_browser_for_uri(browser_or_item, uri, max_depth, 0)
            if result is not None:
                cache[uri] = result
            return result
        return self._walk_browser_for_uri(browser_or_item, uri, max_depth, current_depth)

    def _walk_browser_for_uri(self, browser_or_item, uri, max_depth, current_depth):
        """Recursive walk used by :py:meth:`_find_browser_item_by_uri`."""
        try:
            # Check if this is the item we're looking for
            if hasattr(browser_or_item, 'uri') and browser_or_item.uri == uri:
                return browser_or_item

            # Stop recursion if we've reached max depth
            if current_depth >= max_depth:
                return None

            # Check if this is a browser with root categories
            if hasattr(browser_or_item, 'instruments'):
                roots = [
                    ('instruments', browser_or_item.instruments),
                    ('sounds', browser_or_item.sounds),
                    ('drums', browser_or_item.drums),
                    ('audio_effects', browser_or_item.audio_effects),
                    ('midi_effects', browser_or_item.midi_effects),
                ]
                for extra_attr in ('plugins', 'max_for_live', 'user_library', 'packs', 'samples'):
                    if hasattr(browser_or_item, extra_attr):
                        try:
                            roots.append((extra_attr, getattr(browser_or_item, extra_attr)))
                        except (AttributeError, RuntimeError) as e:
                            self.log_message("Could not access browser.{0}: {1}".format(extra_attr, str(e)))

                for _attr, category in self._order_roots_by_uri(roots, uri):
                    item = self._find_browser_item_by_uri(category, uri, max_depth, current_depth + 1)
                    if item:
                        return item

                return None

            # Check if this item has children
            if hasattr(browser_or_item, 'children') and browser_or_item.children:
                for child in browser_or_item.children:
                    item = self._find_browser_item_by_uri(child, uri, max_depth, current_depth + 1)
                    if item:
                        return item

            return None
        except Exception as e:
            self.log_message("Error finding browser item by URI: {0}".format(str(e)))
            return None
    
    # Helper methods

    def _find_blend_parameter(self, device):
        """Find Dry/Wet, Mix, or Amount on a device for Magnitude mapping."""
        preferred = ("Dry/Wet", "Dry Wet", "Mix", "Amount")
        by_name = {}
        for param in device.parameters:
            try:
                by_name[param.name] = param
            except Exception:
                continue
        for name in preferred:
            if name in by_name:
                return by_name[name], name
        # Case-insensitive fallback
        lowered = dict((k.lower(), (v, k)) for k, v in by_name.items())
        for name in preferred:
            hit = lowered.get(name.lower())
            if hit:
                return hit[0], hit[1]
        return None, None

    def _inspect_rack(self, track_index, device_index=0):
        """Inspect a rack's nested devices and blend parameters."""
        if track_index < 0 or track_index >= len(self._song.tracks):
            raise IndexError("Track index out of range")
        track = self._song.tracks[track_index]
        if device_index < 0 or device_index >= len(track.devices):
            raise IndexError("Device index out of range")
        rack = track.devices[device_index]
        if not getattr(rack, "can_have_chains", False):
            raise ValueError("Device '{0}' is not a rack".format(rack.name))

        devices_info = []
        for chain_index, chain in enumerate(rack.chains):
            for nested in chain.devices:
                blend, blend_name = self._find_blend_parameter(nested)
                param_names = []
                try:
                    param_names = [p.name for p in nested.parameters]
                except Exception:
                    pass
                devices_info.append({
                    "chain_index": chain_index,
                    "name": nested.name,
                    "class_name": nested.class_name,
                    "blend_param": blend_name,
                    "parameters": param_names,
                })

        return {
            "track_index": track_index,
            "device_index": device_index,
            "rack_name": rack.name,
            "has_macro_map": hasattr(rack, "macro_map"),
            "has_rename_macro": hasattr(rack, "rename_macro"),
            "macros_mapped": list(getattr(rack, "macros_mapped", [])),
            "devices": devices_info,
        }

    def _map_rack_magnitude(self, track_index, device_index=0, macro_name="Magnitude"):
        """Rename Macro 1 and map nested Dry/Wet (or Mix/Amount) params to it."""
        if track_index < 0 or track_index >= len(self._song.tracks):
            raise IndexError("Track index out of range")
        track = self._song.tracks[track_index]
        if device_index < 0 or device_index >= len(track.devices):
            raise IndexError("Device index out of range")
        rack = track.devices[device_index]
        if not getattr(rack, "can_have_chains", False):
            raise ValueError("Device '{0}' is not a rack".format(rack.name))
        if not hasattr(rack, "macro_map"):
            raise RuntimeError(
                "RackDevice.macro_map is unavailable in this Live version")

        # Ensure at least one macro is visible
        try:
            visible = int(getattr(rack, "visible_macro_count", 1) or 1)
            while visible < 1 and hasattr(rack, "add_macro"):
                rack.add_macro()
                visible = int(rack.visible_macro_count)
        except Exception as e:
            self.log_message("Could not adjust visible macros: {0}".format(e))

        if hasattr(rack, "rename_macro"):
            rack.rename_macro(0, macro_name)
        else:
            # Fallback: Macro 1 is usually parameters[1] (0 = Device On)
            try:
                if len(rack.parameters) > 1:
                    rack.parameters[1].name = macro_name
            except Exception:
                pass

        mapped = []
        skipped = []
        for chain_index, chain in enumerate(rack.chains):
            for nested in chain.devices:
                blend, blend_name = self._find_blend_parameter(nested)
                if not blend:
                    skipped.append({
                        "device": nested.name,
                        "reason": "no Dry/Wet, Mix, or Amount parameter",
                    })
                    continue
                try:
                    rack.macro_map(0, blend)
                    mapped.append({
                        "device": nested.name,
                        "parameter": blend_name,
                        "chain_index": chain_index,
                    })
                except Exception as e:
                    skipped.append({
                        "device": nested.name,
                        "parameter": blend_name,
                        "reason": str(e),
                    })

        return {
            "rack_name": rack.name,
            "macro_name": macro_name,
            "macro_index": 0,
            "mapped": mapped,
            "skipped": skipped,
            "macros_mapped": list(getattr(rack, "macros_mapped", [])),
        }
    
    def _get_device_type(self, device):
        """Get the type of a device"""
        try:
            # Simple heuristic - in a real implementation you'd look at the device class
            if device.can_have_drum_pads:
                return "drum_machine"
            elif device.can_have_chains:
                return "rack"
            elif "instrument" in device.class_display_name.lower():
                return "instrument"
            elif "audio_effect" in device.class_name.lower():
                return "audio_effect"
            elif "midi_effect" in device.class_name.lower():
                return "midi_effect"
            else:
                return "unknown"
        except:
            return "unknown"

    # ── State snapshot helpers ──────────────────────────────────────

    def _safe_attr(self, obj, attr, cast=None, default=None):
        try:
            val = getattr(obj, attr)
            if callable(val):
                return default
            if cast is not None:
                return cast(val)
            return val
        except Exception:
            return default

    def _midi_clip_type(self, clip):
        """Live 13's Clip.midi_clip_type (0 = piano roll, 1 = Step Sequencer).

        None only when the clip is not a MIDI clip or the property does not
        exist (AttributeError: Live <= 12), so older Live behaves as before.

        Fails closed otherwise: if the property exists but cannot be read, or
        holds something that is not an integer, this raises rather than
        returning None. None means "normal MIDI clip" to the write guard, and
        Live silently accepts invisible notes in Step Sequencer clips, so an
        unreadable type must never be mistaken for a safe one.
        """
        if not getattr(clip, "is_midi_clip", False):
            return None
        try:
            value = clip.midi_clip_type
        except AttributeError:
            return None
        except Exception as e:
            raise Exception("Could not read midi_clip_type: %s" % e)
        if isinstance(value, bool):
            raise Exception("Unexpected midi_clip_type value: %s" % _short_repr(value))
        try:
            as_int = int(value)
        except Exception:
            raise Exception("Unexpected midi_clip_type value: %s" % _short_repr(value))
        # Only a float can be non-integral; an int-like enum (as Boost.Python
        # exposes Live enums) must pass even if it does not compare equal.
        if isinstance(value, float) and as_int != value:
            raise Exception("Unexpected midi_clip_type value: %s" % _short_repr(value))
        return as_int

    def _checked_midi_clip_type_for_write(self, clip):
        """Return the clip type, refusing anything but a plain MIDI clip."""
        try:
            midi_clip_type = self._midi_clip_type(clip)
        except Exception as e:
            raise Exception(
                "Refusing to modify notes: cannot determine whether this is a "
                "Step Sequencer clip (%s). Notes written to a Step Sequencer "
                "clip are stored invisibly." % e)
        if midi_clip_type:
            raise Exception(step_sequencer_error(midi_clip_type))
        return midi_clip_type

    def _is_non_standard_midi_clip(self, clip):
        """True for any MIDI clip that is not a plain piano-roll clip.

        Checked as != 0 rather than == 1: other values may exist and none of
        them is known to show API-written notes. Raises when the type cannot
        be determined (see _midi_clip_type).
        """
        return bool(self._midi_clip_type(clip))

    def _clip_type_info(self, clip):
        """Fields that tell a reader whether the returned notes are trustworthy.

        Readers must not fail a whole track or snapshot over one clip, so an
        unreadable type is reported instead of raised, and it counts as
        "may not match the UI".
        """
        try:
            midi_clip_type = self._midi_clip_type(clip)
        except Exception as e:
            return {
                "midi_clip_type": None,
                "midi_clip_type_error": str(e),
                "notes_may_not_match_ui": True,
            }
        return {
            "midi_clip_type": midi_clip_type,
            "notes_may_not_match_ui": bool(midi_clip_type),
        }


    def _notes_from_clip(self, clip):
        """Extract MIDI notes from a clip (incl. MPE/expression when available)."""
        notes = []
        if not clip or not getattr(clip, "is_midi_clip", False):
            return notes

        if hasattr(clip, "get_notes_extended"):
            try:
                raw = clip.get_notes_extended(0, 128, 0.0, float(clip.length) + 1.0)
                for n in raw:
                    entry = {
                        "pitch": int(getattr(n, "pitch", 0)),
                        "start_time": float(getattr(n, "start_time", 0.0)),
                        "duration": float(getattr(n, "duration", 0.0)),
                        "velocity": float(getattr(n, "velocity", 0)),
                        "mute": bool(getattr(n, "mute", False)),
                    }
                    for opt, caster in [
                        ("probability", float),
                        ("velocity_deviation", float),
                        ("release_velocity", float),
                        ("note_id", int),
                    ]:
                        if hasattr(n, opt):
                            try:
                                entry[opt] = caster(getattr(n, opt))
                            except Exception:
                                pass
                    for opt in ("pitch_bend_range", "pressure", "timbre", "slide"):
                        if hasattr(n, opt):
                            try:
                                entry[opt] = float(getattr(n, opt))
                            except Exception:
                                pass
                    notes.append(entry)
                return notes
            except Exception as e:
                self.log_message("get_notes_extended failed, falling back: " + str(e))

        if hasattr(clip, "get_notes"):
            try:
                raw = clip.get_notes(0.0, 0, float(clip.length) + 1.0, 128)
                for n in raw:
                    notes.append({
                        "pitch": int(n[0]),
                        "start_time": float(n[1]),
                        "duration": float(n[2]),
                        "velocity": float(n[3]),
                        "mute": bool(n[4]) if len(n) > 4 else False,
                    })
            except Exception as e:
                self.log_message("get_notes failed: " + str(e))
        return notes

    def _warp_markers_from_clip(self, clip):
        markers = []
        try:
            raw = getattr(clip, "warp_markers", None)
            if not raw:
                return markers
            for m in raw:
                markers.append({
                    "beat_time": float(getattr(m, "beat_time", getattr(m, "time", 0.0))),
                    "sample_time": float(
                        getattr(m, "sample_time", getattr(m, "time", 0.0))
                    ),
                })
        except Exception as e:
            self.log_message("warp_markers read failed: " + str(e))
        return markers

    def _automated_params_for_device(self, device):
        automated = []
        try:
            for param in device.parameters:
                is_auto = False
                try:
                    if hasattr(param, "automation_state"):
                        is_auto = int(param.automation_state) != 0
                    elif hasattr(param, "is_automated"):
                        is_auto = bool(param.is_automated)
                except Exception:
                    continue
                if is_auto:
                    automated.append(param.name)
        except Exception:
            pass
        return automated

    # Racks nest, and a pathological project could nest deeply. Cap the walk so
    # a snapshot can never blow the stack or the payload size.
    _MAX_CHAIN_DEPTH = 4

    def _serialize_device(self, device, device_index, include_params=True, depth=0):
        info = {
            "index": device_index,
            "name": device.name,
            "class_name": device.class_name,
            "type": self._get_device_type(device),
        }
        automated = self._automated_params_for_device(device)
        if automated:
            info["automated_parameters"] = automated
            info["automation_enabled"] = True
        else:
            info["automation_enabled"] = False

        if include_params:
            params = []
            try:
                for p_index, param in enumerate(device.parameters):
                    try:
                        entry = {
                            "index": p_index,
                            "name": param.name,
                            "value": float(param.value),
                            "min": float(param.min),
                            "max": float(param.max),
                            "is_enabled": bool(getattr(param, "is_enabled", True)),
                            "is_quantized": bool(getattr(param, "is_quantized", False)),
                        }
                        if hasattr(param, "value_string"):
                            entry["value_string"] = str(param.value_string)
                        if hasattr(param, "automation_state"):
                            try:
                                entry["automation_state"] = int(param.automation_state)
                            except Exception:
                                pass
                        params.append(entry)
                    except Exception:
                        continue
            except Exception as e:
                self.log_message("Error reading device parameters: " + str(e))
            info["parameters"] = params

        # Devices inside a rack carry the actual sound design — a drum rack's
        # nested Operator, an instrument rack's filter. Without this walk a rack
        # contributes only its 8 macros and the timbral state is invisible.
        if getattr(device, "can_have_chains", False):
            if depth >= self._MAX_CHAIN_DEPTH:
                info["chains_truncated"] = True
            else:
                info["chains"] = self._serialize_chains(
                    device, include_params=include_params, depth=depth
                )
        return info

    def _serialize_chains(self, rack, include_params=True, depth=0):
        chains = []
        try:
            chain_lists = [("chains", getattr(rack, "chains", []))]
            returns = getattr(rack, "return_chains", None)
            if returns:
                chain_lists.append(("return_chains", returns))

            for kind, chain_list in chain_lists:
                for chain_index, chain in enumerate(chain_list):
                    entry = {
                        "index": chain_index,
                        "kind": kind,
                        "chain_name": self._safe_attr(chain, "name", str, ""),
                        "mute": bool(self._safe_attr(chain, "mute", bool, False)),
                        "solo": bool(self._safe_attr(chain, "solo", bool, False)),
                    }
                    try:
                        mixer = chain.mixer_device
                        entry["volume"] = float(mixer.volume.value)
                        entry["panning"] = float(mixer.panning.value)
                    except Exception:
                        pass

                    # Drum racks expose the pad's note, which is what ties a
                    # nested device back to the kick/snare/hat it voices.
                    note = self._safe_attr(chain, "out_note", int, None)
                    if note is not None:
                        entry["out_note"] = note

                    nested = []
                    try:
                        for d_i, dev in enumerate(chain.devices):
                            nested.append(
                                self._serialize_device(
                                    dev,
                                    d_i,
                                    include_params=include_params,
                                    depth=depth + 1,
                                )
                            )
                    except Exception as e:
                        self.log_message("Error reading chain devices: " + str(e))
                    entry["devices"] = nested
                    chains.append(entry)
        except Exception as e:
            self.log_message("Error serializing rack chains: " + str(e))
        return chains

    def _serialize_clip_common(self, clip):
        info = {
            "looping": bool(self._safe_attr(clip, "looping", bool, False)),
            "loop_start": self._safe_attr(clip, "loop_start", float, None),
            "loop_end": self._safe_attr(clip, "loop_end", float, None),
            "warping": bool(self._safe_attr(clip, "warping", bool, False)),
            "warp_mode": self._safe_attr(clip, "warp_mode", int, None),
            "gain": self._safe_attr(clip, "gain", float, None),
            "pitch_coarse": self._safe_attr(clip, "pitch_coarse", int, None),
            "pitch_fine": self._safe_attr(clip, "pitch_fine", int, None),
            "launch_mode": self._safe_attr(clip, "launch_mode", int, None),
        }
        for attr in ("file_path", "file_path_relative"):
            path = self._safe_attr(clip, attr, str, None)
            if path:
                info["file_path"] = path
                break
        markers = self._warp_markers_from_clip(clip)
        if markers:
            info["warp_markers"] = markers
            info["warp_marker_count"] = len(markers)
        return dict((k, v) for k, v in info.items() if v is not None)

    def _serialize_session_clip(self, clip, include_notes=True):
        info = {
            "name": clip.name,
            "length": float(clip.length),
            "is_playing": bool(clip.is_playing),
            "is_recording": bool(getattr(clip, "is_recording", False)),
            "is_midi_clip": bool(getattr(clip, "is_midi_clip", False)),
            "is_audio_clip": bool(getattr(clip, "is_audio_clip", False)),
            "color": int(getattr(clip, "color", 0)),
        }
        info.update(self._serialize_clip_common(clip))
        if info["is_midi_clip"]:
            info.update(self._clip_type_info(clip))
        if include_notes and info["is_midi_clip"]:
            info["notes"] = self._notes_from_clip(clip)
            info["note_count"] = len(info["notes"])
        return info


    def _serialize_arrangement_clip(self, clip, include_notes=True):
        info = {
            "name": clip.name,
            "start_time": float(clip.start_time),
            "end_time": float(clip.end_time),
            "length": float(clip.length),
            "color": int(getattr(clip, "color", 0)),
            "is_midi_clip": bool(getattr(clip, "is_midi_clip", False)),
            "is_audio_clip": bool(getattr(clip, "is_audio_clip", False)),
            "is_playing": bool(getattr(clip, "is_playing", False)),
        }
        info.update(self._serialize_clip_common(clip))
        if info["is_midi_clip"]:
            info.update(self._clip_type_info(clip))
        if include_notes and info["is_midi_clip"]:
            info["notes"] = self._notes_from_clip(clip)
            info["note_count"] = len(info["notes"])
        return info


    def _serialize_sends(self, track):
        sends = []
        try:
            for i, send in enumerate(track.mixer_device.sends):
                sends.append({
                    "index": i,
                    "value": float(send.value),
                    "name": str(getattr(send, "name", "Send %d" % i)),
                })
        except Exception:
            pass
        return sends

    def _serialize_scenes(self):
        scenes = []
        try:
            for i, scene in enumerate(self._song.scenes):
                scenes.append({
                    "index": i,
                    "name": str(scene.name),
                    "tempo": self._safe_attr(scene, "tempo", float, None),
                    "is_triggered": bool(self._safe_attr(scene, "is_triggered", bool, False)),
                })
        except Exception as e:
            self.log_message("scenes serialize failed: " + str(e))
        return scenes

    def _serialize_cue_points(self):
        cues = []
        try:
            for cue in self._song.cue_points:
                cues.append({
                    "name": str(getattr(cue, "name", "")),
                    "time": float(getattr(cue, "time", 0.0)),
                })
        except Exception as e:
            self.log_message("cue_points serialize failed: " + str(e))
        return cues

    def _serialize_return_tracks(self, include_params=True):
        returns = []
        try:
            for i, track in enumerate(self._song.return_tracks):
                devices = []
                for d_i, device in enumerate(track.devices):
                    devices.append(
                        self._serialize_device(device, d_i, include_params=include_params)
                    )
                returns.append({
                    "index": i,
                    "name": track.name,
                    "mute": bool(track.mute),
                    "solo": bool(track.solo),
                    "volume": float(track.mixer_device.volume.value),
                    "panning": float(track.mixer_device.panning.value),
                    "devices": devices,
                })
                returns[-1].update(self._output_meters(track))
        except Exception as e:
            self.log_message("return_tracks serialize failed: " + str(e))
        return returns

    def _serialize_master_track(self, include_params=True):
        """Master chain — the bus compressor/limiter that shapes the final sound."""
        try:
            track = self._song.master_track
            devices = []
            for d_i, device in enumerate(track.devices):
                devices.append(
                    self._serialize_device(device, d_i, include_params=include_params)
                )
            result = {
                "volume": float(track.mixer_device.volume.value),
                "panning": float(track.mixer_device.panning.value),
                "devices": devices,
            }
            result.update(self._output_meters(track))
            return result
        except Exception as e:
            self.log_message("master_track serialize failed: " + str(e))
            return None

    def _get_clip_notes(self, track_index, clip_index):
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            track = self._song.tracks[track_index]
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            slot = track.clip_slots[clip_index]
            if not slot.has_clip:
                raise Exception("No clip in slot")
            clip = slot.clip
            if not getattr(clip, "is_midi_clip", False):
                raise Exception("Clip is not a MIDI clip")
            notes = self._notes_from_clip(clip)
            result = {
                "track_index": track_index,
                "clip_index": clip_index,
                "clip_name": clip.name,
                "length": float(clip.length),
                "note_count": len(notes),
                "notes": notes,
            }
            result.update(self._clip_type_info(clip))
            return result
        except Exception as e:
            self.log_message("Error getting clip notes: " + str(e))
            raise


    def _get_device_parameters(self, track_index, device_index):
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            track = self._song.tracks[track_index]
            if device_index < 0 or device_index >= len(track.devices):
                raise IndexError("Device index out of range")
            device = track.devices[device_index]
            return {
                "track_index": track_index,
                "device": self._serialize_device(device, device_index, include_params=True),
            }
        except Exception as e:
            self.log_message("Error getting device parameters: " + str(e))
            raise

    def _get_session_snapshot(self, include_notes=True, include_params=True):
        """Full v2 project state dump: session, tracks, clips, devices and mixer."""
        try:
            session = self._get_session_info()
            tracks = []
            for track_index, track in enumerate(self._song.tracks):
                clip_slots = []
                for slot_index, slot in enumerate(track.clip_slots):
                    clip_info = None
                    if slot.has_clip:
                        clip_info = self._serialize_session_clip(
                            slot.clip, include_notes=include_notes
                        )
                    clip_slots.append({
                        "index": slot_index,
                        "has_clip": bool(slot.has_clip),
                        "clip": clip_info,
                    })

                devices = []
                for device_index, device in enumerate(track.devices):
                    devices.append(
                        self._serialize_device(
                            device, device_index, include_params=include_params
                        )
                    )

                arrangement_clips = []
                try:
                    for clip in track.arrangement_clips:
                        arrangement_clips.append(
                            self._serialize_arrangement_clip(
                                clip, include_notes=include_notes
                            )
                        )
                except Exception as e:
                    self.log_message(
                        "arrangement_clips unavailable on track %d: %s"
                        % (track_index, str(e))
                    )

                tracks.append({
                    "index": track_index,
                    "name": track.name,
                    "is_audio_track": bool(track.has_audio_input),
                    "is_midi_track": bool(track.has_midi_input),
                    "mute": bool(track.mute),
                    "solo": bool(track.solo),
                    "arm": self._safe_arm(track),
                    "volume": float(track.mixer_device.volume.value),
                    "panning": float(track.mixer_device.panning.value),
                    "sends": self._serialize_sends(track),
                    "clip_slots": clip_slots,
                    "devices": devices,
                    "arrangement_clips": arrangement_clips,
                })
                tracks[-1].update(self._output_meters(track))

            return {
                "schema": "ableton_mcp_snapshot_v2",
                "session": session,
                "tracks": tracks,
                "scenes": self._serialize_scenes(),
                "return_tracks": self._serialize_return_tracks(
                    include_params=include_params
                ),
                "master_track": self._serialize_master_track(
                    include_params=include_params
                ),
                "cue_points": self._serialize_cue_points(),
                "include_notes": bool(include_notes),
                "include_params": bool(include_params),
            }
        except Exception as e:
            self.log_message("Error getting session snapshot: " + str(e))
            raise

    def _set_device_parameter(self, track_index, device_index, parameter_index, value):
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            track = self._song.tracks[track_index]
            if device_index < 0 or device_index >= len(track.devices):
                raise IndexError("Device index out of range")
            device = track.devices[device_index]
            if parameter_index < 0 or parameter_index >= len(device.parameters):
                raise IndexError("Parameter index out of range")
            param = device.parameters[parameter_index]
            value = float(value)
            if not float(param.min) <= value <= float(param.max):
                raise ValueError("Value is outside the range of parameter '{0}'".format(param.name))
            old = float(param.value)
            param.value = value
            return {
                "track_index": track_index,
                "device_index": device_index,
                "parameter_index": parameter_index,
                "name": param.name,
                "old_value": old,
                "value": float(param.value),
                "min": float(param.min),
                "max": float(param.max),
            }
        except Exception as e:
            self.log_message("Error setting device parameter: " + str(e))
            raise

    def get_browser_tree(self, category_type="all"):
        """
        Get a simplified tree of browser categories.
        
        Args:
            category_type: Type of categories to get ('all', 'instruments', 'sounds', etc.)
            
        Returns:
            Dictionary with the browser tree structure
        """
        try:
            # Access the application's browser instance instead of creating a new one
            app = self.application()
            if not app:
                raise RuntimeError("Could not access Live application")
                
            # Check if browser is available
            if not hasattr(app, 'browser') or app.browser is None:
                raise RuntimeError("Browser is not available in the Live application")
            
            # Log available browser attributes to help diagnose issues
            browser_attrs = [attr for attr in dir(app.browser) if not attr.startswith('_')]
            self.log_message("Available browser attributes: {0}".format(browser_attrs))
            
            result = {
                "type": category_type,
                "categories": [],
                "available_categories": browser_attrs
            }
            
            # The full browser is far too large to serialise, so descend one
            # level and mark anything deeper with has_more. The MCP server
            # renders that as "[...]" and get_browser_items_at_path walks on
            # from there.
            max_depth = 1
            max_children = 64
            folder_count = [0]

            def process_item(item, depth=0):
                if not item:
                    return None

                children = getattr(item, 'children', None) or []
                is_folder = bool(children)
                if is_folder:
                    folder_count[0] += 1

                node = {
                    "name": item.name if hasattr(item, 'name') else "Unknown",
                    "is_folder": is_folder,
                    "is_device": hasattr(item, 'is_device') and item.is_device,
                    "is_loadable": hasattr(item, 'is_loadable') and item.is_loadable,
                    "uri": item.uri if hasattr(item, 'uri') else None,
                    "children": []
                }

                if is_folder and depth >= max_depth:
                    node["has_more"] = True
                    return node

                for child in children[:max_children]:
                    try:
                        processed = process_item(child, depth + 1)
                    except Exception as e:
                        self.log_message("Error processing browser child: {0}".format(str(e)))
                        continue
                    if processed:
                        node["children"].append(processed)
                if len(children) > max_children:
                    node["has_more"] = True

                return node

            # Process based on category type and available attributes
            if (category_type == "all" or category_type == "instruments") and hasattr(app.browser, 'instruments'):
                try:
                    instruments = process_item(app.browser.instruments)
                    if instruments:
                        instruments["name"] = "Instruments"  # Ensure consistent naming
                        result["categories"].append(instruments)
                except Exception as e:
                    self.log_message("Error processing instruments: {0}".format(str(e)))
            
            if (category_type == "all" or category_type == "sounds") and hasattr(app.browser, 'sounds'):
                try:
                    sounds = process_item(app.browser.sounds)
                    if sounds:
                        sounds["name"] = "Sounds"  # Ensure consistent naming
                        result["categories"].append(sounds)
                except Exception as e:
                    self.log_message("Error processing sounds: {0}".format(str(e)))
            
            if (category_type == "all" or category_type == "drums") and hasattr(app.browser, 'drums'):
                try:
                    drums = process_item(app.browser.drums)
                    if drums:
                        drums["name"] = "Drums"  # Ensure consistent naming
                        result["categories"].append(drums)
                except Exception as e:
                    self.log_message("Error processing drums: {0}".format(str(e)))
            
            if (category_type == "all" or category_type == "audio_effects") and hasattr(app.browser, 'audio_effects'):
                try:
                    audio_effects = process_item(app.browser.audio_effects)
                    if audio_effects:
                        audio_effects["name"] = "Audio Effects"  # Ensure consistent naming
                        result["categories"].append(audio_effects)
                except Exception as e:
                    self.log_message("Error processing audio_effects: {0}".format(str(e)))
            
            if (category_type == "all" or category_type == "midi_effects") and hasattr(app.browser, 'midi_effects'):
                try:
                    midi_effects = process_item(app.browser.midi_effects)
                    if midi_effects:
                        midi_effects["name"] = "MIDI Effects"
                        result["categories"].append(midi_effects)
                except Exception as e:
                    self.log_message("Error processing midi_effects: {0}".format(str(e)))
            
            # Try to process other potentially available categories
            for attr in browser_attrs:
                if attr not in ['instruments', 'sounds', 'drums', 'audio_effects', 'midi_effects'] and \
                   (category_type == "all" or category_type == attr):
                    try:
                        item = getattr(app.browser, attr)
                        if hasattr(item, 'children') or hasattr(item, 'name'):
                            category = process_item(item)
                            if category:
                                category["name"] = attr.capitalize()
                                result["categories"].append(category)
                    except Exception as e:
                        self.log_message("Error processing {0}: {1}".format(attr, str(e)))
            
            # The MCP server reports this back to the caller; without it the
            # header always claimed zero folders.
            result["total_folders"] = folder_count[0]

            self.log_message("Browser tree generated for {0} with {1} root categories".format(
                category_type, len(result['categories'])))
            return result
            
        except Exception as e:
            self._log_command_error("Error getting browser tree", e)
            raise
    
    def get_browser_items_at_path(self, path):
        """
        Get browser items at a specific path.
        
        Args:
            path: Path in the format "category/folder/subfolder"
                 where category is one of: instruments, sounds, drums, audio_effects, midi_effects
                 or any other available browser category
                 
        Returns:
            Dictionary with items at the specified path
        """
        try:
            # Access the application's browser instance instead of creating a new one
            app = self.application()
            if not app:
                raise RuntimeError("Could not access Live application")
                
            # Check if browser is available
            if not hasattr(app, 'browser') or app.browser is None:
                raise RuntimeError("Browser is not available in the Live application")
            
            # Log available browser attributes to help diagnose issues
            browser_attrs = [attr for attr in dir(app.browser) if not attr.startswith('_')]
            self.log_message("Available browser attributes: {0}".format(browser_attrs))
                
            # Parse the path
            path_parts = path.split("/")
            if not path_parts:
                raise ValueError("Invalid path")
            
            # Determine the root category
            root_category = path_parts[0].lower()
            current_item = None
            
            # Check standard categories first
            if root_category == "instruments" and hasattr(app.browser, 'instruments'):
                current_item = app.browser.instruments
            elif root_category == "sounds" and hasattr(app.browser, 'sounds'):
                current_item = app.browser.sounds
            elif root_category == "drums" and hasattr(app.browser, 'drums'):
                current_item = app.browser.drums
            elif root_category == "audio_effects" and hasattr(app.browser, 'audio_effects'):
                current_item = app.browser.audio_effects
            elif root_category == "midi_effects" and hasattr(app.browser, 'midi_effects'):
                current_item = app.browser.midi_effects
            else:
                # Try to find the category in other browser attributes
                found = False
                for attr in browser_attrs:
                    if attr.lower() == root_category:
                        try:
                            current_item = getattr(app.browser, attr)
                            found = True
                            break
                        except Exception as e:
                            self.log_message("Error accessing browser attribute {0}: {1}".format(attr, str(e)))
                
                if not found:
                    # If we still haven't found the category, return available categories
                    return {
                        "path": path,
                        "error": "Unknown or unavailable category: {0}".format(root_category),
                        "available_categories": browser_attrs,
                        "items": []
                    }
            
            # Navigate through the path
            for i in range(1, len(path_parts)):
                part = path_parts[i]
                if not part:  # Skip empty parts
                    continue
                
                if not hasattr(current_item, 'children'):
                    return {
                        "path": path,
                        "error": "Item at '{0}' has no children".format('/'.join(path_parts[:i])),
                        "items": []
                    }
                
                found = False
                for child in current_item.children:
                    if hasattr(child, 'name') and child.name.lower() == part.lower():
                        current_item = child
                        found = True
                        break
                
                if not found:
                    return {
                        "path": path,
                        "error": "Path part '{0}' not found".format(part),
                        "items": []
                    }
            
            # Get items at the current path
            items = []
            if hasattr(current_item, 'children'):
                for child in current_item.children:
                    item_info = {
                        "name": child.name if hasattr(child, 'name') else "Unknown",
                        "is_folder": hasattr(child, 'children') and bool(child.children),
                        "is_device": hasattr(child, 'is_device') and child.is_device,
                        "is_loadable": hasattr(child, 'is_loadable') and child.is_loadable,
                        "uri": child.uri if hasattr(child, 'uri') else None
                    }
                    items.append(item_info)
            
            result = {
                "path": path,
                "name": current_item.name if hasattr(current_item, 'name') else "Unknown",
                "uri": current_item.uri if hasattr(current_item, 'uri') else None,
                "is_folder": hasattr(current_item, 'children') and bool(current_item.children),
                "is_device": hasattr(current_item, 'is_device') and current_item.is_device,
                "is_loadable": hasattr(current_item, 'is_loadable') and current_item.is_loadable,
                "items": items
            }
            
            self.log_message("Retrieved {0} items at path: {1}".format(len(items), path))
            return result
            
        except Exception as e:
            self._log_command_error("Error getting browser items at path", e)
            raise
