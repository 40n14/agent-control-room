# -*- coding: utf-8 -*-
"""双击启动中控后台并打开浏览器。"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
if not os.path.exists(CFG_PATH):          # 第一次用：从示例复制一份
    shutil.copyfile(os.path.join(HERE, "config.example.json"), CFG_PATH)
with open(CFG_PATH, encoding="utf-8") as f:
    PORT = int(json.load(f).get("端口", 8765))

URL = "http://127.0.0.1:%d/" % PORT


def alive():
    try:
        with urllib.request.urlopen(URL + "api/ping", timeout=0.6) as r:
            return b"zhongkong" in r.read()
    except Exception:
        return False


def clean_env():
    out = {}
    for k, v in os.environ.items():
        u = k.upper()
        if u.startswith("CLAUDE") or u == "CLAUDECODE" or u.startswith("ANTHROPIC"):
            continue
        out[k] = v
    return out


def main():
    if not alive():
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        flags = 0x08000000 | 0x00000008 | 0x00000200  # NO_WINDOW | DETACHED | NEW_GROUP
        subprocess.Popen(
            [pyw, os.path.join(HERE, "server.py")],
            cwd=HERE,
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        for _ in range(30):
            if alive():
                break
            time.sleep(0.2)
    webbrowser.open(URL)


if __name__ == "__main__":
    main()
