"""Host VST3 minimo em ctypes puro (sem compilar nada): lista classes e parametros.

Le direto da ABI do VST3 SDK:
  GetPluginFactory -> IPluginFactory(2).getClassInfo(2) -> CID/nome/subcategorias
  createInstance(IComponent) -> initialize(host) -> IEditController
  IEditController.getParameterInfo(i) -> ParameterInfo.id (o ParamID real do VST3)

Uso: python vst3_params.py <caminho.vst3 (arquivo ou bundle)> <saida.json> [nome_da_classe]
"""
import ctypes
import json
import os
import sys
import time
import uuid
from ctypes import (CFUNCTYPE, POINTER, Structure, byref, c_char, c_char_p, c_double, c_int32,
                    c_uint32, c_void_p, c_wchar)

# ---------------------------------------------------------------- tipos da ABI
tresult = c_int32
kResultOk = 0
kResultFalse = 1
kNoInterface = -2147467262   # 0x80004002
kNotImplemented = -2147467263  # 0x80004001


def inline_uid(l1, l2, l3, l4):
    """INLINE_UID com COM_COMPATIBLE (Windows): layout de GUID."""
    return (l1.to_bytes(4, "little") + (l2 >> 16).to_bytes(2, "little")
            + (l2 & 0xFFFF).to_bytes(2, "little") + l3.to_bytes(4, "big")
            + l4.to_bytes(4, "big"))


IID_FUnknown = inline_uid(0x00000000, 0x00000000, 0xC0000000, 0x00000046)
IID_IPluginBase = inline_uid(0x22888DDB, 0x156E45AE, 0x8358B348, 0x08190625)
IID_IPluginFactory = inline_uid(0x7A4D811C, 0x52114A1F, 0xAED9D2EE, 0x0B43BF9F)
IID_IPluginFactory2 = inline_uid(0x0007B650, 0xF24B4C0B, 0xA464EDB9, 0xF00B2ABB)
IID_IComponent = inline_uid(0xE831FF31, 0xF2D54301, 0x928EBBEE, 0x25697802)
IID_IEditController = inline_uid(0xDCD7BBE3, 0x7742448D, 0xA874AACC, 0x979C759E)
IID_IHostApplication = inline_uid(0x58E595CC, 0xDB2D4969, 0x8B6AAF8C, 0x36A664E5)
IID_IConnectionPoint = inline_uid(0x70A4156F, 0x6E6E4026, 0x989148BF, 0xAA60D8D1)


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
    _fields_ = [("id", c_uint32), ("title", c_wchar * 128),
                ("shortTitle", c_wchar * 128), ("units", c_wchar * 128),
                ("stepCount", c_int32), ("defaultNormalizedValue", c_double),
                ("unitId", c_int32), ("flags", c_int32)]


assert ctypes.sizeof(ParameterInfo) == 792, ctypes.sizeof(ParameterInfo)
assert ctypes.sizeof(PClassInfo) == 116, ctypes.sizeof(PClassInfo)

FLAG_NAMES = {1: "kCanAutomate", 2: "kIsReadOnly", 4: "kIsWrapAround", 8: "kIsList",
              16: "kIsHidden", 0x8000: "kIsProgramChange", 0x10000: "kIsBypass"}


def vfunc(obj, idx, restype, *argtypes):
    """Metodo idx da vtable de um objeto COM-like (ponteiro cru)."""
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    proto = CFUNCTYPE(restype, c_void_p, *argtypes)
    fn = proto(vtbl[idx])
    return lambda *a: fn(obj, *a)


def query(obj, iid):
    out = c_void_p()
    r = vfunc(obj, 0, tresult, c_char_p, POINTER(c_void_p))(iid, byref(out))
    return out.value if r == kResultOk and out.value else None


def release(obj):
    if obj:
        vfunc(obj, 2, c_uint32)()


