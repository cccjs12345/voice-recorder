# -*- coding: utf-8 -*-
"""微信语音录音机 —— 进程回环（WASAPI process loopback）版

只抓微信进程（Weixin.exe 及其子进程）放出来的声音，你在微信里点一条语音，
它就存成一个 wav。系统里的 BGM、提示音、其它软件的声音都不会混进来。

依赖：Windows 10 2004+ / Python 3.9+ / numpy
可选：imageio-ffmpeg（用于 --mp3 导出）
"""
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import wave
from collections import deque
from datetime import datetime

import numpy as np

DEFAULT_PROC = "Weixin.exe"

# 「进程」下拉框里的固定可选项：显示成「exe · 中文名」，内部只认 exe 那一段
PRESETS = [
    ("Weixin.exe", "微信"),
    ("WeChat.exe", "微信 3.x"),
    ("WeChatAppEx.exe", "微信小视频号"),
    ("msedge.exe", "Edge 浏览器"),
    ("chrome.exe", "Chrome 浏览器"),
    ("QQ.exe", "QQ"),
    ("cloudmusic.exe", "网易云音乐"),
    ("PotPlayerMini64.exe", "PotPlayer"),
]


def preset_label(exe):
    """exe 名 -> 下拉框里显示的文本（认不出就原样返回）。"""
    for e, n in PRESETS:
        if e.lower() == (exe or "").strip().lower():
            return f"{e} · {n}"
    return (exe or "").strip()


def parse_proc(text):
    """下拉框文本 / 进程名 / PID -> 干净的进程名或 PID。"""
    t = (text or "").strip()
    if " · " in t:
        t = t.split(" · ")[0].strip()
    elif "·" in t:
        t = t.split("·")[0].strip()
    return t

# 打包成 --windowed 后自身无控制台，启动控制台子进程会弹黑框，必须显式隐藏
CREATE_NO_WINDOW = 0x08000000


