# voice-recorder · 进程级语音录音机

在 Windows 上**只录某一个程序**发出来的声音，并按静音自动切成一条一条的音频文件。

微信语音没法导出（4.x 只存加密的 SILK BLOB 在 `media_*.db` 里，收藏也只是写一条加密记录）。
这个小工具换个思路：不破解数据库，而是用 **WASAPI 进程回环**（`AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK`）
直接抓目标进程自己的音频流——你在微信里点一条语音，它就存成一个干净的 wav。

```
进程  [Weixin.exe        ] [检测正在出声的进程]  进程名或 PID，回车保存
状态  ● Weixin.exe 已运行  5 个进程，主进程 PID 20284
方式  进程回环（只抓目标进程，不混其它声音）
● 监听中（在 Weixin.exe 里播放声音）              已录 3 条
[=========== 电平条 ===========]
 序  时间       时长   文件
 001 11:32:05  3.42s  v001_20261207-113205.wav
 002 11:32:11  1.80s  v002_20261207-113211.wav
[▶ 试听] [✎ 重命名] [🗑 删除] [📂 打开]
[● 开始录音] [■ 停止] [打开输出目录]        [ ] 同时导出 MP3
```

## 为什么不用录屏 / 录声卡

| 方案 | 问题 |
|---|---|
| 手机录屏 | 得从手机导出来，画质音频都压缩过 |
| 录扬声器（端点回环） | 系统提示音、BGM、其它软件的声音全混进来，还挑声卡 |
| 破解微信数据库 | 4.x 全库 SQLCipher 加密 + 语音是加密 SILK BLOB；相关开源项目已被下架，随时失效 |
| **进程回环（本项目）** | 只抓目标进程，换蓝牙耳机也照录，不碰数据、不需要管理员、不需要装驱动 |

## 它不做什么

- 不读、不改、不破解微信数据库
- 不模拟鼠标键盘、不做界面识别
- 不解密任何私有格式
- 只做一件事：把程序播放出来的声音录下来

**用法上仍请注意**：只录你有权处理的内容（自己的语音、已获授权的素材）。录音前告知对方是基本礼貌，也是很多地区的法律要求。

## 快速开始

### 方式一：直接下载 exe（推荐给不装 Python 的人）

