"""Isolated VST3 parameter lister: run ONLY as a child process, never imported by the server.

Usage (what ``plugin_config.run_vst3_worker`` runs)::

    <python> -I vst3_worker.py <plugin.vst3 file or bundle> [--cid <class uid>] [--name <class name>]

It loads the plugin's DLL, asks its factory for the classes and, for one
"Audio Module Class", instantiates the component and its edit controller to read
every parameter (``IEditController.getParameterInfo``). It prints exactly one line
to stdout::

    VST3_WORKER_JSON:{"ok": true, "uid": ..., "classes": [...], "parameters": [...], ...}

(``{"ok": false, "error": ...}`` on failure) and then kills its own process with
``TerminateProcess``. Unloading plugins is not safe: some hang for minutes in
``DLL_PROCESS_DETACH`` (Augmented STRINGS took 90 s), so the DLL is never unloaded
and ``os._exit`` is not used either.

Why a separate process: plugin code is untrusted and fragile (it can crash, open
dialogs, hang or write to stdout). The MCP server talks to its client over stdio,
so a plugin loaded in-process could corrupt the protocol or take the server down.
The parent runs this with ``-I`` (isolated mode: no user site-packages, no
PYTHONPATH, script folder not on ``sys.path``), pipes stdout/stderr, enforces a
timeout and kills the process tree when it expires.

Only the standard library is used. Everything is read straight from the VST3 ABI
(COM-like vtables, Windows ``COM_COMPATIBLE`` GUID layout) with ``ctypes``:

* ``GetPluginFactory`` -> ``IPluginFactory`` (+ ``IPluginFactory2.getClassInfo2``
  for sub-categories/vendor/version) -> class UID, name, category;
* ``createInstance(IComponent)`` -> ``initialize(host)``; the edit controller is the
  component itself (single component) or a second class (``getControllerClassId``),
  which is initialized and connected through ``IConnectionPoint`` (JUCE-based
  plugins only publish their parameters after that);
* ``IEditController.getParameterCount`` / ``getParameterInfo`` -> the real VST3
  ParamID (``pedalboard`` only gives an index, which differs from the ID), title,
  short title, units, step count, default, unit id and flags.

Proven against Live's own ``Default.appc`` files in the spike (``spikes/appc``).
Windows only.
"""
import ctypes
import json
import os
import sys
import time
import uuid
from ctypes import (CFUNCTYPE, POINTER, Structure, byref, c_char, c_char_p, c_double, c_int32,
                    c_uint32, c_void_p, c_wchar)

OUTPUT_PREFIX = "VST3_WORKER_JSON:"
WORKER_VERSION = 1

# --------------------------------------------------------------------------- ABI types
tresult = c_int32
kResultOk = 0
kNoInterface = -2147467262   # 0x80004002
kNotImplemented = -2147467263  # 0x80004001

AUDIO_MODULE_CLASS = "Audio Module Class"


def inline_uid(l1, l2, l3, l4):
    """``INLINE_UID`` with ``COM_COMPATIBLE`` (Windows): the in-memory GUID layout."""
    return (l1.to_bytes(4, "little") + (l2 >> 16).to_bytes(2, "little")
            + (l2 & 0xFFFF).to_bytes(2, "little") + l3.to_bytes(4, "big")
            + l4.to_bytes(4, "big"))


IID_FUnknown = inline_uid(0x00000000, 0x00000000, 0xC0000000, 0x00000046)
IID_IPluginFactory2 = inline_uid(0x0007B650, 0xF24B4C0B, 0xA464EDB9, 0xF00B2ABB)
IID_IComponent = inline_uid(0xE831FF31, 0xF2D54301, 0x928EBBEE, 0x25697802)
IID_IEditController = inline_uid(0xDCD7BBE3, 0x7742448D, 0xA874AACC, 0x979C759E)
IID_IHostApplication = inline_uid(0x58E595CC, 0xDB2D4969, 0x8B6AAF8C, 0x36A664E5)
IID_IConnectionPoint = inline_uid(0x70A4156F, 0x6E6E4026, 0x989148BF, 0xAA60D8D1)