def app_dir():
    """打包成 exe 后 __file__ 指向临时解包目录，配置和输出必须放在 exe 旁边。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def load_config():
    cfg = {"proc": DEFAULT_PROC, "mp3": False}
    try:
        with open(os.path.join(app_dir(), "config.json"), "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        with open(os.path.join(app_dir(), "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

CAPTURE_RATE = 48000
CAPTURE_CH = 2
CAPTURE_BITS = 16
OUT_RATE = 24000
BLOCK_SEC = 0.1
PRE_ROLL = 0.4
TAIL_SILENCE = 0.9
MIN_CLIP = 0.3
# 关掉自动切条后单条最长时长（秒）；到点先落盘一段，避免内存无限涨
MAX_CLIP_SEC = float(os.environ.get("VOICE_MAX_CLIP", "600"))
BLOCK = int(CAPTURE_RATE * BLOCK_SEC)

# ---------------------------------------------------------------- COM 基础

HRESULT = ctypes.c_long
DWORD = ctypes.c_ulong
REFERENCE_TIME = ctypes.c_longlong

ole32 = ctypes.WinDLL("ole32")
mmdevapi = ctypes.WinDLL("Mmdevapi")

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
WAVE_FORMAT_PCM = 1
VT_BLOB = 65
AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE = 0


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, s):
        s = s.strip("{}")
        p = s.split("-")
        g = cls()
        g.Data1, g.Data2, g.Data3 = int(p[0], 16), int(p[1], 16), int(p[2], 16)
        for i, b in enumerate(bytes.fromhex(p[3] + p[4])):
            g.Data4[i] = b
        return g


IID_IAudioClient = GUID.parse("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = GUID.parse("C8ADBD64-E71E-48a0-A4DE-185C395CD317")


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", ctypes.c_ushort), ("nChannels", ctypes.c_ushort),
                ("nSamplesPerSec", DWORD), ("nAvgBytesPerSec", DWORD),
                ("nBlockAlign", ctypes.c_ushort),
                ("wBitsPerSample", ctypes.c_ushort), ("cbSize", ctypes.c_ushort)]


class BLOB(ctypes.Structure):
    _fields_ = [("cbSize", DWORD), ("pBlobData", ctypes.POINTER(ctypes.c_ubyte))]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort),
                ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort), ("blob", BLOB)]


class ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [("ActivationType", ctypes.c_int), ("TargetProcessId", DWORD),
                ("ProcessLoopbackMode", ctypes.c_int)]


def vcall(obj, index, restype, *argtypes):
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtbl[index])


def com_release(obj):
    if obj:
        vcall(obj, 2, ctypes.c_ulong)(obj)


@ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(GUID),
                    ctypes.POINTER(ctypes.c_void_p))
def _qi(this, riid, ppv):
    ppv[0] = this
    return 0


@ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
def _addref(this):
    return 2


@ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
def _release(this):
    return 1


_activate_hook = None
_activate_done = None


@ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p)
def _activate_completed(this, op):
    try:
        if _activate_hook:
            _activate_hook(op)
    finally:
        _activate_done.set()
    return 0


class _Vtbl(ctypes.Structure):
    _fields_ = [("QueryInterface", type(_qi)), ("AddRef", type(_addref)),
                ("Release", type(_release)),
                ("ActivateCompleted", type(_activate_completed))]


class _Handler(ctypes.Structure):
    _fields_ = [("vtbl", ctypes.POINTER(_Vtbl))]


_handler = _Handler(ctypes.pointer(_Vtbl(_qi, _addref, _release, _activate_completed)))


# ---------------------------------------------------------------- 进程回环

class ProcessLoopback:
    """抓某个进程（含子进程）的音频。必须在同一个线程里 open/read/close。"""

    def __init__(self, pid):
        self.pid = pid
        self.client = None
        self.cap = None
        self.fmt = WAVEFORMATEX(WAVE_FORMAT_PCM, CAPTURE_CH, CAPTURE_RATE,
                                CAPTURE_RATE * CAPTURE_CH * CAPTURE_BITS // 8,
                                CAPTURE_CH * CAPTURE_BITS // 8, CAPTURE_BITS, 0)

    def open(self):
        global _activate_hook, _activate_done
        ole32.CoInitializeEx(None, 0)

        ctx = {}
        _activate_done = threading.Event()

        def hook(op):
            hr = HRESULT(0)
            iface = ctypes.c_void_p()
            vcall(op, 3, HRESULT, ctypes.POINTER(HRESULT),
                  ctypes.POINTER(ctypes.c_void_p))(op, ctypes.byref(hr), ctypes.byref(iface))
            ctx["hr"], ctx["iface"] = hr.value, iface.value

        _activate_hook = hook

        params = ACTIVATION_PARAMS(AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
                                   self.pid,
                                   PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE)
        pv = PROPVARIANT()
        pv.vt = VT_BLOB
        pv.blob.cbSize = ctypes.sizeof(params)
        pv.blob.pBlobData = ctypes.cast(ctypes.byref(params),
                                        ctypes.POINTER(ctypes.c_ubyte))

        activate = mmdevapi.ActivateAudioInterfaceAsync
        activate.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(GUID),
                             ctypes.POINTER(PROPVARIANT), ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_void_p)]
        activate.restype = HRESULT
        op = ctypes.c_void_p()
        hr = activate("VAD\\Process_Loopback", ctypes.byref(IID_IAudioClient),
                      ctypes.byref(pv), ctypes.cast(ctypes.byref(_handler), ctypes.c_void_p),
                      ctypes.byref(op))
        if hr < 0:
            raise OSError(f"ActivateAudioInterfaceAsync 0x{hr & 0xFFFFFFFF:08X}")
        if not _activate_done.wait(5):
            raise OSError("激活超时")
        if ctx.get("hr", -1) != 0 or not ctx.get("iface"):
            raise OSError(f"激活失败 0x{ctx.get('hr', 0) & 0xFFFFFFFF:08X}")

        self.client = ctx["iface"]
        rc = vcall(self.client, 3, HRESULT, ctypes.c_int, DWORD, REFERENCE_TIME,
                   REFERENCE_TIME, ctypes.POINTER(WAVEFORMATEX), ctypes.c_void_p)(
            self.client, AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK,
            0, 0, ctypes.byref(self.fmt), None)
        if rc < 0:
            raise OSError(f"IAudioClient::Initialize 0x{rc & 0xFFFFFFFF:08X}")

        cap = ctypes.c_void_p()
        rc = vcall(self.client, 14, HRESULT, ctypes.POINTER(GUID),
                   ctypes.POINTER(ctypes.c_void_p))(
            self.client, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(cap))
        if rc < 0 or not cap.value:
            raise OSError(f"GetService(IAudioCaptureClient) 0x{rc & 0xFFFFFFFF:08X}")
        self.cap = cap
        vcall(self.client, 10, HRESULT)(self.client)  # Start
        return self

    def read(self, wait=0.05):
        """返回一段 int16 立体声 PCM（可能为空）。"""
        deadline = time.time() + wait
        out = bytearray()
        while True:
            n = ctypes.c_uint32(0)
            rc = vcall(self.cap, 5, HRESULT, ctypes.POINTER(ctypes.c_uint32))(
                self.cap, ctypes.byref(n))
            if rc < 0:
                return bytes(out)
            if n.value == 0:
                if out or time.time() > deadline:
                    return bytes(out)
                time.sleep(0.005)
                continue
            buf = ctypes.c_void_p()
            nframes = ctypes.c_uint32(0)
            flags = ctypes.c_uint32(0)
            dev = ctypes.c_uint64(0)
            qpc = ctypes.c_uint64(0)
            rc = vcall(self.cap, 3, HRESULT, ctypes.POINTER(ctypes.c_void_p),
                       ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
                       ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64))(
                self.cap, ctypes.byref(buf), ctypes.byref(nframes),
                ctypes.byref(flags), ctypes.byref(dev), ctypes.byref(qpc))
            if rc < 0:
                return bytes(out)
            size = nframes.value * self.fmt.nBlockAlign
            if size:
                if flags.value & 0x2:      # SILENT
                    out += b"\x00" * size
                else:
                    out += ctypes.string_at(buf, size)
            vcall(self.cap, 4, HRESULT, ctypes.c_uint32)(self.cap, nframes.value)

    def close(self):
        try:
            if self.client:
                vcall(self.client, 11, HRESULT)(self.client)   # Stop
        except Exception:
            pass
        com_release(self.cap)
        com_release(self.client)
        self.cap = self.client = None
        try:
            ole32.CoUninitialize()
        except Exception:
            pass


def find_procs(image_name):
    """返回 [{'pid':int,'mem':int(字节)}]，按内存降序。"""
    name = (image_name or DEFAULT_PROC).strip()
    if not name.lower().endswith(".exe"):
        name += ".exe"
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                             capture_output=True, timeout=6,
                             creationflags=CREATE_NO_WINDOW).stdout
    except Exception:
        return []
    text = out.decode("gbk", "ignore") or out.decode("utf-8", "ignore")
    procs = []
    for line in text.splitlines():
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) < 2 or parts[0].lower() != name.lower():
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        mem = 0
        if len(parts) >= 5:
            digits = "".join(ch for ch in parts[4] if ch.isdigit())
            mem = int(digits) * 1024 if digits else 0
        procs.append({"pid": pid, "mem": mem})
    procs.sort(key=lambda d: d["mem"], reverse=True)
    return procs


def pick_target(procs):
    """取主进程（内存最大）。进程树模式会自动带上它的子进程，
    所以不能对每个 Weixin.exe 都挂一个回环，否则同一段声音会被录多份。"""
    return procs[0]["pid"] if procs else None


# ------------------------------------------------- 音频会话枚举 / 目标解析
# 浏览器动辄几十个同名进程（实测 Edge 有 40 个 msedge.exe），靠"内存最大"猜主进程
# 经常猜错——实测真正在播视频的那个 PID 根本不在内存前五名里。直接问系统谁在出声最可靠。

CLSID_MMDeviceEnumerator = GUID.parse("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = GUID.parse("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IAudioSessionManager2 = GUID.parse("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F")
IID_IAudioSessionControl2 = GUID.parse("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D")
IID_IAudioMeterInformation = GUID.parse("C02216F6-8C67-4B5B-9D00-D008E73E0064")
CLSCTX_ALL = 23
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
CS_ACTIVE = 1

# 永远挂着音频会话、但不会是你想录的东西（系统音频引擎 / 显卡容器等）
NOISE_PROCESSES = {"audiodg.exe", "nvcontainer.exe", "svchost.exe", "system",
                   "registry", "msmpeng.exe"}


def exe_name(pid):
    """PID -> 可执行文件名；取不到（进程已退出 / 无权限 / 名字乱码）返回空串。"""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_uint]
        k32.QueryFullProcessImageNameW.restype = ctypes.c_int
        k32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                                   ctypes.c_wchar_p,
                                                   ctypes.POINTER(ctypes.c_uint)]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.c_uint(1024)
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return ""
            name = os.path.basename(buf.value)
            # 加固：个别进程会返回乱码（私有区字符），当作取不到名字
            if not name or any("\ue000" <= ch <= "\uf8ff" or ch == "\ufffd" for ch in name):
                return ""
            return name
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass
    return ""


def list_audio_sessions():
    """枚举所有播放设备上正在出声的音频会话。

    返回 [{'pid': int, 'name': str, 'peak': float}]，按音量降序；
    不含系统提示音（pid 0）和已静音的会话。全程只读，不改变任何设置。
    """
    found = {}
    try:
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitialize(None)
    except Exception:
        return []
    enum = ctypes.c_void_p()
    coll = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(ctypes.byref(CLSID_MMDeviceEnumerator), None,
                                    CLSCTX_ALL, ctypes.byref(IID_IMMDeviceEnumerator),
                                    ctypes.byref(enum))
        if hr < 0:
            return []
        # EnumAudioEndpoints(eRender=0, DEVICE_STATE_ACTIVE=1)
        if vcall(enum, 3, HRESULT, ctypes.c_int, ctypes.c_uint,
                 ctypes.POINTER(ctypes.c_void_p))(enum, 0, 1, ctypes.byref(coll)) < 0:
            return []
        count = ctypes.c_int()
        vcall(coll, 3, HRESULT, ctypes.POINTER(ctypes.c_int))(coll, ctypes.byref(count))
        for i in range(max(0, count.value)):
            dev = ctypes.c_void_p()
            if vcall(coll, 4, HRESULT, ctypes.c_int,
                     ctypes.POINTER(ctypes.c_void_p))(coll, i, ctypes.byref(dev)) < 0:
                continue
            _scan_device(dev, found)
            com_release(dev)
    except Exception:
        pass
    finally:
        com_release(coll)
        com_release(enum)
        try:
            ole32.CoUninitialize()
        except Exception:
            pass
    me = os.getpid()
    # 取不到名字的会话基本都是已退出进程留下的幽灵会话，选了也录不到声音，直接不列
    rows = [v for v in found.values()
            if v["pid"] and v["pid"] != me and v["name"]
            and v["name"].lower() not in NOISE_PROCESSES]
    rows.sort(key=lambda d: (-d["peak"], d["name"].lower()))
    return rows


def _scan_device(dev, found):
    """把一个播放设备上的活动会话记进 found（按 pid 去重，取较大音量）。"""
    mgr = ctypes.c_void_p()
    hr = vcall(dev, 3, HRESULT, ctypes.POINTER(GUID), ctypes.c_uint, ctypes.c_void_p,
               ctypes.POINTER(ctypes.c_void_p))(dev, ctypes.byref(IID_IAudioSessionManager2),
                                                CLSCTX_ALL, None, ctypes.byref(mgr))
    if hr < 0:
        return
    enum2 = ctypes.c_void_p()
    if vcall(mgr, 5, HRESULT, ctypes.POINTER(ctypes.c_void_p))(mgr, ctypes.byref(enum2)) < 0:
        com_release(mgr)
        return
    n = ctypes.c_int()
    vcall(enum2, 3, HRESULT, ctypes.POINTER(ctypes.c_int))(enum2, ctypes.byref(n))
    for i in range(max(0, n.value)):
        ctl = ctypes.c_void_p()
        if vcall(enum2, 4, HRESULT, ctypes.c_int,
                 ctypes.POINTER(ctypes.c_void_p))(enum2, i, ctypes.byref(ctl)) < 0:
            continue
        try:
            state = ctypes.c_int()
            vcall(ctl, 3, HRESULT, ctypes.POINTER(ctypes.c_int))(ctl, ctypes.byref(state))
            if state.value != CS_ACTIVE:
                continue
            ctl2 = ctypes.c_void_p()
            if vcall(ctl, 0, HRESULT, ctypes.POINTER(GUID),
                     ctypes.POINTER(ctypes.c_void_p))(ctl, ctypes.byref(IID_IAudioSessionControl2),
                                                     ctypes.byref(ctl2)) < 0:
                continue
            try:
                pid = ctypes.c_uint(0)
                vcall(ctl2, 14, HRESULT, ctypes.POINTER(ctypes.c_uint))(ctl2, ctypes.byref(pid))
                if not pid.value:
                    continue          # 系统提示音
                syssnd = ctypes.c_int(0)
                if vcall(ctl2, 15, HRESULT, ctypes.POINTER(ctypes.c_int))(ctl2, ctypes.byref(syssnd)) >= 0 and syssnd.value:
                    continue
                peak = 0.0
                meter = ctypes.c_void_p()
                if vcall(ctl, 0, HRESULT, ctypes.POINTER(GUID),
                         ctypes.POINTER(ctypes.c_void_p))(ctl, ctypes.byref(IID_IAudioMeterInformation),
                                                         ctypes.byref(meter)) >= 0:
                    f = ctypes.c_float(0.0)
                    if vcall(meter, 3, HRESULT, ctypes.POINTER(ctypes.c_float))(meter, ctypes.byref(f)) >= 0:
                        peak = float(f.value)
                    com_release(meter)
                old = found.get(pid.value)
                name = (old or {}).get("name") or exe_name(pid.value)
                if old is None or peak > old["peak"]:
                    found[pid.value] = {"pid": pid.value, "name": name, "peak": peak}
            finally:
                com_release(ctl2)
        finally:
            com_release(ctl)
    com_release(enum2)
    com_release(mgr)


def resolve_target(spec):
    """把界面里那一行文本解析成 PID。

    支持写法：进程名（Weixin.exe / msedge.exe）或 PID（13072）。
    名字对应多个进程时，优先挑**正在出声**那个，其次才是内存最大的。
    返回 (pid, 显示名, 错误信息)。
    """
    text = (spec or DEFAULT_PROC).strip()
    if text.isdigit():
        pid = int(text)
        name = exe_name(pid)
        if not name:
            return None, text, f"PID {pid} 不存在或没有权限"
        return pid, f"{name} PID {pid}", None
    procs = find_procs(text)
    if not procs:
        return None, text, f"没找到进程 {text}，请先打开它"
    chosen = None
    if len(procs) > 1:
        active = set(s["pid"] for s in list_audio_sessions())
        for p in procs:
            if p["pid"] in active:
                chosen = p["pid"]
                break
    if chosen is None:
        chosen = pick_target(procs)
    return chosen, f"{exe_name(chosen) or text} PID {chosen}", None


def to_out_rate(mono):
    f = CAPTURE_RATE // OUT_RATE
    if f > 1 and len(mono) >= f:
        mono = mono[: len(mono) // f * f].reshape(-1, f).mean(axis=1)
    return mono


def save_wav(path, mono, rate=OUT_RATE):
    data = np.clip(mono, -1.0, 1.0)
    pcm = (data * 32767.0).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())


def wav_to_mp3(wav_path, mp3_path):
    try:
        import imageio_ffmpeg
    except ImportError:
        return None
    import subprocess as sp
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    r = sp.run([exe, "-y", "-loglevel", "error", "-i", wav_path,
                "-codec:a", "libmp3lame", "-b:a", "128k", mp3_path],
               capture_output=True, creationflags=CREATE_NO_WINDOW)
    return mp3_path if r.returncode == 0 else None


# ---------------------------------------------------------------- 采集引擎

class Engine:
    def __init__(self, out_dir, want_mp3=False, on_clip=None, on_status=None,
                 proc_name=DEFAULT_PROC, auto_split=True,
                 tail_silence=TAIL_SILENCE, max_clip_sec=MAX_CLIP_SEC):
        self.out_dir = out_dir
        self.want_mp3 = want_mp3
        self.auto_split = bool(auto_split)
        self.tail_silence = float(tail_silence)
        self.max_clip_sec = float(max_clip_sec)
        self.on_clip = on_clip or (lambda info: None)
        self.on_status = on_status or (lambda text: None)
        self.proc_name = proc_name
        self.running = False
        self.level = 0.0
        self.count = 0
        self.mode = "进程回环"
        self._lock = threading.Lock()
        self._buffers = {}
        self._workers = []
        self._analyzer = None
        self.target_pid = None

    # -- 生命周期 --
    def start(self):
        if self.running:
            return
        self.running = True
        self._buffers.clear()
        pid, label, err = resolve_target(self.proc_name)
        if err:
            self.on_status(err)
            self.running = False
            return False
        self.target_pid = pid
        t = threading.Thread(target=self._capture_loop, args=(pid,), daemon=True)
        t.start()
        self._workers.append(t)
        self._analyzer = threading.Thread(target=self._analyze_loop, daemon=True)
        self._analyzer.start()
        self.on_status(f"已开始监听 {label}")
        return True

    def stop(self):
        self.running = False
        for t in self._workers:
            t.join(timeout=2)
        self._workers.clear()
        if self._analyzer:
            self._analyzer.join(timeout=2)
            self._analyzer = None
        self.level = 0.0
        self.on_status("已停止")

    # -- 采集线程 --
    def _capture_loop(self, pid):
        cap = ProcessLoopback(pid)
        try:
            cap.open()
        except Exception as e:
            self.on_status(f"进程回环失败（PID {pid}）：{e}")
            self._fallback_warned = True
            return
        while self.running:
            raw = cap.read(0.05)
            if not raw:
                continue
            a = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            mono = a.reshape(-1, CAPTURE_CH).mean(axis=1)
            with self._lock:
                self._buffers.setdefault(pid, deque()).append(mono)
        cap.close()
        with self._lock:
            self._buffers.pop(pid, None)

    def _mix_block(self, want):
        chunk = np.zeros(want, dtype=np.float32)
        with self._lock:
            for pid, dq in self._buffers.items():
                got = []
                need = want
                while dq and need > 0:
                    arr = dq[0]
                    if len(arr) <= need:
                        got.append(arr)
                        need -= len(arr)
                        dq.popleft()
                    else:
                        got.append(arr[:need])
                        dq[0] = arr[need:]
                        need = 0
                if got:
                    v = np.concatenate(got)
                    chunk[: len(v)] += v
        return chunk

    # -- 分析线程：静音切条 --
    def _analyze_loop(self):
        win = deque(maxlen=int(20 / BLOCK_SEC))
        pre = deque(maxlen=int(PRE_ROLL / BLOCK_SEC))
        clip = None
        quiet = 0
        min_n = int(MIN_CLIP / BLOCK_SEC)
        thr = 0.0035
        next_tick = time.time()

        while self.running:
            now = time.time()
            if now < next_tick:
                time.sleep(0.005)
                continue
            next_tick += BLOCK_SEC
            block = self._mix_block(BLOCK)
            if not len(block):
                continue
            rms = float(np.sqrt(np.mean(block * block)))
            self.level = rms

            win.append(rms)
            floor = float(np.percentile(win, 20)) if len(win) >= 10 else rms
            thr = max(0.0035, floor * 3.0)
            # 每轮重算：界面上改「自动切条 / 静音 N 秒」要能立刻生效，不用重开录音
            tail_n = max(1, int(round(self.tail_silence / BLOCK_SEC)))
            max_n = max(1, int(self.max_clip_sec / BLOCK_SEC))

            if clip is None:
                pre.append(block)
                if rms > thr and float(np.max(np.abs(block))) > 0.015:
                    # pre 里已经包含刚 append 的 block，不能再拼一次，
                    # 否则开头 0.1 秒会重复一遍（听起来就是开头的“重音/回声”）
                    clip = list(pre)
                    pre.clear()
                    quiet = 0
            else:
                clip.append(block)
                if rms < thr * 0.65:
                    quiet += 1
                else:
                    quiet = 0
                if self.auto_split and quiet >= tail_n:
                    blocks = clip[:-quiet] if quiet else clip
                    self._finish(blocks, thr, min_n)
                    clip = None
                    quiet = 0
                    pre.clear()
                elif len(clip) >= max_n:
                    # 连续录得太长，先落盘一段，避免占满内存
                    self._finish(clip, thr, min_n)
                    clip = None
                    quiet = 0
                    pre.clear()

        # 线程退出时，正在录的那一段也要存（否则点“停止”会扔掉手上的内容）
        if clip:
            blocks = clip[:-quiet] if (self.auto_split and quiet) else clip
            self._finish(blocks, thr, min_n)

    def _finish(self, blocks, thr, min_n):
        levels = [float(np.sqrt(np.mean(b * b))) for b in blocks]
        gate = max(thr * 0.8, 0.004)
        voiced = [i for i, v in enumerate(levels) if v > gate]
        if voiced:
            a = max(0, voiced[0] - 1)
            b = min(len(blocks), voiced[-1] + 2)
            blocks = blocks[a:b]
        if len(blocks) < min_n:
            return
        mono = to_out_rate(np.concatenate(blocks))
        self.count += 1
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"v{self.count:03d}_{ts}.wav"
        path = os.path.join(self.out_dir, name)
        save_wav(path, mono)
        info = {"no": self.count, "name": name, "path": path,
                "time": datetime.now().strftime("%H:%M:%S"),
                "dur": len(mono) / OUT_RATE}
        if self.want_mp3:
            mp3 = wav_to_mp3(path, path[:-4] + ".mp3")
            if mp3:
                os.remove(path)
                info["path"] = mp3
                info["name"] = os.path.basename(mp3)
        try:
            import winsound
            winsound.Beep(1180, 90)
        except Exception:
            pass
        self.on_clip(info)


# ---------------------------------------------------------------- GUI

def run_gui():
    import tkinter as tk
    from tkinter import ttk, messagebox, simpledialog, filedialog

    here = app_dir()
    out_dir = os.path.join(here, "out")
    os.makedirs(out_dir, exist_ok=True)
    cfg = load_config()

    root = tk.Tk()
    root.title("语音录音机")
    root.geometry("640x480")
    root.minsize(560, 420)
    root.configure(bg="#f5f6f8")

    style = ttk.Style()
    try:
        style.theme_use("vista")
    except Exception:
        pass

    ui_q = queue.Queue()
    state = {"engine": None, "running": False}

    top = tk.Frame(root, bg="#f5f6f8", padx=14, pady=10)
    top.pack(fill="x")

    proc_row = tk.Frame(top, bg="#f5f6f8")
    proc_row.pack(fill="x")
    tk.Label(proc_row, text="进程", bg="#f5f6f8", width=6, anchor="w",
             font=("Microsoft YaHei UI", 10)).pack(side="left")
    proc_var = tk.StringVar(value=preset_label(cfg.get("proc", DEFAULT_PROC)))
    proc_entry = ttk.Combobox(proc_row, textvariable=proc_var, width=24,
                              font=("Consolas", 10), state="normal",
                              values=[preset_label(e) for e, _ in PRESETS])
    proc_entry.pack(side="left")
    btn_detect = tk.Button(proc_row, text="检测正在出声的进程",
                           font=("Microsoft YaHei UI", 9), padx=6,
                           command=lambda: do_detect())
    btn_detect.pack(side="left", padx=(6, 0))
    tk.Label(proc_row, text="  选现成的，或直接填进程名 / PID，回车保存", bg="#f5f6f8",
             fg="#999", font=("Microsoft YaHei UI", 9)).pack(side="left")

    wx_label = tk.Label(top, text="状态      ○ 未连接", bg="#f5f6f8",
                        font=("Microsoft YaHei UI", 10), anchor="w")
    wx_label.pack(fill="x")
    mode_label = tk.Label(top, text="方式      进程回环（只抓目标进程，不混其它声音）", bg="#f5f6f8",
                          font=("Microsoft YaHei UI", 10), anchor="w", fg="#666")
    mode_label.pack(fill="x")

    def commit_proc(_e=None):
        name = parse_proc(proc_var.get()) or DEFAULT_PROC
        proc_var.set(preset_label(name))
        cfg["proc"] = name
        save_config(cfg)
        ui_q.put(("status", f"已切换到 {name}"))

    proc_entry.bind("<Return>", commit_proc)
    proc_entry.bind("<FocusOut>", commit_proc)

    def choose_session(sessions):
        """多个程序在出声时，让用户选一个。"""
        win = tk.Toplevel(root)
        win.title("正在出声的进程")
        win.geometry("440x280")
        win.transient(root)
        tk.Label(win, text="双击选一项（数字是实时音量峰值）", bg="#f5f6f8",
                 font=("Microsoft YaHei UI", 9), fg="#666").pack(fill="x", padx=10, pady=(10, 0))
        box = tk.Frame(win)
        box.pack(fill="both", expand=True, padx=10, pady=8)
        lb = tk.Listbox(box, font=("Consolas", 10), activestyle="none")
        sb = tk.Scrollbar(box, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for s in sessions:
            lb.insert("end", "%-26s PID %-7d %3.0f%%" % (s["name"], s["pid"], s["peak"] * 100))

        def take(_e=None):
            sel = lb.curselection()
            if not sel:
                return
            s = sessions[sel[0]]
            proc_var.set(str(s["pid"]))
            commit_proc()
            ui_q.put(("status", "已选中 %s（PID %d）" % (s["name"], s["pid"])))
            win.destroy()

        lb.bind("<Double-Button-1>", take)
        lb.bind("<Return>", take)
        tk.Button(win, text="就用这个", font=("Microsoft YaHei UI", 10),
                  command=take).pack(pady=(0, 10))

    def do_detect():
        btn_detect.config(state="disabled", text="检测中…")
        try:
            # 采样两次取较大值：视频缓冲的一瞬峰值会是 0，容易误判成"没在出声"
            first = list_audio_sessions()
            time.sleep(0.25)
            second = list_audio_sessions()
            merged = {}
            for s in first + second:
                old = merged.get(s["pid"])
                if old is None or s["peak"] > old["peak"]:
                    merged[s["pid"]] = s
            sessions = sorted(merged.values(), key=lambda d: (-d["peak"], d["name"].lower()))
        except Exception as e:
            btn_detect.config(state="normal", text="检测正在出声的进程")
            messagebox.showerror("检测失败", str(e))
            return
        btn_detect.config(state="normal", text="检测正在出声的进程")
        if not sessions:
            messagebox.showinfo("检测", "现在没有任何程序在放声音。\n先让目标程序放出声（比如点开视频），再点检测。")
            return
        if len(sessions) == 1:
            s = sessions[0]
            proc_var.set(str(s["pid"]))
            commit_proc()
            ui_q.put(("status", "已选中 %s（PID %d），点开始录音" % (s["name"], s["pid"])))
            return
        choose_session(sessions)

    mid = tk.Frame(root, bg="#f5f6f8", padx=14)
    mid.pack(fill="x")
    status_label = tk.Label(mid, text="● 待机", bg="#f5f6f8", fg="#888",
                            font=("Microsoft YaHei UI", 11, "bold"), anchor="w")
    status_label.pack(side="left")
    count_label = tk.Label(mid, text="已录 0 条", bg="#f5f6f8", fg="#666",
                           font=("Microsoft YaHei UI", 10), anchor="e")
    count_label.pack(side="right")

    level_canvas = tk.Canvas(root, height=16, bg="#e6e8ec", highlightthickness=0)
    level_canvas.pack(fill="x", padx=14, pady=(4, 10))
    level_bar = level_canvas.create_rectangle(0, 0, 0, 16, fill="#3fa06b", width=0)

    cols = ("no", "time", "dur", "name")
    tree_frame = tk.Frame(root, bg="#f5f6f8", padx=14)
    tree_frame.pack(fill="both", expand=True)
    tree = ttk.Treeview(tree_frame, columns=cols, show="headings", selectmode="browse")
    for c, t, w, a in (("no", "序", 46, "center"), ("time", "时间", 90, "center"),
                       ("dur", "时长", 70, "center"), ("name", "文件", 340, "w")):
        tree.heading(c, text=t)
        tree.column(c, width=w, anchor=a)
    tree.pack(side="left", fill="both", expand=True)

    ops = tk.Frame(root, bg="#f5f6f8", padx=14, pady=6)
    ops.pack(fill="x")

    def selected():
        sel = tree.selection()
        if not sel:
            messagebox.showinfo("提示", "先在列表里选一条")
            return None
        item = tree.item(sel[0])
        return item["values"], item["tags"][0] if item["tags"] else None

    def act_play():
        r = selected()
        if not r:
            return
        path = r[1]
        if path.lower().endswith(".wav"):
            import winsound
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
        else:
            os.startfile(path)

    def act_rename():
        r = selected()
        if not r:
            return
        vals, path = r
        new = simpledialog.askstring("重命名", "新文件名（不含扩展名）：",
                                     initialvalue=os.path.splitext(os.path.basename(path))[0])
        if not new:
            return
        ext = os.path.splitext(path)[1]
        dst = os.path.join(os.path.dirname(path), new + ext)
        try:
            os.rename(path, dst)
        except Exception as e:
            messagebox.showerror("失败", str(e))
            return
        tree.set(sel_id[0], "name", os.path.basename(dst))
        tree.item(sel_id[0], tags=(dst,), values=(vals[0], dst, vals[2], os.path.basename(dst)))

    def act_delete():
        r = selected()
        if not r:
            return
        vals, path = r
        if not messagebox.askyesno("删除", f"确定删除 {os.path.basename(path)} ?"):
            return
        try:
            os.remove(path)
        except Exception as e:
            messagebox.showerror("失败", str(e))
            return
        tree.delete(tree.selection()[0])

    def act_open():
        r = selected()
        if not r:
            os.startfile(out_dir)
            return
        path = r[1]
        subprocess.Popen(f'explorer /select,"{path}"', creationflags=CREATE_NO_WINDOW)

    sel_id = [None]

    def on_select(_e):
        sel = tree.selection()
        sel_id[0] = sel[0] if sel else None

    tree.bind("<<TreeviewSelect>>", on_select)

    for text, fn in (("▶ 试听", act_play), ("✎ 重命名", act_rename),
                     ("🗑 删除", act_delete), ("📂 打开", act_open)):
        ttk.Button(ops, text=text, command=fn, width=11).pack(side="left", padx=(0, 8))

    bottom = tk.Frame(root, bg="#f5f6f8", padx=14, pady=10)
    bottom.pack(fill="x")

    def refresh_level():
        try:
            eng = state["engine"]
            lvl = eng.level if eng else 0.0
            w = level_canvas.winfo_width()
            frac = min(1.0, lvl / 0.35)
            level_canvas.coords(level_bar, 0, 0, int(w * frac), 16)
            level_canvas.itemconfigure(level_bar,
                                       fill="#d9534f" if frac > 0.9 else "#3fa06b")
        finally:
            root.after(60, refresh_level)

    def poll_queue():
        try:
            while True:
                kind, payload = ui_q.get_nowait()
                if kind == "clip":
                    tree.insert("", "end", values=(f"{payload['no']:03d}", payload["time"],
                                                   f"{payload['dur']:.2f}s",
                                                   payload["name"]),
                                tags=(payload["path"],))
                    count_label.config(text=f"已录 {payload['no']} 条")
                    tree.see(tree.get_children()[-1])
                elif kind == "status":
                    status_label.config(text=payload)
        except queue.Empty:
            pass
        root.after(100, poll_queue)

    def refresh_wechat():
        name = parse_proc(proc_var.get()) or DEFAULT_PROC
        procs = find_procs(name)
        if procs:
            target = pick_target(procs)
            wx_label.config(text=f"状态      ● {name} 已运行  {len(procs)} 个进程，主进程 PID {target}",
                            fg="#2b7a4b")
        else:
            wx_label.config(text=f"状态      ○ 没找到 {name}，请先打开它", fg="#b34a4a")
        root.after(2000, refresh_wechat)

    def do_start():
        if state["running"]:
            return
        name = parse_proc(proc_var.get()) or DEFAULT_PROC
        try:
            sil = float(sil_var.get())
        except ValueError:
            sil = TAIL_SILENCE
        sil = min(30.0, max(0.5, sil))
        sil_var.set(f"{sil:g}")
        cfg["proc"] = name
        cfg["mp3"] = bool(mp3_var.get())
        cfg["auto_split"] = bool(split_var.get())
        cfg["tail_silence"] = sil
        save_config(cfg)
        eng = Engine(out_dir, want_mp3=mp3_var.get(), proc_name=name,
                     auto_split=split_var.get(), tail_silence=sil,
                     on_clip=lambda info: ui_q.put(("clip", info)),
                     on_status=lambda t: ui_q.put(("status", t)))
        if eng.start():
            state["engine"] = eng
            state["running"] = True
            if split_var.get():
                tip = f"● 监听中（静音 {sil:g} 秒自动切条）"
            else:
                tip = "● 监听中（连续录，点■停止才存盘）"
            status_label.config(text=tip, fg="#2b7a4b")
            start_btn.config(state="disabled")
            stop_btn.config(state="normal")
        else:
            ui_q.put(("status", "启动失败"))

    def do_stop():
        if state["engine"]:
            state["engine"].stop()
        state["engine"] = None
        state["running"] = False
        status_label.config(text="● 待机", fg="#888")
        start_btn.config(state="normal")
        stop_btn.config(state="disabled")

    start_btn = ttk.Button(bottom, text="● 开始录音", command=do_start, width=14)
    start_btn.pack(side="left")
    stop_btn = ttk.Button(bottom, text="■ 停止", command=do_stop, width=12, state="disabled")
    stop_btn.pack(side="left", padx=8)
    ttk.Button(bottom, text="打开输出目录", command=lambda: os.startfile(out_dir),
               width=14).pack(side="left")

    mp3_var = tk.BooleanVar(value=bool(cfg.get("mp3", False)))
    split_var = tk.BooleanVar(value=bool(cfg.get("auto_split", True)))
    sil_var = tk.StringVar(value=f"{float(cfg.get('tail_silence', TAIL_SILENCE)):g}")

    opt = tk.Frame(bottom, bg="#f5f6f8")
    opt.pack(side="right")
    ttk.Checkbutton(opt, text="同时导出 MP3", variable=mp3_var).pack(side="left", padx=(10, 0))
    ttk.Checkbutton(opt, text="自动切条", variable=split_var).pack(side="left", padx=(12, 0))
    tk.Label(opt, text="静音", bg="#f5f6f8",
             font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(6, 0))
    sil_entry = tk.Entry(opt, textvariable=sil_var, width=4, justify="center",
                         font=("Consolas", 10))
    sil_entry.pack(side="left")
    tk.Label(opt, text="秒", bg="#f5f6f8",
             font=("Microsoft YaHei UI", 9)).pack(side="left")

    def _sync_sil_state(*_):
        sil_entry.config(state="normal" if split_var.get() else "disabled")

    def _push_opts(*_):
        """勾选/改秒数立刻生效：录音中也能改，不用停下来重开。"""
        try:
            sil = float(sil_var.get())
        except ValueError:
            return
        sil = min(30.0, max(0.5, sil))
        cfg["auto_split"] = bool(split_var.get())
        cfg["tail_silence"] = sil
        save_config(cfg)
        eng = state["engine"]
        if eng is not None:
            eng.auto_split = bool(split_var.get())
            eng.tail_silence = sil
            if split_var.get():
                status_label.config(text=f"● 监听中（静音 {sil:g} 秒自动切条）", fg="#2b7a4b")
            else:
                status_label.config(text="● 监听中（连续录，点■停止才存盘）", fg="#2b7a4b")

    split_var.trace_add("write", _sync_sil_state)
    split_var.trace_add("write", _push_opts)
    sil_var.trace_add("write", _push_opts)
    _sync_sil_state()

    def on_close():
        try:
            if state["engine"]:
                state["engine"].stop()
        finally:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

    refresh_level()
    poll_queue()
    refresh_wechat()
    root.mainloop()


if __name__ == "__main__":
    if "--probe" in sys.argv:
        # 打包后自检：只验依赖和进程识别，不开窗口、不发声
        import tkinter  # noqa: F401
        rep = os.path.join(app_dir(), "probe_report.txt")
        lines = [f"frozen={getattr(sys, 'frozen', False)}",
                 f"app_dir={app_dir()}",
                 f"python={sys.version.split()[0]}"]
        try:
            import numpy
            lines.append(f"numpy={numpy.__version__}")
            import imageio_ffmpeg
            lines.append(f"ffmpeg={imageio_ffmpeg.get_ffmpeg_exe()}")
        except Exception as e:
            lines.append(f"dep_error={e!r}")
        procs = find_procs(DEFAULT_PROC)
        lines.append(f"procs={[(d['pid'], d['mem'] // 1048576) for d in procs]}")
        try:
            sess = list_audio_sessions()
            lines.append("sessions=" + str([(s['name'], s['pid'], round(s['peak'], 3)) for s in sess]))
        except Exception as e:
            lines.append(f"session_error={e!r}")
        try:
            pid, label, err = resolve_target(DEFAULT_PROC)
            lines.append(f"resolve={label} err={err}")
        except Exception as e:
            lines.append(f"resolve_error={e!r}")
        lines.append(f"caps=48000/{CAPTURE_CH}ch int16 -> 24000 mono")
        with open(rep, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        sys.exit(0)

    for i, a in enumerate(sys.argv):
        if a in ("--proc", "-p") and i + 1 < len(sys.argv):
            c = load_config()
            c["proc"] = sys.argv[i + 1]
            save_config(c)
    run_gui()
