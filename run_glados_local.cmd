@echo off
rem GLaDOS 每日签到（由 Windows 任务计划程序调用，无窗口）
rem 日志：%USERPROFILE%\.glados\logs\YYYY-MM.log
rem 结果：%USERPROFILE%\.glados\last_result.txt

setlocal
set REPO=C:\Users\Admin\.openclaw\workspace\2026-glados-checkin
set PYTHON=python
set GLADOS_EXPECTED_EMAIL=1013608955@qq.com
set GLADOS_WAIT_SECONDS=180
set GLADOS_AUTO_CLICK=1
set PYTHONIOENCODING=utf-8

cd /d "%REPO%"

rem 已有实例在跑就退出，避免重复开浏览器
if exist "%TEMP%\glados_checkin.lock" (
    echo [%DATE% %TIME%] 上一轮仍在运行，本次跳过 >> "%USERPROFILE%\.glados\logs\run.log"
    exit /b 0
)
echo locked > "%TEMP%\glados_checkin.lock"

%PYTHON% local_checkin_glados.py >> "%USERPROFILE%\.glados\logs\stdout.log" 2>&1
set RC=%ERRORLEVEL%

del /q "%TEMP%\glados_checkin.lock" 2>nul
exit /b %RC%