# vtable slots (FUnknown takes 0..2)
_QUERY, _RELEASE = 0, 2
_FACTORY_GET_INFO, _FACTORY_COUNT, _FACTORY_CLASS_INFO, _FACTORY_CREATE = 3, 4, 5, 6
_FACTORY2_CLASS_INFO2 = 7
_PLUGINBASE_INITIALIZE = 3
_COMPONENT_GET_CONTROLLER_CID = 5
_CONNECTION_CONNECT = 3
_CONTROLLER_PARAM_COUNT, _CONTROLLER_PARAM_INFO = 8, 9


class PFactoryInfo(Structure):
    _fields_ = [("vendor", c_char * 64), ("url", c_char * 256),
                ("email", c_char * 128), ("flags", c_int32)]


class PClassInfo(Structure):
    _fields_ = [("cid", c_char * 16), ("cardinality", c_int32),
                ("category", c_char * 32), ("name", c_char * 64)]


class PClassInfo2(Structure):
    _fields_ = [("cid", c_char * 16), ("cardinality", c_int32),
                ("category", c_char * 32), ("name", c_char * 64),
                ("classFlags", c_uint32), ("subCategories", c_char * 128),
                ("vendor", c_char * 64), ("version", c_char * 64),
                ("sdkVersion", c_char * 64)]


class ParameterInfo(Structure):
    # String128 is char16 (UTF-16); c_wchar is 2 bytes on Windows.
    _fields_ = [("id", c_uint32), ("title", c_wchar * 128),
                ("shortTitle", c_wchar * 128), ("units", c_wchar * 128),
                ("stepCount", c_int32), ("defaultNormalizedValue", c_double),
                ("unitId", c_int32), ("flags", c_int32)]


def vfunc(obj, index, restype, *argtypes):
    """Bound call to vtable slot ``index`` of a COM-like object (raw pointer)."""
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    fn = CFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])
    return lambda *args: fn(obj, *args)


def query(obj, iid):
    out = c_void_p()
    result = vfunc(obj, _QUERY, tresult, c_char_p, POINTER(c_void_p))(iid, byref(out))
    return out.value if result == kResultOk and out.value else None


def guid_text(raw16):
    """Logical GUID text (Data1-Data2-Data3-Data4), as in Live's device ids."""
    return str(uuid.UUID(bytes_le=bytes(raw16)))


def _text(raw):
    return raw.decode("utf-8", errors="replace")


# ------------------------------------------------- IHostApplication (Python object)
_QI_T = CFUNCTYPE(tresult, c_void_p, c_void_p, POINTER(c_void_p))
_REF_T = CFUNCTYPE(c_uint32, c_void_p)
_GETNAME_T = CFUNCTYPE(tresult, c_void_p, POINTER(c_wchar * 128))
_CREATE_T = CFUNCTYPE(tresult, c_void_p, c_void_p, c_void_p, POINTER(c_void_p))


class _HostVtbl(Structure):
    _fields_ = [("qi", _QI_T), ("addRef", _REF_T), ("release", _REF_T),
                ("getName", _GETNAME_T), ("createInstance", _CREATE_T)]


class _HostObj(Structure):
    _fields_ = [("vtbl", POINTER(_HostVtbl))]


def _host_qi(this, iid, obj):
    if ctypes.string_at(iid, 16) in (IID_FUnknown, IID_IHostApplication):
        obj[0] = this
        return kResultOk
    obj[0] = None
    return kNoInterface


def _host_getname(this, buf):
    buf.contents.value = "ableton-mcp-jj parameter scan"
    return kResultOk


def _host_create(this, cid, iid, obj):
    # No host-side objects (IMessage, IAttributeList) are offered; plugins cope.
    obj[0] = None
    return kNotImplemented


_HOST_CALLBACKS = [_QI_T(_host_qi), _REF_T(lambda this: 1), _REF_T(lambda this: 1),
                   _GETNAME_T(_host_getname), _CREATE_T(_host_create)]
_HOST_VTBL = _HostVtbl(*_HOST_CALLBACKS)
_HOST_OBJ = _HostObj(ctypes.pointer(_HOST_VTBL))
HOST = ctypes.addressof(_HOST_OBJ)


