# -*- coding: utf-8 -*-
"""用 schtasks 托管启动 runner，防进程被杀、可断点续跑。

用法：start_task.py <任务名> <runner绝对路径>
"""
import subprocess
import sys

sys.stdout.reconfigure(encoding="utf-8")
task = sys.argv[1] if len(sys.argv) > 1 else "DramaTask"
runner = sys.argv[2] if len(sys.argv) > 2 else ""
if not runner:
    print("用法: start_task.py <任务名> <runner.py绝对路径>")
    sys.exit(1)
py = r"D:\Comfyui\python\python.exe"


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    print("$", " ".join(cmd))
    print((r.stdout or "").strip()[:300] or f"(rc={r.returncode})")


run(["schtasks", "/delete", "/tn", task, "/f"])
run(["schtasks", "/create", "/tn", task,
     "/tr", f'"{py}" "{runner}"', "/sc", "once", "/st", "00:00", "/f"])
run(["schtasks", "/run", "/tn", task])
print(f"started task {task}")
