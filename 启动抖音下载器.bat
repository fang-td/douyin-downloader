@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
title 抖音无水印视频解析与音频提取器

set "SCRIPT_DIR=%~dp0"

REM 1. 优先探测项目内或上级目录的虚拟环境 / 便携运行时
for %%P in (
    "%SCRIPT_DIR%.venv\Scripts\pythonw.exe"
    "%SCRIPT_DIR%venv\Scripts\pythonw.exe"
) do (
    if exist "%%~P" (
        start "" "%%~P" "%SCRIPT_DIR%douyin_gui.py"
        exit /b 0
    )
)

for /d %%D in ("%SCRIPT_DIR%.."\*) do (
    if exist "%%~fD\_runtime\py311\Scripts\pythonw.exe" (
        start "" "%%~fD\_runtime\py311\Scripts\pythonw.exe" "%SCRIPT_DIR%douyin_gui.py"
        exit /b 0
    )
    if exist "%%~fD\_runtime\py311\Scripts\python.exe" (
        "%%~fD\_runtime\py311\Scripts\python.exe" "%SCRIPT_DIR%douyin_gui.py"
        exit /b 0
    )
)

REM 2. 使用系统 PATH 中的 pythonw / python / py 启动器
where pythonw >nul 2>nul
if !errorlevel! equ 0 (
    start "" pythonw "%SCRIPT_DIR%douyin_gui.py"
    exit /b 0
)

where python >nul 2>nul
if !errorlevel! equ 0 (
    python "%SCRIPT_DIR%douyin_gui.py"
    exit /b 0
)

where py >nul 2>nul
if !errorlevel! equ 0 (
    py -3 "%SCRIPT_DIR%douyin_gui.py"
    exit /b 0
)

echo [错误] 未检测到 Python 3 环境，请先安装 Python 3.10+ 并执行 pip install -r requirements.txt
pause