# --------------------------------------------------------------------------- scanning
def resolve_binary(path):
    """The DLL inside a ``.vst3`` bundle folder, or ``path`` itself for a single file."""
    if os.path.isdir(path):
        folder = os.path.join(path, "Contents", "x86_64-win")
        base = os.path.splitext(os.path.basename(path))[0]
        candidate = os.path.join(folder, base + ".vst3")
        if os.path.isfile(candidate):
            return candidate
        if os.path.isdir(folder):
            for name in sorted(os.listdir(folder)):
                if name.lower().endswith(".vst3"):
                    return os.path.join(folder, name)
        raise FileNotFoundError("no x86_64-win binary inside the bundle " + path)
    if not os.path.isfile(path):
        raise FileNotFoundError("plugin file not found: " + path)
    return path


def read_classes(factory):
    factory2 = query(factory, IID_IPluginFactory2)
    count = vfunc(factory, _FACTORY_COUNT, c_int32)()
    classes = []
    for index in range(count):
        if factory2:
            info = PClassInfo2()
            vfunc(factory2, _FACTORY2_CLASS_INFO2, tresult, c_int32, POINTER(PClassInfo2))(index, byref(info))
            extra = {"sub_categories": _text(info.subCategories), "vendor": _text(info.vendor),
                     "version": _text(info.version), "sdk_version": _text(info.sdkVersion)}
        else:
            info = PClassInfo()
            vfunc(factory, _FACTORY_CLASS_INFO, tresult, c_int32, POINTER(PClassInfo))(index, byref(info))
            extra = {}
        raw = ctypes.string_at(ctypes.addressof(info), 16)
        entry = {"uid": guid_text(raw), "category": _text(info.category), "name": _text(info.name)}
        entry.update(extra)
        classes.append((entry, raw))
    return classes


def pick_class(classes, cid=None, name=None):
    audio = [(entry, raw) for entry, raw in classes if entry["category"] == AUDIO_MODULE_CLASS]
    if not audio:
        raise LookupError("the plugin factory has no Audio Module Class")
    if cid:
        for entry, raw in audio:
            if entry["uid"].lower() == cid.lower():
                return entry, raw
        raise LookupError("class uid %s not in this plugin (it has: %s)" % (
            cid, ", ".join("%s %s" % (e["name"], e["uid"]) for e, _ in audio)))
    if name:
        for entry, raw in audio:
            if entry["name"] == name:
                return entry, raw
    return audio[0]


def read_parameters(controller):
    count = vfunc(controller, _CONTROLLER_PARAM_COUNT, c_int32)()
    get_info = vfunc(controller, _CONTROLLER_PARAM_INFO, tresult, c_int32, POINTER(ParameterInfo))
    parameters = []
    for index in range(count):
        info = ParameterInfo()
        if get_info(index, byref(info)) != kResultOk:
            continue
        parameters.append({
            "index": index, "id": int(info.id), "title": info.title,
            "short_title": info.shortTitle, "units": info.units,
            "step_count": int(info.stepCount), "default": float(info.defaultNormalizedValue),
            "unit_id": int(info.unitId), "flags": int(info.flags),
        })
    return parameters


