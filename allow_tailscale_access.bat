@echo off
chcp 936 >nul
title 允许 Tailscale 访问素材索引页面

rem ============================================================
rem  让「另一台电脑 / 手机」通过 Tailscale 打开素材索引界面
rem
rem  做两件事：
rem    1. 给 8501 端口加一条入站放行规则
rem    2. 这条规则只对 Tailscale 网段（100.64.0.0/10）和本机生效
rem
rem  为什么需要管理员：改 Windows 防火墙必须提权，普通双击不行。
rem  → 请右键本文件，选「以管理员身份运行」，只需做一次。
rem ============================================================

net session >nul 2>&1
if errorlevel 1 (
    echo.
    echo   权限不足。请关掉这个窗口，
    echo   右键本文件 ^-^> 点「以管理员身份运行」。
    echo.
    pause
    exit /b 1
)

echo.
echo   [1/3] 清理旧规则（如果有）
netsh advfirewall firewall delete rule name="Streamlit-8501-Tailscale" >nul 2>&1

echo   [2/3] 添加放行规则：只允许 Tailscale 网段访问本机 8501
netsh advfirewall firewall add rule name="Streamlit-8501-Tailscale" ^
    dir=in action=allow protocol=TCP localport=8501 ^
    remoteip=100.64.0.0/10,127.0.0.1 profile=any >nul
if errorlevel 1 (
    echo   添加失败，请把这个窗口截图发给我。
    pause
    exit /b 1
)

echo   [3/3] 核对结果
echo.
netsh advfirewall firewall show rule name="Streamlit-8501-Tailscale" | findstr /C:"规则名称" /C:"Rule Name" /C:"已启用" /C:"Enabled" /C:"远程 IP" /C:"RemoteIP"
echo.
echo   ------------------------------------------------------------
echo   完成。现在从另一台装了 Tailscale 的电脑访问：
echo.
echo       http://^<这台机器的 Tailscale 地址^>:8501
echo.      查法：命令行执行  tailscale ip -4
echo.
echo   前提：本机已双击 run_ui.bat 启动界面，且这台电脑醒着。
echo   局域网里的其他设备、公网，都连不进来 ^(规则限定网段^)。
echo   ------------------------------------------------------------
echo.
pause
