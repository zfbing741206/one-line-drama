# -*- coding: utf-8 -*-
"""短剧 runner 模板 —— 复制后改 STORY / OUT_DIR / --characters-json / --target-seconds / LOG。

由 schtasks 托管（防进程被杀），异常退出自动重启并断点续跑。
"""
import os
import subprocess
import sys

sys.stdout.reconfigure(encoding="utf-8")
HERE = r"D:\Comfyui\comfyui-drama"
LOG = os.path.join(HERE, "drama_<片名>_run.log")          # 改：日志
OUT_DIR = os.path.join(HERE, "output", "drama_<片名>")    # 改：独立输出目录
DONE_MARK = os.path.join(OUT_DIR, "final_drama.mp4")

# 改：故事梗概（Python 字符串内勿使用英文双引号包中文，用中文「」或【】）
STORY = "一句话/一段故事梗概，含开局钩子、冲突、反转、结局。多人道具场景都可在梗概中描述。"

cmd = [sys.executable, "-m", "factory.drama_factory",
       STORY,
       "--target-seconds", "300",                        # 改：目标总时长(秒)
       "--llm", "qwen3.5",                                # 必须 qwen3.5
       "--megapixels", "0.2",
       "--steps", "16",
       "--characters-json", os.path.join(HERE, "characters", "<名>_characters.json"),  # 改
       "--output", OUT_DIR,
       "--resume"]

os.makedirs(OUT_DIR, exist_ok=True)
for attempt in range(1, 21):
    if os.path.exists(DONE_MARK):
        print("DONE: final_drama.mp4 exists", flush=True)
        sys.exit(0)
    print(f"=== attempt {attempt} start ===", flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        p = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT,
                             cwd=r"D:\Comfyui\comfyui-drama")
        print("drama_factory PID:", p.pid, flush=True)
        rc = p.wait()
    print(f"=== attempt {attempt} exit rc={rc} ===", flush=True)
    if os.path.exists(DONE_MARK):
        print("DONE: final_drama.mp4 exists", flush=True)
        sys.exit(0)
    import time
    time.sleep(5)
print("GAVE UP after 20 attempts", flush=True)
