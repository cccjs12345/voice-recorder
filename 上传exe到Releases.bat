@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在上传 语音录音机.exe 到 GitHub Releases（v1.0.0）...
echo 网络慢时可能需要几十分钟，窗口别关。失败会自动重试 5 次。
echo.
for /L %%i in (1,1,5) do (
    echo === 第 %%i 次尝试 ===
    gh release upload v1.0.0 "语音录音机.exe" --clobber && (
        echo.
        echo 上传成功： https://github.com/cccjs12345/voice-recorder/releases/tag/v1.0.0
        pause
        exit /b 0
    )
    echo 失败，10 秒后重试...
    timeout /t 10 >nul
)
echo.
echo 5 次都失败了，换个时间或换个网络再试。
pause
