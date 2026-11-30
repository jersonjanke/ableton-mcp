"""Configure VST3 parameters for Live without the screen: read and write ``Default.appc``.

Live keeps a plugin's "Configure" set (the knobs shown in the device panel and
mapped to controllers) in::

    <User Library>\\Defaults\\Plug-In Configurations\\VST3s\\<vendor>\\<plugin>\\Default.appc

a small JSON file: ``device-id`` (``device:vst3:<instr|audiofx>:<class uid>?n=<name>``)
plus one group of parameters, each with its VST3 ParamID, its title and a slot
(``x-slot = n // 4``, ``y-slot = n % 4``). Only NEW instances of the plugin pick
the file up; devices already in a set keep their own configuration.

The ParamIDs come from the plugin itself. Loading plugin code is risky, so this
module never does it in the server process: ``run_vst3_worker`` starts
``vst3_worker.py`` in a child Python (isolated mode, piped stdio, no window),
waits up to ``WORKER_TIMEOUT_S`` and kills the whole process tree if it hangs.
The result is cached per module fingerprint in
``%LOCALAPPDATA%\\ableton-mcp-jj\\cache\\plugin-params``.

Format facts (checked byte for byte against the files Live wrote for Augmented
STRINGS and Piano V3, see ``spikes/appc``): 4-space JSON indentation, LF line
ends, no trailing newline, no BOM, keys in Live's order, parameter ``name`` = the
VST3 parameter title. Assumptions, reported in the results: the vendor folder is
Live's ``vendor`` column (confirmed only for Arturia); non-ASCII titles are written
as UTF-8; in ``?n=`` only spaces were seen encoded (``%20``) while ``$``, ``-``,
``_`` and ``.`` stay literal, so other punctuation is percent-encoded.
"""
from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from . import live_library
from .remote_script_install import backup_path_for, discover_user_library_remote_script_dirs

WORKER_SCRIPT = Path(__file__).resolve().with_name("vst3_worker.py")
WORKER_OUTPUT_PREFIX = "VST3_WORKER_JSON:"  # must match vst3_worker.OUTPUT_PREFIX
WORKER_TIMEOUT_S = 60.0
CACHE_SCHEMA = 1
MAX_CONFIGURED = 128
APPC_ID = "application/vnd.ableton.plugin-configuration"
APPC_FILE = "Default.appc"
APPC_SUBDIR = ("Defaults", "Plug-In Configurations", "VST3s")
DEFAULT_MPE_SETTINGS = {"zone-type": 0, "first-note-channel": 1, "last-note-channel": 15}
SUPPORTED_KINDS = ("instr", "audiofx")
SLOTS_PER_COLUMN = 4

# VST3 ParameterInfo flags
K_CAN_AUTOMATE = 1 << 0
K_IS_READ_ONLY = 1 << 1
K_IS_HIDDEN = 1 << 4
K_IS_PROGRAM_CHANGE = 1 << 15
K_IS_BYPASS = 1 << 16
# Hidden MIDI mapping helpers: JUCE's "MIDI CC 0|7", Arturia's "MIDI CC helper 0|7 [..]",
# "VST3_PitchBend", "VST_ProgramChange_3", "MPE_Aftertouch_2" (about 2080 per plugin).
MIDI_HELPER_TITLE = re.compile(r"^(MIDI CC\b|VST3_|VST_ProgramChange_|MPE_(PitchBend|Aftertouch|Brightness)_)")
_UNSAFE_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# ``?n=`` encoding: unreserved characters plus "$" (seen literal in Live's ids).
_DEVICE_NAME_SAFE = "$"

NEW_INSTANCES_NOTE = (
    "Only NEW instances of the plugin use this configuration: devices already in a set keep "
    "theirs (delete and re-add the plugin, or use Configure on it). Whether Live notices a new "
    "file without restarting is not verified yet; restart Live if a new instance shows no knobs.")

_WORKER_LOCK = threading.Lock()


class PluginConfigError(ValueError):
    """A request that cannot be served as asked (unknown plugin, bad parameter...)."""