[**⬇ 下载 VoiceRecorder-win64-v1.0.0.exe**](https://github.com/cccjs12345/voice-recorder/releases/download/v1.0.0/VoiceRecorder-win64-v1.0.0.exe) · 60.77 MB

双击即用。首次启动会解压到临时目录，慢 1–3 秒；不需要安装、不需要管理员、不需要 Python。

```
SHA256  790d22259caab962e6a5df11c2025ac28f7fff5a04b05693b829f09a186182f8
```

校验（可选）：`certutil -hashfile VoiceRecorder-win64-v1.0.0.exe SHA256`

被 SmartScreen 拦下时点「更多信息」→「仍要运行」——未签名 exe 的正常提示。全部版本见 [Releases](https://github.com/cccjs12345/voice-recorder/releases)。

### 方式二：跑源码

```bash
pip install -r requirements.txt
python voice_gui.py            # 或双击 启动录音.bat
```

### 方式三：自己打包

```bash
打包exe.bat          # 等价于 pyinstaller --onefile --windowed
```

## 三步用起来

1. 打开程序，点 **● 开始录音**
2. 在目标程序里播放要录的声音
3. 听完 → 自动生成文件，并"叮"一声

输出在程序同目录的 `out\`，24 kHz / 16 bit / 单声道 WAV，剪映、Audition、PR 直接可用。

## 换成别的软件

「进程」框支持两种写法：**进程名**（不带路径）或 **PID**，回车保存到 `config.json`：

| 目标 | 进程名 |
|---|---|
| 微信 4.x | `Weixin.exe` |
| 微信 3.x | `WeChat.exe` |
| QQ | `QQ.exe` |
| 钉钉 | `DingTalk.exe` |
| 浏览器网页音频 / 视频 | `chrome.exe` / `msedge.exe`，或直接用 PID |

命令行等价写法：`语音录音机.exe --proc QQ.exe`

### 浏览器：用「检测」按钮，别靠猜

浏览器一开就是几十个同名进程（实测 Edge 40 个 `msedge.exe`），**正在放视频的那个并不在内存最大的进程上**，光填名字会绑到空进程。

点 **【检测正在出声的进程】** → 读取系统音频会话（`IAudioSessionManager2` + `IAudioSessionControl2::GetProcessId`），
直接拿到真正在出声的 PID；有多个时弹列表选一个。填名字时也会自动优先选在出声的那一个。

> 录长视频注意：连续音频不会切条，会录成一整条；24 kHz 单声道约 **165 MB / 小时**，建议勾上「同时导出 MP3」。

## 切条规则

- 前置 0.4 s、后置 0.9 s 静音
- 连续播放多条自动按静音切开，一条一个文件
- **不想被断句就取消「自动切条」**：「开始录音」→「■ 停止」之间录到的全部存成一个文件（单条最长 10 分钟，到点自动续一条）
- 「静音 N 秒」可调（0.5–30，默认 0.9）；录视频想切少一点就改成 3–5 秒
- 不管哪种模式，点「■ 停止」时正在录的那一段都会保存，不会丢
- 短于 0.3 s 忽略（防误触）
- 门限用 20 秒滑动窗口的 20% 分位数自适应估计噪声底

## 已知限制（故意的，暂不改）

**1. 每条开头约 0.5–1 秒可能“重”一下**

Windows 的回环缓冲里会残留“点开始录音”之前就已经渲染的声音。刚开始录时会先把这截尾巴再吐一遗，
表现就是开头矁重、像重唱或带回声，偶尔还会把前面一句的尾巴带进来。

- 影响：只影响开头，后面全程正常
- 规避：点“开始录音”后等一两秒再放声音；或录完把开头多余那一小截剪掉（剪映 / Audition 都很快）

**2. “自动切条”不是热启动**

点「开始录音」后需要约 0.5–1 秒来建立噪声底和 0.4 秒预录缓冲，
这段时间里的声音可能跟不上开头，或者被拼到上一条尾巴上。要求零延迟的场景不适用。

> 两项都在 Issues 里可以提，但不保证改。

## 系统要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10 build 19041（2004）及以上；Win11 全部可用 |
| 权限 | 普通用户即可，**不需要管理员** |
| 运行库 | exe 版无需任何依赖；源码版需要 Python 3.9+ 与 numpy |
| 输出设备 | 无关。抓的是进程内部音频流，切到蓝牙耳机照样录 |

Win7/8 与 Win10 早期版本不支持进程回环，可退回 `voice_capture.py`（端点回环，录整机输出，需 Python + soundcard）。

## 实现要点

纯 `ctypes` 调用 COM，不依赖 comtypes：

- 虚拟设备路径 `"VAD\\Process_Loopback"`，`mmdevapi.dll!ActivateAudioInterfaceAsync`
- `PROPVARIANT.vt = VT_BLOB(65)`，blob 内是 12 字节的 `AUDIOCLIENT_ACTIVATION_PARAMS`
- 完成回调用 ctypes 手搓 4 槽 vtable（`QueryInterface/AddRef/Release/ActivateCompleted`）
- vtable 下标**从 IUnknown 的 3 个方法之后开始数**：`IAudioClient::Initialize=3`、`Start=10`、`GetService=14`；`IAudioCaptureClient::GetBuffer=3`、`ReleaseBuffer=4`、`GetNextPacketSize=5`（写错就是 `E_INVALIDARG 0x80070057`）
- 进程回环是虚拟设备，**不能用 `GetMixFormat`**（返回 `E_NOTIMPL`），必须手工构造 `WAVEFORMATEX`（本项目用 48 kHz / 2ch / 16 bit）
- 只对**主进程**挂一个回环，进程树模式会自动带上子进程；对每个 `Weixin.exe` 都挂会重复录入

其他坑：

- 打包成 `--windowed` 后自身无控制台，启动 `tasklist` 这类控制台子进程会闪黑框 → 必须 `creationflags=CREATE_NO_WINDOW`
- 打包后 `__file__` 指向临时解包目录，配置和输出目录要用 `sys.executable` 定位
- `soundcard` 库在某些端点上 `play()` 会降一个八度（播放侧 bug），别用它做自检

## 文件

| 文件 | 说明 |
|---|---|
| `voice_gui.py` | 主程序：GUI + 进程回环 + 自动切条 |
| `voice_capture.py` | 端点回环旧版（录整机输出），老系统兜底 |
| `启动录音.bat` | 用 Python 直接跑源码 |
| `打包exe.bat` | 重新生成单文件 exe |
| `使用说明.md` | 完整中文文档（含排错表） |
| `requirements.txt` | numpy 必需，imageio-ffmpeg 仅导出 mp3 用 |

## English

**voice-recorder** — record audio from a single Windows process and auto-split it into clips.

Uses WASAPI *process loopback* (`AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK`, Win10 2004+), so it captures only the target app's audio stream — no driver, no admin rights, no database decryption, and it works even when the sound is routed to Bluetooth headphones.

Double-click the exe from [Releases](https://github.com/cccjs12345/voice-recorder/releases) or run `python voice_gui.py`. Set the target process name in the "进程" field (`Weixin.exe`, `QQ.exe`, `chrome.exe`, ...). Output: 24 kHz mono WAV, split on silence, in `out/`.

MIT licensed.
