# -*- coding: utf-8 -*-
"""
微信语音"播放即录"采集器  (Windows / WASAPI loopback)

原理：录系统输出（声卡回环），不碰微信数据库、不读内存、不装驱动。
你每播放一条语音，脚本自动检测到声音、录下来、按静音切成一条 wav。

用法：
    python voice_capture.py                # 录默认扬声器
    python voice_capture.py --list         # 列出可录音的设备
    python voice_capture.py --device 4     # 指定设备序号
    python voice_capture.py --selftest     # 自检：播 1kHz 测试音，确认不跑调
    python voice_capture.py --out D:/xxx   # 指定输出目录

停止：Ctrl+C

【重要】本机声卡坑：原道/Senary Audio 端点一旦按 48000 Hz 走流，录回来的音高会
整体低一个八度（实测 1000Hz → 500Hz，时长正常，像被 voice changer 拉低）。
24000 / 44100 则完全正常。所以默认采样率固定 24000，不要改成 48000。
"""

import argparse
import datetime as dt
import os
import sys
import wave
from collections import deque

import numpy as np

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

try:
    import soundcard as sc
except ImportError:
    sys.exit("缺少依赖，先运行:  pip install soundcard")


BLOCK_HZ = 10          # 每秒分析 10 次
PRE_ROLL = 0.4         # 起音前保留多少秒（防止吞字）
TAIL_SILENCE = 0.9     # 静音多久算一条结束
MIN_CLIP = 0.30        # 短于这个长度的丢弃（点按声、提示音）


def list_devices():
    print("可录音设备（loopback=True 才能录系统声音）：")
    for i, m in enumerate(sc.all_microphones(include_loopback=True)):
        tag = "LOOPBACK" if m.isloopback else "mic     "
        print(f"  [{i:2d}] {tag}  {m.name}")
    print("\n默认扬声器:", sc.default_speaker().name)


def pick_device(idx):
    if idx is not None:
        devices = sc.all_microphones(include_loopback=True)
        if idx < 0 or idx >= len(devices):
            sys.exit(f"设备序号越界: {idx}")
        return devices[idx]
    # 默认：默认扬声器对应的回环设备
    name = sc.default_speaker().name
    for m in sc.all_microphones(include_loopback=True):
        if m.isloopback and m.name == name:
            return m
    for m in sc.all_microphones(include_loopback=True):
        if m.isloopback:
            print(f"[提示] 没找到与默认扬声器同名的回环设备，改用: {m.name}")
            return m
    sys.exit("没有找到任何 loopback 设备")


def to_24k(mono, src_rate, dst_rate):
    if src_rate == dst_rate:
        return mono
    if src_rate % dst_rate == 0:
        f = src_rate // dst_rate
        n = len(mono) // f * f
        if n == 0:
            return mono[:0]
        return mono[:n].reshape(-1, f).mean(axis=1)   # 盒式平均，兼作抗混叠
    n = max(1, int(round(len(mono) * dst_rate / src_rate)))
    x = np.linspace(0, len(mono) - 1, n)
    return np.interp(x, np.arange(len(mono)), mono)


def save_wav(path, mono, rate):
    pcm = np.clip(mono, -1.0, 1.0)
    pcm = (pcm * 32767.0).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())


