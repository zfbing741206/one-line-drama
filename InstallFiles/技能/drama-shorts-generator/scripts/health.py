# -*- coding: utf-8 -*-
"""健康/队列检查：ComfyUI 是否在线、队列状态。exit 0=在线。"""
import json
import sys
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")


def get(path):
    with urllib.request.urlopen("http://127.0.0.1:8188" + path, timeout=10) as r:
        return json.loads(r.read().decode())


try:
    q = get("/queue")
    running = q.get("queue_running", [])
    pending = q.get("queue_pending", [])
    print(f"ComfyUI 在线 | running: {len(running)} pending: {len(pending)}")
    sys.exit(0)
except Exception as e:
    print("ComfyUI 离线/失败:", e)
    sys.exit(1)