# ------------------------------------------------- IHostApplication (objeto Python)
QI_T = CFUNCTYPE(tresult, c_void_p, c_void_p, POINTER(c_void_p))
REF_T = CFUNCTYPE(c_uint32, c_void_p)
GETNAME_T = CFUNCTYPE(tresult, c_void_p, POINTER(c_wchar * 128))
CREATE_T = CFUNCTYPE(tresult, c_void_p, c_void_p, c_void_p, POINTER(c_void_p))


class HostVtbl(Structure):
    _fields_ = [("qi", QI_T), ("addRef", REF_T), ("release", REF_T),
                ("getName", GETNAME_T), ("createInstance", CREATE_T)]


class HostObj(Structure):
    _fields_ = [("vtbl", POINTER(HostVtbl))]


host_log = []


def _qi(this, iid, obj):
    b = ctypes.string_at(iid, 16)
    if b in (IID_FUnknown, IID_IHostApplication):
        obj[0] = this
        return kResultOk
    host_log.append("host.QI " + str(uuid.UUID(bytes_le=b)))
    obj[0] = None
    return kNoInterface


def _addref(this):
    return 1


def _release(this):
    return 1


def _getname(this, buf):
    buf.contents.value = "spike-appc host"
    return kResultOk


def _create(this, cid, iid, obj):
    host_log.append("host.createInstance " + str(uuid.UUID(bytes_le=ctypes.string_at(iid, 16))))
    obj[0] = None
    return kNotImplemented


_cbs = [QI_T(_qi), REF_T(_addref), REF_T(_release), GETNAME_T(_getname), CREATE_T(_create)]
host_vtbl = HostVtbl(*_cbs)
host_obj = HostObj(ctypes.pointer(host_vtbl))
HOST = ctypes.addressof(host_obj)


# ------------------------------------------------------------------- main
def resolve_binary(path):
    if os.path.isdir(path):
        base = os.path.splitext(os.path.basename(path))[0]
        cand = os.path.join(path, "Contents", "x86_64-win", base + ".vst3")
        if os.path.isfile(cand):
            return cand
        for f in os.listdir(os.path.join(path, "Contents", "x86_64-win")):
            if f.lower().endswith(".vst3"):
                return os.path.join(path, "Contents", "x86_64-win", f)
    return path


def cid_str(raw16):
    # Mesmo formato do moduleinfo.json/Live: Data1-Data2-Data3-Data4 (GUID logico)
    return str(uuid.UUID(bytes_le=bytes(raw16)))


