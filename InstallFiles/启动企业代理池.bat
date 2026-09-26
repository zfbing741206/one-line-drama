@echo off
chcp 65001 >nul
title Agnes 多Key并发·企业级代理池（Nginx+Squid 等价实现 · 支持HTTPS · 长期运行）
cd /d "%~dp0"

rem 找 Python 解释器（优先 ComfyUI 自带解释器）
set "PY="
if exist "D:\Comfyui\python\python.exe" set "PY=D:\Comfyui\python\python.exe"
if "%PY%"=="" set "PY=python"

echo.
echo [ProxyEnterprise] 使用解释器: %PY%
echo [ProxyEnterprise] 架构（纯 Python 零依赖，等价 Nginx+Squid 方案二）：
echo   节点层 ≈Squid × N   127.0.0.1:53991..  每节点独立出口线路（公开HTTPS代理/直连）
echo   调度层 ≈Nginx LB    策略 ip_diverse/rr/weighted/least_load/random
echo   健康检查            max_fails=2 自动摘除，冷却30s 自动探测恢复
echo   统一入口            http://127.0.0.1:8888 （连接失败自动转移下一节点）
echo   兼容薄 API          http://127.0.0.1:5010  /get/ /delete/ /count/ /nodes /lb /health
echo   HTTPS 控制面        https://127.0.0.1:8443 （自签名证书，首次运行生成 certs/server.pem）
echo [ProxyEnterprise] 查看状态: python proxy_enterprise.py --check
echo [ProxyEnterprise] 开机自启（需管理员）: %PY% proxy_enterprise.py --install-task
echo.

rem watchdog 循环：主进程异常退出后 5 秒自动拉起，实现长期运行
:LOOP
"%PY%" -X utf8 proxy_enterprise.py
echo.
echo [Watchdog] %time% 主进程已退出（rc=%ERRORLEVEL%），5 秒后自动重启…
ping -n 6 127.0.0.1 >nul
goto LOOP
