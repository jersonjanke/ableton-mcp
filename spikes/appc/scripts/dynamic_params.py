"""Teste: o plugin muda a lista de parametros depois de ativo? (ex.: TONEX so mostra Bypass)

Instala um IComponentHandler que registra restartComponent, ativa o componente,
bombeia mensagens do Windows por N segundos e reconta os parametros.

Uso: python dynamic_params.py <caminho.vst3> [segundos]
"""
import ctypes
import os
import sys
import time
from ctypes import CFUNCTYPE, POINTER, Structure, byref, c_double, c_int32, c_uint32, c_void_p
from ctypes import wintypes

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vst3_params as v  # noqa: E402

IID_IComponentHandler = v.inline_uid(0x93A0BEA3, 0x0BD045DB, 0x8E890B0C, 0xC1E46AC6)
events = []

QI_T = CFUNCTYPE(v.tresult, c_void_p, c_void_p, POINTER(c_void_p))
REF_T = CFUNCTYPE(c_uint32, c_void_p)
ED_T = CFUNCTYPE(v.tresult, c_void_p, c_uint32)
PERF_T = CFUNCTYPE(v.tresult, c_void_p, c_uint32, c_double)
RST_T = CFUNCTYPE(v.tresult, c_void_p, c_int32)


class HVtbl(Structure):
    _fields_ = [("qi", QI_T), ("addRef", REF_T), ("release", REF_T), ("beginEdit", ED_T),
                ("performEdit", PERF_T), ("endEdit", ED_T), ("restartComponent", RST_T)]


class HObj(Structure):
    _fields_ = [("vtbl", POINTER(HVtbl))]


def _qi(this, iid, obj):
    b = ctypes.string_at(iid, 16)
    if b in (v.IID_FUnknown, IID_IComponentHandler):
        obj[0] = this
        return 0
    events.append("handler.QI other")
    obj[0] = None
    return v.kNoInterface


cbs = [QI_T(_qi), REF_T(lambda t: 1), REF_T(lambda t: 1), ED_T(lambda t, i: 0),
       PERF_T(lambda t, i, x: 0), ED_T(lambda t, i: 0),
       RST_T(lambda t, f: events.append("restartComponent flags=0x%x" % f) or 0)]
hv = HVtbl(*cbs)
ho = HObj(ctypes.pointer(hv))


def pump(seconds):
    msg = wintypes.MSG()
    u32 = ctypes.windll.user32
    end = time.time() + seconds
    while time.time() < end:
        while u32.PeekMessageW(byref(msg), None, 0, 0, 1):
            u32.TranslateMessage(byref(msg))
            u32.DispatchMessageW(byref(msg))
        time.sleep(0.02)


def list_windows_later(delay):
    """Thread: depois de delay s, lista janelas visiveis deste processo (dialogo?)."""
    import threading

    def run():
        time.sleep(delay)
        u32 = ctypes.windll.user32
        pid = os.getpid()
        found = []
        EnumProc = CFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def cb(h, _):
            p = wintypes.DWORD()
            u32.GetWindowThreadProcessId(h, byref(p))
            if p.value == pid and u32.IsWindowVisible(h):
                buf = ctypes.create_unicode_buffer(256)
                u32.GetWindowTextW(h, buf, 256)
                cls = ctypes.create_unicode_buffer(256)
                u32.GetClassNameW(h, cls, 256)
                found.append((buf.value, cls.value))
            return True
        u32.EnumWindows(EnumProc(cb), 0)
        print("janelas visiveis apos %ss: %r" % (delay, found), flush=True)
    threading.Thread(target=run, daemon=True).start()


list_windows_later(6)
path = sys.argv[1]
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 8
ctypes.windll.ole32.OleInitialize(None)
dll = ctypes.WinDLL(v.resolve_binary(path))
try:
    dll.InitDll()
except AttributeError:
    pass
dll.GetPluginFactory.restype = c_void_p
fac = dll.GetPluginFactory()
f2 = v.query(fac, v.IID_IPluginFactory2)
n = v.vfunc(fac, 4, c_int32)()
cid = None
for i in range(n):
    ci = v.PClassInfo2()
    v.vfunc(f2, 7, v.tresult, c_int32, POINTER(v.PClassInfo2))(i, byref(ci))
    if ci.category == b"Audio Module Class":
        cid = ctypes.string_at(ctypes.addressof(ci), 16)
        break
create = v.vfunc(fac, 6, v.tresult, ctypes.c_char_p, ctypes.c_char_p, POINTER(c_void_p))
o = c_void_p()
create(cid, v.IID_IComponent, byref(o))
comp = o.value
v.vfunc(comp, 3, v.tresult, c_void_p)(v.HOST)
ctrl = v.query(comp, v.IID_IEditController)
if not ctrl:
    cc = ctypes.create_string_buffer(16)
    v.vfunc(comp, 5, v.tresult, ctypes.c_char_p)(cc)
    o2 = c_void_p()
    create(cc.raw[:16], v.IID_IEditController, byref(o2))
    ctrl = o2.value
    v.vfunc(ctrl, 3, v.tresult, c_void_p)(v.HOST)
    a, b = v.query(comp, v.IID_IConnectionPoint), v.query(ctrl, v.IID_IConnectionPoint)
    v.vfunc(a, 3, v.tresult, c_void_p)(b)
    v.vfunc(b, 3, v.tresult, c_void_p)(a)
r = v.vfunc(ctrl, 16, v.tresult, c_void_p)(ctypes.addressof(ho))
count = v.vfunc(ctrl, 8, c_int32)
print("setComponentHandler r=%d, count antes=%d" % (r, count()), flush=True)
pump(2)
print("apos 2s de mensagens: count=%d" % count(), flush=True)
r = v.vfunc(comp, 11, v.tresult, ctypes.c_uint8)(1)
print("setActive(1) r=%d" % r, flush=True)
pump(secs)
print("apos %.0fs ativo: count=%d" % (secs, count()), flush=True)
print("eventos:", events, flush=True)
print("host_log:", v.host_log, flush=True)
k32 = ctypes.windll.kernel32
k32.GetCurrentProcess.restype = c_void_p
k32.TerminateProcess.argtypes = [c_void_p, c_uint32]
k32.TerminateProcess(k32.GetCurrentProcess(), 0)