def scan(path, cid=None, name=None):
    started = time.time()
    steps = []
    result = {"ok": True, "worker_version": WORKER_VERSION, "path": path, "steps": steps}

    ctypes.windll.ole32.OleInitialize(None)
    binary = resolve_binary(path)
    result["binary"] = binary
    dll = ctypes.WinDLL(binary)
    steps.append("dll loaded")
    init_dll = getattr(dll, "InitDll", None)
    if init_dll is not None:
        init_dll.restype = ctypes.c_bool
        steps.append("InitDll -> %s" % bool(init_dll()))
    get_factory = dll.GetPluginFactory
    get_factory.restype = c_void_p
    factory = get_factory()
    if not factory:
        raise RuntimeError("GetPluginFactory returned NULL")

    factory_info = PFactoryInfo()
    vfunc(factory, _FACTORY_GET_INFO, tresult, POINTER(PFactoryInfo))(byref(factory_info))
    result["factory"] = {"vendor": _text(factory_info.vendor), "url": _text(factory_info.url)}

    classes = read_classes(factory)
    result["classes"] = [entry for entry, _ in classes]
    entry, raw = pick_class(classes, cid, name)
    result["uid"] = entry["uid"]
    result["class"] = entry

    create = vfunc(factory, _FACTORY_CREATE, tresult, c_char_p, c_char_p, POINTER(c_void_p))
    component = c_void_p()
    code = create(raw, IID_IComponent, byref(component))
    if code != kResultOk or not component.value:
        raise RuntimeError("createInstance(IComponent) failed (tresult %d)" % code)
    component = component.value
    code = vfunc(component, _PLUGINBASE_INITIALIZE, tresult, c_void_p)(HOST)
    steps.append("component.initialize -> %d" % code)

    controller = query(component, IID_IEditController)
    result["separate_controller"] = controller is None
    if controller is None:
        controller_cid = ctypes.create_string_buffer(16)
        vfunc(component, _COMPONENT_GET_CONTROLLER_CID, tresult, c_char_p)(controller_cid)
        result["controller_uid"] = guid_text(controller_cid.raw[:16])
        out = c_void_p()
        code = create(controller_cid.raw[:16], IID_IEditController, byref(out))
        if code != kResultOk or not out.value:
            raise RuntimeError("createInstance(IEditController) failed (tresult %d)" % code)
        controller = out.value
        code = vfunc(controller, _PLUGINBASE_INITIALIZE, tresult, c_void_p)(HOST)
        steps.append("controller.initialize -> %d" % code)
        point_a, point_b = query(component, IID_IConnectionPoint), query(controller, IID_IConnectionPoint)
        if point_a and point_b:
            vfunc(point_a, _CONNECTION_CONNECT, tresult, c_void_p)(point_b)
            vfunc(point_b, _CONNECTION_CONNECT, tresult, c_void_p)(point_a)
            steps.append("component <-> controller connected")

    result["parameters"] = read_parameters(controller)
    result["elapsed_s"] = round(time.time() - started, 2)
    return result


# --------------------------------------------------------------------------- process
def _quiet_error_mode():
    """No Windows error boxes (missing DLL, crash): they would hang until the timeout."""
    sem_failcriticalerrors, sem_nogpfaulterrorbox, sem_noopenfileerrorbox = 0x0001, 0x0002, 0x8000
    ctypes.windll.kernel32.SetErrorMode(
        sem_failcriticalerrors | sem_nogpfaulterrorbox | sem_noopenfileerrorbox)


def _emit(payload):
    line = OUTPUT_PREFIX + json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n"
    stream = sys.stdout.buffer
    stream.write(line.encode("ascii"))
    stream.flush()


def _terminate_self(code):
    """Exit without running DLL detach handlers (plugins may hang in them)."""
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = c_void_p
    kernel32.TerminateProcess.argtypes = [c_void_p, c_uint32]
    kernel32.TerminateProcess(kernel32.GetCurrentProcess(), code)


def parse_args(argv):
    if not argv or argv[0].startswith("--"):
        raise SystemExit("usage: vst3_worker.py <plugin.vst3> [--cid UID] [--name NAME]")
    path, options = argv[0], {"cid": None, "name": None}
    rest = argv[1:]
    while rest:
        flag = rest.pop(0)
        if flag not in ("--cid", "--name") or not rest:
            raise SystemExit("unknown or incomplete option: " + flag)
        options[flag[2:]] = rest.pop(0)
    return path, options


def main(argv=None):
    if sys.platform != "win32":
        _emit({"ok": False, "error": "the VST3 worker only runs on Windows"})
        return 2
    path, options = parse_args(sys.argv[1:] if argv is None else argv)
    _quiet_error_mode()
    try:
        payload = scan(path, options["cid"], options["name"])
        code = 0
    except Exception as error:  # report anything the plugin throws at us
        payload = {"ok": False, "worker_version": WORKER_VERSION, "path": path,
                   "error": "%s: %s" % (type(error).__name__, error)}
        code = 1
    _emit(payload)
    _terminate_self(code)
    return code  # not reached on Windows


if __name__ == "__main__":
    sys.exit(main())