class WorkerError(RuntimeError):
    """The parameter worker failed, crashed or returned something unreadable."""


class WorkerTimeout(WorkerError):
    """The worker did not finish in time and was killed."""

    def __init__(self, message: str, pid: int, returncode: int | None):
        super().__init__(message)
        self.pid = pid
        self.returncode = returncode


# ---------------------------------------------------------------------------
# Child process
# ---------------------------------------------------------------------------

def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the worker and anything it started (taskkill /T), then make sure it is gone."""
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           timeout=15, creationflags=_no_window_flags())
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()  # TerminateProcess on Windows; harmless if already dead
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _tail(data: bytes | None, limit: int = 400) -> str:
    text = (data or b"").decode("utf-8", errors="replace").strip()
    return text[-limit:]


def run_vst3_worker(plugin_path: str | os.PathLike, *, cid: str | None = None, name: str | None = None,
                    timeout: float = WORKER_TIMEOUT_S, worker: str | os.PathLike | None = None,
                    python: str | None = None) -> dict[str, Any]:
    """Run ``vst3_worker.py`` on one plugin in a child process and return its JSON result.

    The plugin DLL is never loaded here. The child gets no stdin and piped
    stdout/stderr (it must never write to the MCP server's stdio), runs in Python's
    isolated mode (``-I``) and, on timeout, is killed with its whole process tree.
    """
    if sys.platform != "win32":
        raise WorkerError("Reading VST3 parameters is only supported on Windows")
    command = [python or sys.executable, "-I", str(worker or WORKER_SCRIPT), str(plugin_path)]
    if cid:
        command += ["--cid", cid]
    if name:
        command += ["--name", name]
    with _WORKER_LOCK:  # one plugin load at a time
        started = time.monotonic()
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, creationflags=_no_window_flags())
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError, OSError):
                pass
            raise WorkerTimeout(
                f"Loading {plugin_path} did not finish in {timeout:g} s; the worker process "
                f"(pid {proc.pid}) was killed. The plugin may be waiting on a dialog "
                "(authorization, demo, update) or hanging on load.", proc.pid, proc.returncode)
        finally:
            if proc.poll() is None:  # any other way out must not leave the plugin running
                _kill_tree(proc)
    lines = [line for line in (stdout or b"").decode("ascii", errors="replace").splitlines()
             if line.startswith(WORKER_OUTPUT_PREFIX)]
    if not lines:
        raise WorkerError(
            f"The parameter worker exited with code {proc.returncode} after "
            f"{time.monotonic() - started:.1f} s without a result (the plugin probably crashed). "
            f"stderr: {_tail(stderr) or '(empty)'}")
    try:
        payload = json.loads(lines[-1][len(WORKER_OUTPUT_PREFIX):])
    except ValueError as error:
        raise WorkerError(f"The parameter worker returned unreadable JSON: {error}") from error
    if not isinstance(payload, dict) or not payload.get("ok"):
        message = payload.get("error") if isinstance(payload, dict) else None
        raise WorkerError(f"The plugin could not be scanned: {message or 'unknown error'}")
    if not isinstance(payload.get("parameters"), list) or not payload.get("uid"):
        raise WorkerError("The parameter worker returned no parameter list")
    return payload


# ---------------------------------------------------------------------------
# Plugin lookup (Live's plugin database, read-only)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PluginRef:
    name: str
    vendor: str
    version: str
    kind_token: str       # "instr" / "audiofx" (from Live's dev_identifier)
    uid: str
    dev_identifier: str
    path: str
    fingerprint: str

    @property
    def kind(self) -> str:
        return live_library.device_kind(self.dev_identifier)

    def summary(self) -> dict[str, Any]:
        return {"name": self.name, "vendor": self.vendor, "version": self.version, "format": "VST3",
                "kind": self.kind, "uid": self.uid, "path": self.path}


def _vst3_parts(dev_identifier: str) -> tuple[str, str] | None:
    parts = dev_identifier.split("?", 1)[0].split(":")
    if len(parts) == 4 and parts[0] == "device" and parts[1] == "vst3":
        return parts[2], parts[3]
    return None


def _describe(plugin: dict[str, Any]) -> str:
    vendor = f", {plugin['vendor']}" if plugin["vendor"] else ""
    uid = _vst3_parts(plugin["dev_identifier"])
    ident = f", uid {uid[1]}" if uid else ""
    return f"{plugin['name']} ({plugin['format']}{vendor}{ident}) at {plugin['path']}"


def find_plugin(plugin: str, *, plugins_db: Path | str | None = None) -> PluginRef:
    """The VST3 plugin Live knows as ``plugin``: exact name, then case-insensitive, or its uid."""
    wanted = (plugin or "").strip()
    if not wanted:
        raise PluginConfigError("plugin name is required")
    scan = live_library.read_installed_plugins(plugins_db or live_library.find_plugins_db())
    installed = scan["plugins"]
    uid_text = wanted.lower().split("?", 1)[0].split(":")[-1]
    candidates = [p for p in installed if (_vst3_parts(p["dev_identifier"]) or ("", ""))[1].lower() == uid_text]
    if not candidates:
        candidates = [p for p in installed if p["name"] == wanted]
    if not candidates:
        candidates = [p for p in installed if live_library.normalize(p["name"]) == live_library.normalize(wanted)]
    if not candidates:
        words = live_library.normalize(wanted).split()
        similar = sorted({p["name"] for p in installed
                          if all(w in live_library.normalize(p["name"]) for w in words)},
                         key=live_library.normalize)[:10]
        similar = similar or difflib.get_close_matches(wanted, sorted({p["name"] for p in installed}), n=5)
        hint = f" Similar names: {', '.join(similar)}." if similar else ""
        raise PluginConfigError(f"No plugin named {wanted!r} in Live's last plugin scan.{hint}")
    enabled = [p for p in candidates if p["enabled"]]
    if not enabled:
        raise PluginConfigError(f"{_describe(candidates[0])} is disabled in Live's plugin scan.")
    vst3 = [p for p in enabled if p["format"] == "VST3"]
    if not vst3:
        raise PluginConfigError(
            f"{_describe(enabled[0])} is a VST2 plugin. Only VST3 configurations "
            "(Plug-In Configurations\\VST3s) are supported; use Configure in Live for VST2.")
    if len(vst3) > 1:
        listed = "; ".join(_describe(p) for p in vst3)
        raise PluginConfigError(f"{wanted!r} matches several VST3 plugins: {listed}. Pass the uid instead.")
    chosen = vst3[0]
    kind, uid = _vst3_parts(chosen["dev_identifier"]) or ("", "")
    if not uid:
        raise PluginConfigError(f"Unexpected device id for {chosen['name']}: {chosen['dev_identifier']!r}")
    return PluginRef(name=chosen["name"], vendor=chosen["vendor"], version=chosen["version"],
                     kind_token=kind, uid=uid, dev_identifier=chosen["dev_identifier"],
                     path=chosen["path"], fingerprint=chosen.get("fingerprint") or "")


# ---------------------------------------------------------------------------
# Parameter cache
# ---------------------------------------------------------------------------

def cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / "AppData" / "Local"
    return root / "ableton-mcp-jj" / "cache" / "plugin-params"


def _module_stat(path: str) -> dict[str, int] | None:
    """Size and mtime of the plugin binary (the DLL inside a bundle folder)."""
    target = Path(path)
    try:
        if target.is_dir():
            binaries = sorted((target / "Contents" / "x86_64-win").glob("*.vst3"))
            if not binaries:
                return None
            target = binaries[0]
        stat = target.stat()
    except OSError:
        return None
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def cache_key(ref: PluginRef) -> str:
    """``<fingerprint>-<uid>`` (a module may hold several classes), or a hash of path+mtime."""
    if ref.fingerprint:
        base = re.sub(r"[^0-9A-Za-z]+", "-", ref.fingerprint).strip("-")
    else:
        stat = _module_stat(ref.path) or {}
        base = hashlib.sha1(f"{ref.path}|{stat.get('size')}|{stat.get('mtime_ns')}".encode("utf-8")).hexdigest()[:16]
    return f"{base}-{ref.uid.lower()}"


def _write_atomic(path: Path, data: bytes) -> None:
    """Write via a temporary file in the same folder + ``os.replace`` (never half-written)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _compact_parameter(parameter: dict[str, Any]) -> dict[str, Any]:
    return {"id": int(parameter["id"]), "title": str(parameter.get("title") or ""),
            "short_title": str(parameter.get("short_title") or ""),
            "units": str(parameter.get("units") or ""), "step_count": int(parameter.get("step_count") or 0),
            "flags": int(parameter.get("flags") or 0)}


def load_parameters(ref: PluginRef, *, refresh: bool = False,
                    runner: Callable[..., dict[str, Any]] | None = None,
                    timeout: float = WORKER_TIMEOUT_S) -> tuple[dict[str, Any], dict[str, Any]]:
    """Every parameter of the plugin (cached), plus cache info ``{"hit", "file"}``."""
    path = cache_dir() / f"{cache_key(ref)}.json"
    stat = _module_stat(ref.path)
    identity = {"path": ref.path, "uid": ref.uid.lower(), "fingerprint": ref.fingerprint}
    if not refresh and path.is_file():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if (cached.get("schema") == CACHE_SCHEMA and cached.get("plugin") == identity
                    and cached.get("module_stat") == stat and isinstance(cached.get("parameters"), list)):
                return cached, {"hit": True, "file": str(path)}
        except (OSError, ValueError, AttributeError):
            pass
    result = (runner or run_vst3_worker)(ref.path, cid=ref.uid, name=ref.name, timeout=timeout)
    if str(result.get("uid", "")).lower() != ref.uid.lower():
        raise WorkerError(f"The plugin reported class uid {result.get('uid')}, but Live knows "
                          f"{ref.name} as {ref.uid}; refusing to mix them up.")
    entry = {
        "schema": CACHE_SCHEMA, "plugin": identity, "module_stat": stat,
        "scanned_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "worker_version": result.get("worker_version"), "factory": result.get("factory") or {},
        "class": result.get("class") or {}, "separate_controller": result.get("separate_controller"),
        "parameters": [_compact_parameter(p) for p in result["parameters"]],
    }
    info = {"hit": False, "file": str(path)}
    try:
        _write_atomic(path, json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except OSError as error:
        info["write_error"] = str(error)
    return entry, info


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def exclusion_reason(parameter: dict[str, Any]) -> str | None:
    """Why a parameter cannot be configured in Live, or None when it can."""
    flags = int(parameter.get("flags") or 0)
    if flags & K_IS_BYPASS:
        return "bypass"
    if flags & K_IS_PROGRAM_CHANGE:
        return "program_change"
    if MIDI_HELPER_TITLE.match(parameter.get("title") or ""):
        return "midi_cc"
    if not flags & K_CAN_AUTOMATE or flags & (K_IS_READ_ONLY | K_IS_HIDDEN):
        return "not_automatable"
    return None


def configurable_parameters(parameters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [p for p in parameters if exclusion_reason(p) is None]


def _duplicates(parameters: list[dict[str, Any]]) -> dict[str, list[int]]:
    ids: dict[str, list[int]] = defaultdict(list)
    for parameter in parameters:
        ids[parameter["title"]].append(parameter["id"])
    return {title: sorted(found) for title, found in ids.items() if len(found) > 1}


def _public_parameter(parameter: dict[str, Any], duplicated: set[str]) -> dict[str, Any]:
    item = {"id": parameter["id"], "name": parameter["title"], "units": parameter["units"],
            "steps": parameter["step_count"]}
    if parameter["title"] in duplicated:
        item["duplicate_name"] = True
    reason = exclusion_reason(parameter)
    if reason:
        item["configurable"] = False
        item["excluded"] = reason
    return item


def list_plugin_parameters(plugin: str, include_non_automatable: bool = False, max_items: int = 200, *,
                           plugins_db: Path | str | None = None,
                           runner: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Parameters that can go in the plugin's Configure set (IDs, names, units, steps)."""
    if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= live_library.MAX_ITEMS_LIMIT:
        raise ValueError(f"max_items must be an integer between 1 and {live_library.MAX_ITEMS_LIMIT}")
    ref = find_plugin(plugin, plugins_db=plugins_db)
    scan, cache = load_parameters(ref, runner=runner)
    parameters = scan["parameters"]
    reasons = Counter(exclusion_reason(p) for p in parameters)
    configurable = [p for p in parameters if exclusion_reason(p) is None]
    if include_non_automatable:
        listed = [p for p in parameters if exclusion_reason(p) in (None, "not_automatable")]
    else:
        listed = configurable
    duplicates = _duplicates(listed)
    result: dict[str, Any] = {
        "plugin": ref.summary(),
        "total_parameters": len(parameters),
        "configurable": len(configurable),
        "excluded": {reason: reasons.get(reason, 0)
                     for reason in ("midi_cc", "bypass", "program_change", "not_automatable")},
        "returned": min(len(listed), max_items),
        "truncated": len(listed) > max_items,
        "parameters": [_public_parameter(p, set(duplicates)) for p in listed[:max_items]],
        "duplicate_names": duplicates,
        "cache": cache,
        "notes": ("ids are VST3 ParamIDs (what Default.appc stores), in the plugin's own order. "
                  "Pass ids, or names that are unique, to configure_plugin."),
    }
    if not configurable:
        result["warning"] = ("This plugin exposes no automatable parameter to hosts, so there is "
                             "nothing to configure.")
    return result


# ---------------------------------------------------------------------------
# Default.appc
# ---------------------------------------------------------------------------

def user_library_root() -> Path:
    """The User Library Live uses (from Library.cfg, newest Live first; then the default)."""
    remote_dirs = discover_user_library_remote_script_dirs()
    if not remote_dirs:
        raise PluginConfigError(
            "No Ableton User Library found (expected %USERPROFILE%\\Documents\\Ableton\\User Library "
            "or the location in Live's Library.cfg).")
    return remote_dirs[0].parent


def _check_folder_name(value: str, what: str) -> str:
    if (not value or value in (".", "..") or value != value.strip() or value.endswith(".")
            or _UNSAFE_FOLDER_CHARS.search(value)):
        raise PluginConfigError(
            f"The {what} {value!r} cannot be used as a folder name as is, and how Live would "
            "rename it is unknown; refusing to guess.")
    return value


def _configurations_dir(root: Path) -> Path:
    return root.joinpath(*APPC_SUBDIR)


def inferred_appc_path(ref: PluginRef, root: Path) -> Path:
    vendor = _check_folder_name(ref.vendor, "vendor name")
    name = _check_folder_name(ref.name, "plugin name")
    return _configurations_dir(root) / vendor / name / APPC_FILE


def device_id(ref: PluginRef) -> str:
    return f"device:vst3:{ref.kind_token}:{ref.uid}?n={quote(ref.name, safe=_DEVICE_NAME_SAFE)}"


def _uid_of_device_id(value: Any) -> str:
    parts = _vst3_parts(str(value or ""))
    return parts[1].lower() if parts else ""


def read_appc(path: Path) -> dict[str, Any]:
    """Parse a ``Default.appc``; parameters come back in slot order (column, then row)."""
    raw = path.read_bytes()
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as error:
        raise PluginConfigError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(doc, dict) or doc.get("id") != APPC_ID or not isinstance(doc.get("groups"), list):
        raise PluginConfigError(f"{path} is not a Live plugin configuration ({APPC_ID})")
    entries = []
    for group in doc["groups"]:
        for parameter in (group.get("parameters") if isinstance(group, dict) else None) or []:
            try:
                entries.append({"id": int(parameter["id"]), "name": str(parameter.get("name", "")),
                                "x_slot": int(parameter.get("x-slot", 0)),
                                "y_slot": int(parameter.get("y-slot", 0))})
            except (KeyError, TypeError, ValueError) as error:
                raise PluginConfigError(f"{path} has an unreadable parameter entry: {parameter!r}") from error
    entries.sort(key=lambda e: (e["x_slot"], e["y_slot"]))
    return {"device_id": doc.get("device-id"), "mpe_enabled": doc.get("mpe-enabled"),
            "mpe_settings": doc.get("mpe-settings"), "group_count": len(doc["groups"]),
            "parameters": entries, "raw": raw}


def _existing_for_uid(root: Path, uid: str) -> list[Path]:
    """Every ``Default.appc`` under ``VST3s`` whose device-id has this class uid."""
    found = []
    folder = _configurations_dir(root)
    if folder.is_dir():
        for candidate in sorted(folder.glob(f"*/*/{APPC_FILE}")):
            try:
                doc = json.loads(candidate.read_bytes().decode("utf-8-sig"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if isinstance(doc, dict) and _uid_of_device_id(doc.get("device-id")) == uid.lower():
                found.append(candidate)
    return found


def locate_appc(ref: PluginRef, root: Path) -> tuple[Path, str, list[str]]:
    """Where the plugin's ``Default.appc`` lives (or would), how that was decided, warnings."""
    existing = _existing_for_uid(root, ref.uid)
    try:
        inferred = inferred_appc_path(ref, root)
    except PluginConfigError:
        if len(existing) != 1:
            raise
        inferred = None
    warnings = []
    if inferred is not None and inferred in existing:
        return inferred, "verified: Live already keeps this plugin's Default.appc here", warnings
    if len(existing) == 1:
        return existing[0], ("found: an existing Default.appc with this plugin's uid, in another "
                             "folder than the inferred rule gives"), warnings
    if existing:
        warnings.append("Several Default.appc files carry this plugin's uid: "
                        + ", ".join(str(p) for p in existing))
    rule = ("inferred: <User Library>\\Defaults\\Plug-In Configurations\\VST3s\\<vendor from Live's "
            "database>\\<plugin name>\\Default.appc (matches Live's own files for Arturia; not yet "
            "confirmed for other vendors)")
    return inferred, rule, warnings


def _current(path: Path, ref: PluginRef) -> tuple[dict[str, Any] | None, list[str]]:
    if not path.is_file():
        return None, []
    try:
        current = read_appc(path)
    except (OSError, PluginConfigError) as error:
        return None, [f"The existing file could not be read and will only be kept as backup: {error}"]
    warnings = []
    if _uid_of_device_id(current["device_id"]) != ref.uid.lower():
        warnings.append(f"The existing file's device-id ({current['device_id']}) is not this plugin's uid.")
    if current["group_count"] > 1:
        warnings.append("The existing file has several groups; the new one has a single 'Default' group.")
    return current, warnings


def _slot_view(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"slot": n, "id": e["id"], "name": e["name"], "x_slot": e["x_slot"], "y_slot": e["y_slot"]}
            for n, e in enumerate(entries)]


def get_plugin_configuration(plugin: str, *, target_root: Path | str | None = None,
                             plugins_db: Path | str | None = None) -> dict[str, Any]:
    """The plugin's current ``Default.appc`` (Configure set), in slot order. Never loads the plugin."""
    ref = find_plugin(plugin, plugins_db=plugins_db)
    root = Path(target_root) if target_root else user_library_root()
    path, rule, warnings = locate_appc(ref, root)
    current, more = _current(path, ref)
    warnings += more
    result: dict[str, Any] = {"plugin": ref.summary(), "path": str(path), "folder_rule": rule,
                              "exists": path.is_file()}
    if current is not None:
        result.update({
            "device_id": current["device_id"],
            "device_id_matches": _uid_of_device_id(current["device_id"]) == ref.uid.lower(),
            "mpe_enabled": current["mpe_enabled"],
            "parameter_count": len(current["parameters"]),
            "parameters": _slot_view(current["parameters"]),
        })
    elif result["exists"] is False:
        result["parameter_count"] = 0
        result["parameters"] = []
        result["note"] = "No configuration yet: Live shows no configured knobs for new instances."
    if warnings:
        result["warnings"] = warnings
    return result


def build_appc(ref: PluginRef, entries: list[tuple[int, str]], *, mpe_enabled: bool = False,
               mpe_settings: dict[str, Any] | None = None) -> bytes:
    """The ``Default.appc`` bytes Live itself writes for these (id, title) pairs, in order."""
    doc = {
        "id": APPC_ID,
        "version": "1.0",
        "device-id": device_id(ref),
        "mpe-enabled": bool(mpe_enabled),
        "mpe-settings": dict(mpe_settings) if mpe_settings else dict(DEFAULT_MPE_SETTINGS),
        "groups": [{"name": "Default", "parameters": [
            {"name": title, "id": int(param_id), "x-slot": n // SLOTS_PER_COLUMN,
             "y-slot": n % SLOTS_PER_COLUMN}
            for n, (param_id, title) in enumerate(entries)]}],
    }
    return json.dumps(doc, indent=4, ensure_ascii=False).encode("utf-8")


def _resolve_requested(requested: Any, parameters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map ids / names to configurable parameters; every problem is reported at once."""
    if not isinstance(requested, (list, tuple)) or not requested:
        raise PluginConfigError("parameters must be a non-empty list of parameter ids (int) or names (str)")
    if len(requested) > MAX_CONFIGURED:
        raise PluginConfigError(f"Live shows at most {MAX_CONFIGURED} configured parameters "
                                f"({len(requested)} given)")
    configurable = configurable_parameters(parameters)
    by_id = {p["id"]: p for p in configurable}
    all_by_id = {p["id"]: p for p in parameters}
    by_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_norm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for parameter in configurable:
        by_title[parameter["title"]].append(parameter)
        by_norm[live_library.normalize(parameter["title"])].append(parameter)
    errors, chosen = [], []
    for item in requested:
        if isinstance(item, bool) or not isinstance(item, (int, str)):
            errors.append(f"{item!r}: use an integer id or a name")
            continue
        if isinstance(item, str):
            matches = by_title.get(item) or by_norm.get(live_library.normalize(item)) or []
            if len(matches) > 1:
                errors.append(f"{item!r} is ambiguous: ids {', '.join(str(i) for i in sorted(p['id'] for p in matches))}; "
                              "pass the id")
                continue
            if matches:
                chosen.append(matches[0])
                continue
            if not item.strip().isdigit():
                close = difflib.get_close_matches(item, sorted(by_title), n=5, cutoff=0.6)
                hint = f" (did you mean: {', '.join(close)}?)" if close else ""
                errors.append(f"{item!r}: no configurable parameter with this name{hint}")
                continue
            item = int(item.strip())
        if item in by_id:
            chosen.append(by_id[item])
        elif item in all_by_id:
            reason = exclusion_reason(all_by_id[item])
            errors.append(f"id {item} ({all_by_id[item]['title']!r}) cannot be configured: {reason}")
        else:
            errors.append(f"id {item} does not exist in this plugin")
    seen: dict[int, int] = Counter(p["id"] for p in chosen)
    repeated = [str(i) for i, n in seen.items() if n > 1]
    if repeated:
        errors.append(f"repeated parameters: id {', '.join(repeated)}")
    if errors:
        raise PluginConfigError("Nothing written. " + "; ".join(errors))
    return chosen


def _diff(current: dict[str, Any] | None, new: list[dict[str, Any]]) -> dict[str, Any]:
    before = [(e["id"], e["name"]) for e in (current or {}).get("parameters", [])]
    after = [(p["id"], p["title"]) for p in new]
    before_ids, after_ids = [i for i, _ in before], [i for i, _ in after]
    added = [{"id": i, "name": n} for i, n in after if i not in before_ids]
    removed = [{"id": i, "name": n} for i, n in before if i not in after_ids]
    kept_before = [i for i in before_ids if i in after_ids]
    kept_after = [i for i in after_ids if i in before_ids]
    return {"added": added, "removed": removed, "order_changed": kept_before != kept_after,
            "empty": not added and not removed and kept_before == kept_after}


def configure_plugin(plugin: str, parameters: list[int | str], dry_run: bool = True, *,
                     target_root: Path | str | None = None, plugins_db: Path | str | None = None,
                     runner: Callable[..., dict[str, Any]] | None = None,
                     now: datetime.datetime | None = None) -> dict[str, Any]:
    """Write (or, by default, only preview) the plugin's ``Default.appc`` with these parameters.

    ``parameters`` are VST3 ParamIDs (int) or unique parameter names (str), in slot
    order (4 per column). The previous file is kept as ``Default.appc.bak-YYYYMMDD-HHMMSS``
    (never overwriting an earlier backup) and the new one is written atomically.
    ``target_root`` replaces the User Library root (tests/validation).
    """
    ref = find_plugin(plugin, plugins_db=plugins_db)
    if ref.kind_token not in SUPPORTED_KINDS:
        raise PluginConfigError(f"{ref.name} is a '{ref.kind_token}' VST3 device; only instruments and "
                                "audio effects are supported")
    root = Path(target_root) if target_root else user_library_root()
    path, rule, warnings = locate_appc(ref, root)
    scan, cache = load_parameters(ref, runner=runner)
    chosen = _resolve_requested(parameters, scan["parameters"])
    class_name = (scan.get("class") or {}).get("name")
    if class_name and class_name != ref.name:
        warnings.append(f"The plugin calls itself {class_name!r}; Live's database name {ref.name!r} is used.")

    current, more = _current(path, ref)
    warnings += more
    mpe_enabled = current["mpe_enabled"] if current and isinstance(current["mpe_enabled"], bool) else False
    mpe_settings = current["mpe_settings"] if current and isinstance(current["mpe_settings"], dict) else None
    content = build_appc(ref, [(p["id"], p["title"]) for p in chosen],
                         mpe_enabled=mpe_enabled, mpe_settings=mpe_settings)
    existed = path.is_file()
    identical = existed and path.read_bytes() == content
    diff = _diff(current, chosen)
    duplicates = _duplicates(configurable_parameters(scan["parameters"]))
    for title in dict.fromkeys(p["title"] for p in chosen if p["title"] in duplicates):
        warnings.append(f"{title!r} is the name of ids {', '.join(map(str, duplicates[title]))}; "
                        "Live shows them with the same label.")

    backup = None
    if identical:
        status = "unchanged"
    elif dry_run:
        status = "would-update" if existed else "would-create"
        if existed:
            backup = backup_path_for(path, now)
    else:
        if existed:
            backup = backup_path_for(path, now)
            with open(backup, "xb") as stream:  # "x": never replaces an earlier backup
                stream.write(path.read_bytes())
            shutil.copystat(path, backup)
        _write_atomic(path, content)
        if path.read_bytes() != content:
            raise OSError(f"verification failed: {path} does not hold the new configuration")
        status = "updated" if existed else "created"

    result: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "status": status,
        "plugin": ref.summary(),
        "path": str(path),
        "folder_rule": rule,
        "backup": str(backup) if backup else None,
        "diff": diff,
        "parameter_count": len(chosen),
        "parameters": [{"slot": n, "id": p["id"], "name": p["title"],
                        "x_slot": n // SLOTS_PER_COLUMN, "y_slot": n % SLOTS_PER_COLUMN}
                       for n, p in enumerate(chosen)],
        "cache": cache,
        "note": NEW_INSTANCES_NOTE,
    }
    if dry_run and not identical:
        result["next_step"] = "Nothing written. Call again with dry_run=false to write this file."
    if warnings:
        result["warnings"] = warnings
    return result
