@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m pip install -q pyinstaller imageio-ffmpeg
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "语音录音机" voice_gui.py
copy /y "dist\语音录音机.exe" "语音录音机.exe" >nul
echo.
echo 已生成 语音录音机.exe
pause
