# -*- coding: utf-8 -*-
"""查看片段运行日志。用法：tail_log.py <日志路径> [行数=8]"""
import sys


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    path = sys.argv[1] if len(sys.argv) > 1 else ""
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    if not path:
        print("用法: tail_log.py <日志路径> [行数]")
        return
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except Exception as e:
        print("无法读取日志:", e)
        return
    for ln in lines[-n:]:
        print(ln)


if __name__ == "__main__":
    main()
