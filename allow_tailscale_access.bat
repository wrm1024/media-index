@echo off
chcp 936 >nul
title 允许 Tailscale 访问素材索引（8501 界面 / 8502 大图）

rem ============================================================
rem  让「另一台电脑 / 手机」通过 Tailscale 打开素材索引
rem
rem  现在需要放行**两个**端口：
rem    8501  界面本体（Streamlit）
rem    8502  大图服务（点卡片图在新窗口看原图，2026-12-13 新增）
rem
rem  规则只对 Tailscale 网段（100.64.0.0/10）与本机回环生效，
rem  局域网其他设备、公网都进不来。
rem
rem  为什么需要管理员：改 Windows 防火墙必须提权，普通双击不行。
rem  → 请右键本文件，选「以管理员身份运行」，只需做一次。
rem    以前跑过旧版也要重跑一次，否则 8502 只有本机能访问。
rem ============================================================

net session >nul 2>&1
if errorlevel 1 (
    echo.
    echo   权限不足。请关掉这个窗口，
    echo   右键本文件 -^> 点「以管理员身份运行」。
    echo.
    pause
    exit /b 1
)

echo.
echo   [1/3] 清理旧规则（含上一版只有 8501 的那条）
netsh advfirewall firewall delete rule name="MediaIndex-8501-8502-Tailscale" >nul 2>&1
netsh advfirewall firewall delete rule name="Streamlit-8501-Tailscale" >nul 2>&1

echo   [2/3] 放行 8501 + 8502，只对 Tailscale 网段与本机
netsh advfirewall firewall add rule name="MediaIndex-8501-8502-Tailscale" ^
    dir=in action=allow protocol=TCP localport=8501,8502 ^
    remoteip=100.64.0.0/10,127.0.0.1 profile=any >nul
if errorlevel 1 (
    echo   添加失败，请把这个窗口截图发给我。
    pause
    exit /b 1
)

echo   [3/3] 核对结果
echo.
netsh advfirewall firewall show rule name="MediaIndex-8501-8502-Tailscale" | findstr /C:"规则名称" /C:"Rule Name" /C:"已启用" /C:"Enabled" /C:"本地端口" /C:"LocalPort" /C:"远程 IP" /C:"RemoteIP"
echo.
echo   ------------------------------------------------------------
echo   完成。从另一台装了 Tailscale 的电脑访问：
echo.
echo       http://^<这台机器的 Tailscale 地址^>:8501
echo      查法：命令行执行  tailscale ip -4
echo.
echo   点卡片上的图会新开一个标签页，地址是同一个 IP 的 8502 端口。
echo   如果 8502 打不开，就是这条规则没重跑，回来再跑一次本文件。
echo   ------------------------------------------------------------
echo.
pause
