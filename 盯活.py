# -*- coding: utf-8 -*-
"""盯着一个正在写的 agy / codex 事件文件，把实时进度和「卡住要问」自动报到中控。"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request

# 盯活.py 和 runner.py、config.json 放在同一个文件夹里
ZHONGKONG_DIR = os.path.dirname(os.path.abspath(__file__))
if ZHONGKONG_DIR not in sys.path:
    sys.path.insert(0, ZHONGKONG_DIR)

import runner  # noqa: E402

STEP_KINDS = {"读", "改", "命令", "工具", "说", "错误"}
STEP_INTERVAL = 3.0
RETRY_INTERVAL = 30.0
FINAL_RETRY_TIMEOUT = 600.0
IDLE_TIMEOUT = 600.0
POLL_INTERVAL = 0.2

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def read_port():
    cfg_path = os.path.join(ZHONGKONG_DIR, "config.json")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            return int(json.load(f).get("端口", 8765))
    except Exception:
        return 8765


def post_report(url, payload):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8", "X-ZK": "1"},
        method="POST",
    )
    try:
        with _OPENER.open(req, timeout=5) as resp:
            resp.read()
        return True
    except Exception:
        return False


def format_step(e):
    k = e.get("k")
    if k not in STEP_KINDS:
        return None
    x = re.sub(r"\s+", " ", (e.get("x") or "")).strip()
    if not x:
        return None
    if k == "说" and len(x) > 80:
        x = x[:80] + "…"
    return "%s：%s" % (k, x)


def is_end_event(kind, obj):
    if kind == "agy":
        return obj.get("event") == "result"
    if kind == "codex":
        return obj.get("type") in ("turn.completed", "turn.failed")
    return False


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="盯住 agy/codex 事件文件并向中控报到")
    p.add_argument("--who", required=True, help="报到卡片上的名字")
    p.add_argument("--kind", required=True, choices=("agy", "codex"), help="事件格式：agy 或 codex")
    p.add_argument("--file", required=True, help="正在写入的 JSONL 事件文件路径")
    p.add_argument("--project", required=True, help="项目短名或文件夹路径")
    p.add_argument("--title", required=True, help="一句话说明在干什么")
    p.add_argument("--type", dest="task_type", default="写", help="任务类型（默认：写）")
    p.add_argument("--port", type=int, default=None, help="中控端口（默认读 config.json，读不到用 8765）")
    return p.parse_args(argv)


def watch(args):
    port = args.port if args.port is not None else read_port()
    url = "http://127.0.0.1:%d/api/report" % port
    adapter = runner.ADAPTERS[args.kind]({}, [], "")
    st = adapter.new_parse_state()

    base_payload = {
        "who": args.who,
        "project": args.project,
        "type": args.task_type,
        "title": args.title,
    }

    fh = None
    pending_bytes = b""
    last_activity = time.monotonic()
    last_step_sent = 0.0
    next_retry_at = 0.0
    sent_initial = False
    pending_step = None
    asked_ever = False
    asked_pending = False
    asked_question = ""
    finished = False
    timed_out = False

    def try_send(extra, force=False):
        nonlocal next_retry_at, sent_initial
        now_m = time.monotonic()
        if not force and now_m < next_retry_at:
            return False
        payload = dict(base_payload)
        payload.update(extra)
        if not sent_initial:
            payload["new"] = True
        if post_report(url, payload):
            sent_initial = True
            next_retry_at = 0.0
            return True
        next_retry_at = now_m + RETRY_INTERVAL
        return False

    def handle_obj(obj):
        nonlocal pending_step, asked_ever, asked_pending, asked_question, finished
        if not isinstance(obj, dict):
            return
        was_asked = bool(st.get("asked"))
        prev_q = st.get("question")
        try:
            evs = adapter.parse(obj, st)
        except Exception:
            evs = []
        ev_q = None
        for e in evs:
            step_txt = format_step(e)
            if step_txt:
                pending_step = step_txt
            if e.get("k") == "说":
                q = runner.extract_question(e.get("x"))
                if q is not None:
                    ev_q = q
        now_asked = bool(st.get("asked"))
        new_q = st.get("question")
        if (now_asked and not was_asked) or (ev_q is not None) or (new_q and new_q != prev_q):
            asked_ever = True
            asked_pending = True
            q_txt = (new_q or ev_q or "").strip()
            asked_question = q_txt or asked_question or "它在调用提问工具"
        if is_end_event(args.kind, obj):
            finished = True

    def drain_file():
        nonlocal fh, pending_bytes, last_activity
        if fh is None:
            if not os.path.isfile(args.file):
                return
            try:
                fh = open(args.file, "rb")
            except OSError:
                return
        got_record = False
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            pending_bytes += chunk
            while b"\n" in pending_bytes:
                raw_line, pending_bytes = pending_bytes.split(b"\n", 1)
                s = raw_line.decode("utf-8", "replace").lstrip("\ufeff").strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    got_record = True
                    handle_obj(obj)
        if pending_bytes.strip():
            s = pending_bytes.decode("utf-8", "replace").lstrip("\ufeff").strip()
            try:
                obj = json.loads(s)
            except ValueError:
                pass
            else:
                if isinstance(obj, dict):
                    pending_bytes = b""
                    got_record = True
                    handle_obj(obj)
        if got_record:
            last_activity = time.monotonic()

    try:
        while True:
            drain_file()
            now_m = time.monotonic()

            if not finished and (now_m - last_activity >= IDLE_TIMEOUT):
                finished = True
                timed_out = True

            if finished:
                if asked_ever:
                    extra = {
                        "status": "卡住要问",
                        "question": asked_question or "它在调用提问工具",
                        "note": "已结束",
                    }
                else:
                    note = ""
                    if timed_out:
                        note = "10 分钟无新事件，自动结束"
                    elif st.get("ok") is False:
                        note = "失败：" + (st.get("error") or "未知错误")
                    extra = {"status": "完成", "note": note}
                if pending_step:
                    extra["step"] = pending_step
                deadline = time.monotonic() + FINAL_RETRY_TIMEOUT
                while not try_send(extra, force=True):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(RETRY_INTERVAL, remaining))
                break

            if asked_pending:
                extra = {
                    "status": "卡住要问",
                    "question": asked_question or "它在调用提问工具",
                }
                if pending_step:
                    extra["step"] = pending_step
                if try_send(extra):
                    asked_pending = False
                    pending_step = None
                    last_step_sent = now_m
            elif pending_step and (last_step_sent == 0.0 or now_m - last_step_sent >= STEP_INTERVAL):
                extra = {
                    "status": "卡住要问" if asked_ever else "进行中",
                    "step": pending_step,
                }
                if asked_ever:
                    extra["question"] = asked_question or "它在调用提问工具"
                if try_send(extra):
                    pending_step = None
                    last_step_sent = now_m
            elif not sent_initial:
                try_send({"status": "进行中"})

            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        pass
    finally:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass


def main():
    watch(parse_args())


if __name__ == "__main__":
    main()
