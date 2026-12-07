@echo off
chcp 65001 >nul
cd /d "%~dp0"
start "" pythonw voice_gui.py
if errorlevel 1 (
    echo 启动失败，改用控制台模式看报错：
    python voice_gui.py
    pause
)