def main():
    path, out = sys.argv[1], sys.argv[2]
    want = sys.argv[3] if len(sys.argv) > 3 else None
    res = {"path": path, "steps": []}
    step = res["steps"].append
    t0 = time.time()

    ctypes.windll.ole32.OleInitialize(None)
    binary = resolve_binary(path)
    res["binary"] = binary
    dll = ctypes.WinDLL(binary)
    step("dll loaded %.1fs" % (time.time() - t0))
    try:
        init = dll.InitDll
        init.restype = ctypes.c_bool
        step("InitDll -> %s" % init())
    except AttributeError:
        step("no InitDll")
    gpf = dll.GetPluginFactory
    gpf.restype = c_void_p
    factory = gpf()
    step("factory %s" % bool(factory))

    fi = PFactoryInfo()
    vfunc(factory, 3, tresult, POINTER(PFactoryInfo))(byref(fi))
    res["factory"] = {"vendor": fi.vendor.decode(errors="replace"),
                      "url": fi.url.decode(errors="replace")}
    f2 = query(factory, IID_IPluginFactory2)
    n = vfunc(factory, 4, c_int32)()
    classes = []
    for i in range(n):
        if f2:
            ci = PClassInfo2()
            vfunc(f2, 7, tresult, c_int32, POINTER(PClassInfo2))(i, byref(ci))
            raw = ctypes.string_at(ctypes.addressof(ci), 16)
            classes.append({"cid": cid_str(raw), "category": ci.category.decode(),
                            "name": ci.name.decode(errors="replace"),
                            "subCategories": ci.subCategories.decode(errors="replace"),
                            "vendor": ci.vendor.decode(errors="replace"),
                            "version": ci.version.decode(errors="replace"),
                            "sdkVersion": ci.sdkVersion.decode(errors="replace"),
                            "_raw": raw})
        else:
            ci = PClassInfo()
            vfunc(factory, 5, tresult, c_int32, POINTER(PClassInfo))(i, byref(ci))
            raw = ctypes.string_at(ctypes.addressof(ci), 16)
            classes.append({"cid": cid_str(raw), "category": ci.category.decode(),
                            "name": ci.name.decode(errors="replace"), "_raw": raw})
    res["classes"] = [{k: v for k, v in c.items() if k != "_raw"} for c in classes]
    step("%d classes" % n)

    audio = [c for c in classes if c["category"] == "Audio Module Class"
             and (want is None or c["name"] == want)]
    if not audio:
        raise SystemExit("no Audio Module Class")
    cls = audio[0]
    res["class"] = {k: v for k, v in cls.items() if k != "_raw"}

    create = vfunc(factory, 6, tresult, c_char_p, c_char_p, POINTER(c_void_p))
    comp = c_void_p()
    r = create(cls["_raw"], IID_IComponent, byref(comp))
    step("createInstance(IComponent) r=%d ok=%s" % (r, bool(comp.value)))
    comp = comp.value
    r = vfunc(comp, 3, tresult, c_void_p)(HOST)
    step("component.initialize r=%d %.1fs" % (r, time.time() - t0))

    ctrl = query(comp, IID_IEditController)
    separate = False
    if ctrl:
        step("single-component (component implements IEditController)")
    else:
        ccid = ctypes.create_string_buffer(16)
        r = vfunc(comp, 5, tresult, c_char_p)(ccid)
        res["controller_cid"] = cid_str(ccid.raw[:16])
        cobj = c_void_p()
        r2 = create(ccid.raw[:16], IID_IEditController, byref(cobj))
        ctrl = cobj.value
        separate = True
        step("controller cid r=%d create r=%d ok=%s" % (r, r2, bool(ctrl)))
        r = vfunc(ctrl, 3, tresult, c_void_p)(HOST)
        step("controller.initialize r=%d %.1fs" % (r, time.time() - t0))
        # conecta component <-> controller (JUCE precisa disso para expor os parametros)
        cp1, cp2 = query(comp, IID_IConnectionPoint), query(ctrl, IID_IConnectionPoint)
        if cp1 and cp2:
            ra = vfunc(cp1, 3, tresult, c_void_p)(cp2)
            rb = vfunc(cp2, 3, tresult, c_void_p)(cp1)
            step("connect r=%d/%d" % (ra, rb))
        else:
            step("no IConnectionPoint (%s/%s)" % (bool(cp1), bool(cp2)))

    count = vfunc(ctrl, 8, c_int32)()
    step("getParameterCount=%d %.1fs" % (count, time.time() - t0))
    getinfo = vfunc(ctrl, 9, tresult, c_int32, POINTER(ParameterInfo))
    params = []
    for i in range(count):
        pi = ParameterInfo()
        r = getinfo(i, byref(pi))
        params.append({"index": i, "id": pi.id, "title": pi.title,
                       "shortTitle": pi.shortTitle, "units": pi.units,
                       "stepCount": pi.stepCount, "default": pi.defaultNormalizedValue,
                       "unitId": pi.unitId, "flags": pi.flags,
                       "flagNames": [v for k, v in FLAG_NAMES.items() if pi.flags & k],
                       "r": r})
    res["params"] = params
    res["host_log"] = host_log
    res["elapsed_s"] = round(time.time() - t0, 2)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print("wrote", out, "params:", count, "separate_controller:", separate, flush=True)
    print("\n".join(res["steps"]), flush=True)
    # sem terminate/unload: alguns plugins travam ao descarregar; o processo morre aqui.
    # TerminateProcess pula o DLL_PROCESS_DETACH (os._exit travou no Augmented STRINGS)
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = c_void_p
    k32.TerminateProcess.argtypes = [c_void_p, c_uint32]
    k32.TerminateProcess(k32.GetCurrentProcess(), 0)


if __name__ == "__main__":
    main()