def selftest(idx, rate):
    """播一个 1kHz 正弦到默认扬声器，同时从回环录回来，校验音高。
    这是排查“录出来跑调”最快的手段：正常应报 ~1000Hz，报 500Hz 说明采样率组合有问题。"""
    import threading
    import time

    dev = pick_device(idx)
    spk = sc.default_speaker()
    sr = 48000
    t = np.arange(int(sr * 1.2)) / sr
    tone = (0.3 * np.sin(2 * np.pi * 1000.0 * t)).astype(np.float32)
    buf = np.stack([tone, tone], axis=1)

    print(f"设备: {dev.name} | 录音采样率 {rate} Hz | 播放采样率 {sr} Hz")
    th = threading.Thread(target=lambda: spk.play(buf, samplerate=sr))
    th.start()
    time.sleep(0.15)
    with dev.recorder(samplerate=rate, channels=2, blocksize=max(256, rate // 10)) as rec:
        x = rec.record(numframes=rate)
    th.join()

    mono = x.mean(axis=1)
    n = len(mono)
    win = mono * np.hanning(n)
    peak = float(np.fft.rfftfreq(n, 1 / rate)[int(np.argmax(np.abs(np.fft.rfft(win))))])
    rms = float(np.sqrt(np.mean(mono * mono)))

    print(f"录到峰值频率 {peak:.0f} Hz，电平 {rms:.3f}")
    if rms < 0.005:
        print("✗ 没录到声音：微信是播到默认设备的，请切回那个设备再试")
    elif abs(peak - 1000) < 60:
        print("✓ 正常，可以开录了")
    else:
        print(f"✗ 跑调（应为 1000 Hz，实际 {peak:.0f} Hz）——该设备会把 48kHz 流降八度，"
              "把 Windows 默认播放设备换成“扬声器 (JBL Pebbles)”后用 --selftest 重测")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="列出设备")
    ap.add_argument("--device", type=int, default=None, help="设备序号")
    ap.add_argument("--rate", type=int, default=24000, help="采样率，默认 24000（别用 48000，见文件头注释）")
    ap.add_argument("--selftest", action="store_true", help="自检：播一个 1kHz 测试音，核对录音是否跑调")
    ap.add_argument("--out", default=None, help="输出目录")
    ap.add_argument("--gain", type=float, default=1.0, help="音量增益，默认 1.0")
    args = ap.parse_args()

    if args.list:
        list_devices()
        return

    if args.selftest:
        selftest(args.device, args.rate)
        return

    here = os.path.dirname(os.path.abspath(__file__))
    out_dir = args.out or os.path.join(here, "out")
    os.makedirs(out_dir, exist_ok=True)

    dev = pick_device(args.device)
    src_rate = args.rate          # 直接用输出采样率录制，全程不做重采样
    block = src_rate // BLOCK_HZ

    if "Senary" in dev.name:
        print("⚠ 当前设备是 Senary（原道）。本机实测：给它的流是 48kHz 时音高会降一个八度。")
        print("  建议：Windows 默认播放设备换成“扬声器 (JBL Pebbles)”再跑；或先 --selftest 确认。\n")

    pre_n = int(PRE_ROLL * BLOCK_HZ)
    tail_n = int(TAIL_SILENCE * BLOCK_HZ)
    min_n = int(MIN_CLIP * BLOCK_HZ)

    print(f"设备     : {dev.name}")
    print(f"输出目录 : {out_dir}")
    print(f"采样率   : {src_rate} Hz 单声道（录制与输出同频，不重采样）")
    print("等待声音……  在微信里点一条语音播放即可。Ctrl+C 结束。\n")

    queue = []          # 起音前的滚动缓冲
    clip = None         # 正在录的片段（list of blocks）
    quiet = 0
    count = 0
    win = deque(maxlen=200)   # 最近 20 秒的电平，用来估噪声底

    try:
        with dev.recorder(samplerate=src_rate, channels=2, blocksize=block) as rec:
            while True:
                data = rec.record(numframes=block)
                if data is None or len(data) == 0:
                    continue
                mono = data.mean(axis=1)
                rms = float(np.sqrt(np.mean(mono * mono)))
                peak = float(np.max(np.abs(mono))) if len(mono) else 0.0

                # 噪声底 = 最近 20 秒电平的 20 分位（用分位数而不是滑动平均，
                # 这样一条语音播完后不会把门限卡住导致下一条检测不到）
                win.append(rms)
                floor = float(np.percentile(win, 20)) if len(win) >= 10 else rms
                thr = max(0.0035, floor * 3.0)

                bar = "#" * int(min(30, rms * 300))
                state = "REC " if clip is not None else "    "
                sys.stdout.write(f"\r{state}lvl{peak:5.3f} thr{thr:5.3f} clip{count:03d} |{bar:<30}|")
                sys.stdout.flush()

                if clip is None:
                    queue.append(mono)
                    if len(queue) > pre_n:
                        queue.pop(0)
                    if rms > thr and peak > 0.015:
                        clip = list(queue) + [mono]
                        queue = []
                        quiet = 0
                else:
                    clip.append(mono)
                    if rms < thr * 0.65:
                        quiet += 1
                    else:
                        quiet = 0
                    if quiet >= tail_n:
                        blocks = clip[:-quiet] if quiet else clip
                        # 去掉首尾的静音（保留 1 个 block 的余量），避免每条都带 0.4s 头尾空白
                        levels = [float(np.sqrt(np.mean(b * b))) for b in blocks]
                        gate = max(thr * 0.8, 0.004)
                        voiced = [i for i, v in enumerate(levels) if v > gate]
                        if voiced:
                            a = max(0, voiced[0] - 1)
                            b = min(len(blocks), voiced[-1] + 2)
                            blocks = blocks[a:b]
                        if len(blocks) >= min_n:
                            mono_all = np.concatenate(blocks) * args.gain
                            mono_out = to_24k(mono_all, src_rate, args.rate)
                            count += 1
                            ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
                            name = f"v{count:03d}_{ts}.wav"
                            path = os.path.join(out_dir, name)
                            save_wav(path, mono_out, args.rate)
                            dur = len(mono_out) / args.rate
                            print(f"\r[+] {name}  {dur:5.2f}s  {os.path.getsize(path)//1024} KB"
                                  f"{' ' * 40}")
                        clip = None
                        quiet = 0
                        queue = []
    except KeyboardInterrupt:
        pass

    print(f"\n\n完成，共 {count} 条，在 {out_dir}")


if __name__ == "__main__":
    main()
