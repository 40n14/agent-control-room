# -*- coding: utf-8 -*-
"""中控后台：本地网页 + 调度。只监听 127.0.0.1。"""
import datetime
import difflib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import runner
from runner import CREATE_NO_WINDOW, redact

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
LOGS = os.path.join(DATA, "logs")
SNAP = os.path.join(DATA, "snapshots")
STATE_FILE = os.path.join(DATA, "state.json")
USAGE_FILE = os.path.join(DATA, "usage.json")
CHAT_FILE = os.path.join(DATA, "chat.json")

_CFG_PATH = os.path.join(HERE, "config.json")
AGENT_KEY_PATTERN = r"[a-z0-9_-]+"
AGENT_ROLES = {"主管", "做方", "检查"}


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def watch_now():
    return time.time()


def log(msg):
    try:
        with open(os.path.join(DATA, "server.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (now(), redact(str(msg))))
    except Exception:
        pass


def load_settings():
    if not os.path.exists(_CFG_PATH):  # 第一次用：从示例复制一份
        shutil.copyfile(os.path.join(HERE, "config.example.json"), _CFG_PATH)
    with open(_CFG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("agents"), dict):
        raise ValueError("config.json 缺少 agents 对象或格式不对")
    cfg["工作进度文件"] = cfg.get("工作进度文件") or ""
    cfg["AGENTS文件"] = cfg.get("AGENTS文件") or ""
    cfg["不能碰的地方"] = cfg.get("不能碰的地方") or []
    adapters = {}
    for k, agent in cfg["agents"].items():
        if not re.fullmatch(AGENT_KEY_PATTERN, k):
            raise ValueError("config.json 的 agent 键名 %r 不合规：只允许小写字母、数字、- 和 _" % k)
        if not isinstance(agent, dict):
            raise ValueError("agent %r 的设置必须是对象" % k)
        kind = agent.get("接法", k if k in runner.ADAPTERS else "通用")
        if not isinstance(kind, str) or kind not in runner.ADAPTERS:
            raise ValueError("agent %r 不支持接法 %r" % (k, kind))
        required = ["名字", "地址"] if kind == "聊天" else ["名字", "程序"]
        if kind == "通用" and agent.get("输出", "文字") != "文字":
            required.append("文字字段")
        for field in required:
            if not isinstance(agent.get(field), str) or not agent[field].strip():
                raise ValueError("agent %r 缺少有效的「%s」" % (k, field))
        if kind == "通用":
            args = agent.get("参数")
            if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
                raise ValueError("agent %r 缺少有效的「参数」（应为字符串列表）" % k)
        agent.setdefault("默认模型", "")
        try:
            adapter = runner.ADAPTERS[kind](agent, cfg["不能碰的地方"], cfg["AGENTS文件"])
        except (AttributeError, LookupError, TypeError, ValueError) as ex:
            raise ValueError("agent %r 的设置有误：%s" % (k, ex)) from ex
        roles = {"主管", "检查"} if adapter.can_readonly else set()
        if kind != "聊天":
            roles.add("做方")
        if "能当" in agent:
            requested = agent["能当"]
            if not isinstance(requested, list) or any(
                    not isinstance(role, str) or role not in AGENT_ROLES for role in requested):
                raise ValueError("agent %r 的「能当」须为主管、做方、检查组成的列表" % k)
            roles.intersection_update(requested)
            if not roles:
                raise ValueError("agent %r 的「能当」和接法 %s 支持的角色没有交集" % (k, kind))
        adapter.roles = roles
        adapters[k] = adapter
    validate_pairs(cfg.setdefault("搭档", []), adapters)
    return cfg, adapters


def validate_pairs(pairs, adapters):
    if not isinstance(pairs, list):
        raise ValueError("「搭档」须为列表")
    names = set()
    for pair in pairs:
        if not isinstance(pair, dict) or not isinstance(pair.get("名字"), str) or not pair["名字"].strip():
            raise ValueError("搭档缺少有效的「名字」")
        label = pair["名字"]
        if label in names:
            raise ValueError("搭档 %r 重名" % label)
        names.add(label)
        lead = pair.get("主管")
        if not isinstance(lead, str) or lead not in adapters or "主管" not in adapters[lead].roles:
            raise ValueError("搭档 %r 的主管 %r 不存在或不能当主管" % (label, lead))
        workers = pair.get("做方")
        if not isinstance(workers, list):
            raise ValueError("搭档 %r 的「做方」须为 agent 键名列表" % label)
        for k in workers:
            if not isinstance(k, str) or k not in adapters or "做方" not in adapters[k].roles:
                raise ValueError("搭档 %r 的做方 %r 不存在或不能当做方" % (label, k))


try:
    CFG, ADAPTERS = load_settings()
except (OSError, ValueError) as ex:
    try:
        os.makedirs(DATA, exist_ok=True)
    except OSError:
        pass
    log("读取 config.json 失败：%s" % ex)
    raise

_DEFAULT_PROJ_AUTO = not CFG.get("默认项目文件夹")     # 没填就用本文件夹下的「试验区」
if _DEFAULT_PROJ_AUTO:
    CFG["默认项目文件夹"] = os.path.join(HERE, "试验区")

KEYS = list(ADAPTERS)
MAX_ROUNDS = int(CFG.get("检查最多轮数", 2))
LEAD_CONFIRM = bool(CFG.get("大活先确认计划", True))
LEAD_MAX_ITEMS = int(CFG.get("大活最多任务单数", 6))
LEAD_MAX_REDO = int(CFG.get("任务单最多打回轮数", 2))
LEAD_MAX_ANSWERS = int(CFG.get("主管最多答问数", 3))
LEAD_MAX_QUESTIONS = int(CFG.get("开工前最多问几轮", 3))
WATCH_MAX_ROUNDS = int(CFG.get("盯着最多轮数", 5))
WATCH_MAX_ITEMS = int(CFG.get("盯着最多任务单数", 20))
WATCH_MAX_MINUTES = int(CFG.get("盯着最长分钟", 120))
WATCH_PEEK_MINUTES = int(CFG.get("盯着查看间隔分钟", 5))
WATCH_MAX_CORRECTIONS = int(CFG.get("盯着每张单最多纠正次数", 3))
L = threading.RLock()

_TERM_PATTERN = re.compile(r"主管|大活|任务单|你")
_ui_cfg = CFG.get("叫法")
UI_TERMS = {
    label: _ui_cfg[label].strip()
    if isinstance(_ui_cfg, dict) and isinstance(_ui_cfg.get(label), str) and _ui_cfg[label].strip()
    else label
    for label in ("主管", "大活", "任务单", "你")
}


def user_text(template, *args, owner=True):
    """替换程序文案里的叫法，保留插入的用户内容原样。"""
    def replace(match):
        term = match[0]
        text = term if term == "你" and not owner else UI_TERMS[term]
        return text.replace("%", "%%") if args else text

    text = _TERM_PATTERN.sub(replace, template)
    return text % args if args else text


def owner_texts(template, *args):
    """同一段程序文案的显示版和引用给 agent 的版本。"""
    return user_text(template, *args), user_text(template, *args, owner=False)


def normalize_wait_status(status, *, legacy=False):
    if status == user_text("等你定") or (legacy and status == "等主人定"):
        return "等你定"
    return status

S = {"agents_on": {k: True for k in KEYS}, "tasks": [], "discussions": [],
     "next_id": 1, "next_disc": 1, "rr": 0, "agent_err": {}}
U = {"tokens": {k: {} for k in KEYS}, "rate": {}}
CHAT = {"next_id": 1, "project": CFG["默认项目文件夹"], "messages": [], "sessions": {},
        "queue": [], "chain_count": 0, "chain_id": 0}
EVENTS = {}    # (kind, id) -> [event]
RUNNING = {}   # agent -> {"job": Job, "ref": (kind, id, label)}


def name(k):
    return CFG["agents"].get(k, {}).get("名字", k)


def is_chat(k):
    return k in ADAPTERS and ADAPTERS[k].key == "聊天"


def can_readonly(k):
    return k in ADAPTERS and ADAPTERS[k].can_readonly


def can_role(k, role):
    return k in ADAPTERS and role in ADAPTERS[k].roles


def can_do(k):
    return can_role(k, "做方")


def work_role_error(k):
    if is_chat(k):
        return user_text("%s 只聊天，不能当做方", name(k))
    return user_text("%s 的「能当」设置不允许当做方", name(k))


def lead_role_error(k):
    if not can_readonly(k):
        return user_text("%s 没有配置只读参数，不能当主管", name(k))
    return user_text("%s 的「能当」设置不允许当主管", name(k))


# ---------- 不能碰的地方 ----------

def norm(p):
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


FORBID = [norm(p) for p in CFG["不能碰的地方"]]
FORBID_NAMES = [n.lower() for n in CFG.get("不能碰的文件夹名", ["secrets"])]


def forbidden_reason(p, *, include_ancestors=True):
    n = norm(p)
    for f in FORBID:
        if n == f or n.startswith(f.rstrip(os.sep) + os.sep):
            return "在不能碰的地方里（%s）" % f
        if include_ancestors and f.startswith(n.rstrip(os.sep) + os.sep):
            return "包含了不能碰的地方（%s）" % f
    parts = [x.lower() for x in re.split(r"[\\/]+", n) if x]
    for nm in FORBID_NAMES:
        if nm in parts:
            return "路径里有不能碰的文件夹名（%s）" % nm
    return None


def check_project(p):
    p = (p or "").strip().strip('"').strip()
    if not p:
        return None, "请填项目文件夹"
    p = p.replace("/", "\\")
    if not re.match(r"^[A-Za-z]:\\", p):
        return None, "请填完整路径（例如 C:\\某个项目）"
    p = os.path.normpath(p)
    r = forbidden_reason(p)          # 先按字符串拦，不去碰文件系统
    if r:
        return None, "不能派到这个文件夹：" + r
    if len([x for x in p.split(os.sep) if x]) < 2:
        return None, "不能选整个盘"
    if not os.path.isdir(p):
        return None, "文件夹不存在"
    return p, None


def overlap(a, b):
    a, b = norm(a), norm(b)
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep) or b.startswith(a.rstrip(os.sep) + os.sep)


# ---------- 项目短名、任务类型（都在 config.json 里配，加一行就多一个） ----------

TYPES = CFG.get("类型") or ["写", "审", "商讨", "查"]
PROJECT_DEFS = [{"name": str(d["名字"]), "color": d.get("颜色") or "", "folder": d.get("文件夹") or "",
                 "_n": norm(d["文件夹"]) if d.get("文件夹") else None}
                for d in (CFG.get("项目") or []) if d.get("名字")]
REPORT_KEEP = float(CFG.get("报到保留小时", 12)) * 3600


def project_name(p):
    """文件夹路径（或已经是短名）-> 项目短名。按最长的文件夹前缀匹配；没配的用文件夹名。"""
    p = str(p or "").strip()
    if not p:
        return "其他"
    for d in PROJECT_DEFS:
        if d["name"] == p:
            return p
    if not re.match(r"^[A-Za-z]:[\\/]", p):
        return p[:20]
    n, best = norm(p), None
    for d in PROJECT_DEFS:
        f = d["_n"]
        if f and (n == f or n.startswith(f.rstrip(os.sep) + os.sep)) and (best is None or len(f) > len(best["_n"])):
            best = d
    return best["name"] if best else (os.path.basename(os.path.normpath(p)) or p)


def task_type(t):
    return t.get("type") or ("查" if t.get("kind") == "split" else "写")


# ---------- 存取 ----------

def save():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(S, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def save_usage():
    tmp = USAGE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(U, f, ensure_ascii=False, indent=1)
    os.replace(tmp, USAGE_FILE)


def save_chat():
    tmp = CHAT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(CHAT, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CHAT_FILE)


def load():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            S.update(json.load(f))
    if os.path.exists(USAGE_FILE):
        with open(USAGE_FILE, encoding="utf-8") as f:
            U.update(json.load(f))
    if os.path.exists(CHAT_FILE):
        with open(CHAT_FILE, encoding="utf-8") as f:
            CHAT.update(json.load(f))
    CHAT["queue"] = []
    CHAT["chain_count"] = 0
    CHAT.setdefault("sessions", {})
    CHAT.setdefault("messages", [])
    CHAT.setdefault("project", CFG["默认项目文件夹"])
    S.setdefault("outside", {})
    for group in (S["tasks"], S["outside"].values()):
        for card in group:
            if "status" in card:
                card["status"] = normalize_wait_status(card["status"], legacy=True)
    S["agents_on"] = {k: S["agents_on"].get(k, True) for k in KEYS}
    for k in KEYS:
        U["tokens"].setdefault(k, {})
    # 大活和等主管答问的任务单由存档中的 lead_req 接续。
    for t in S["tasks"]:
        if t["kind"] == "lead":
            sync_watch_clock(t)
        if t["kind"] in ("work", "lead") and t["status"] == "排队":
            k = t["agent"]
            if k not in ADAPTERS:
                stop_task(t, "设置里没有 agent %s，任务无法继续" % k)
            elif t["kind"] == "work" and not can_do(k):
                stop_task(t, work_role_error(k))
            elif t["kind"] == "lead" and not can_role(k, "主管"):
                stop_task(t, lead_role_error(k))
        if t["kind"] in ("split", "lead") or t["status"] != "进行中":
            continue
        if t.get("phase") == "ask" and lead_parent(t):
            continue
        end_task(t, "出错", "中控关闭时它还在跑，已中断")
    save()
    save_chat()


def ev_path(kind, i):
    return os.path.join(LOGS, "%s-%s.jsonl" % (kind, i))


def get_events(kind, i):
    key = (kind, i)
    if key not in EVENTS:
        lst = []
        p = ev_path(kind, i)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        lst.append(json.loads(line))
                    except Exception:
                        pass
        EVENTS[key] = lst
    return EVENTS[key]


def add_event(kind, i, who, e):
    e = dict(e)
    e["w"] = who
    e["x"] = redact(e.get("x") or "")[:8000]
    get_events(kind, i).append(e)
    with open(ev_path(kind, i), "a", encoding="utf-8") as f:
        f.write(json.dumps(e, ensure_ascii=False) + "\n")


OUTSIDE_BUSY_PREFIX = "工作进度里有人占着："
_PROGRESS_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?=[\s|])")
_PROGRESS_PATH_RE = re.compile(r"(?<![A-Za-z])([A-Za-z]:\\[^\s/（]+)")
_PROGRESS_CACHE = {"key": None, "records": []}


def progress_end_status(task_status):
    return "完成" if task_status == "完成" else "中断"


def progress_project(t):
    if t.get("kind") == "split":      # 旧版的拆分任务
        return t["project"] + "（拆分）"
    if t.get("kind") == "lead":       # 大活的主管只读，按只读的活记
        return t["project"] + "（大活）"
    return t["project"]


def parse_progress_records(raw):
    text = (raw or b"").decode("utf-8", "replace").lstrip("\ufeff")
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not _PROGRESS_DATE_RE.match(s):
            continue
        parts = [x.strip() for x in s.split("|", 4)]  # 说明里带竖线的旧记录也要认
        if len(parts) != 5 or not parts[1] or not parts[2] or not parts[3]:
            continue
        out.append({"time": parts[0], "who": parts[1], "project": parts[2], "status": normalize_wait_status(parts[3]), "desc": parts[4]})
    return out


def progress_record_folder(proj_str, project_defs=None):
    s = (proj_str or "").strip()
    if not s:
        return None
    if re.match(r"[A-Za-z]:\\", s):  # 整栏就是路径：允许带空格，去掉「（调研）」这类后缀
        return s.split("（", 1)[0].strip() or None
    m = _PROGRESS_PATH_RE.search(s)
    if m:
        return m.group(1)
    defs = PROJECT_DEFS if project_defs is None else project_defs
    pairs = []
    for d in defs:
        nm = str(d.get("name") or d.get("名字") or "")
        fd = d.get("folder") or d.get("文件夹") or ""
        if nm and fd:
            pairs.append((nm, fd))
    pairs.sort(key=lambda x: len(x[0]), reverse=True)
    for nm, fd in pairs:
        if s.startswith(nm):
            return fd
    return None


def find_outside_holder(records, folder, project_defs=None):
    latest = {}
    for rec in records:
        if rec["who"].endswith("(中控)"):
            continue
        proj = rec["project"]
        if not proj or proj.endswith("）"):
            continue
        latest.pop(proj, None)
        latest[proj] = rec
    for rec in reversed(list(latest.values())):
        if rec["status"] not in ("开始", "待检查"):
            continue
        rec_folder = progress_record_folder(rec["project"], project_defs)
        if rec_folder and overlap(rec_folder, folder):
            return rec
    return None


def load_progress_records(path=None):
    p = path or CFG["工作进度文件"]
    if not p:
        return []
    try:
        st = os.stat(p)
        key = (p, st.st_mtime_ns, st.st_size)
        if _PROGRESS_CACHE["key"] == key:
            return _PROGRESS_CACHE["records"]
        with open(p, "rb") as f:
            raw = f.read()
        recs = parse_progress_records(raw)
        _PROGRESS_CACHE["key"] = key
        _PROGRESS_CACHE["records"] = recs
        return recs
    except Exception as ex:
        _PROGRESS_CACHE["key"] = None
        log("读工作进度失败：%s" % ex)
        return []


def outside_project_busy(folder, path=None, project_defs=None):
    return find_outside_holder(load_progress_records(path), folder, project_defs)


def append_progress_line(p, line, wait_timeout=5.0, stale_sec=60.0, retry_sec=0.1):
    lock_path = p + ".lock"
    got = False
    deadline = time.monotonic() + wait_timeout
    while True:
        try:
            os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            got = True
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > stale_sec:
                    os.remove(lock_path)
            except OSError:
                pass
        except PermissionError:
            pass
        except OSError:
            break
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(retry_sec, rem))
    if not got:
        log("没拿到进度锁，直接写了")
    try:
        data = b""
        if os.path.exists(p):
            with open(p, "rb") as f:
                data = f.read()
        nl = "\r\n" if b"\r\n" in data else "\n"
        pre = "" if (not data or data.endswith(b"\n")) else nl
        with open(p, "ab") as f:
            f.write((pre + line + nl).encode("utf-8"))
    except Exception as ex:
        log("写工作进度失败：%s" % ex)
    finally:
        if got:
            try:
                os.remove(lock_path)
            except OSError:
                pass
    return got


def progress(k, project, status, desc):
    if not CFG["工作进度文件"]:
        return
    desc = re.sub(r"\s+", " ", desc or "").strip()
    if len(desc) > 60:
        desc = desc[:60] + "…"
    line = "%s | %s(中控) | %s | %s | %s" % (
        time.strftime("%Y-%m-%d %H:%M"),
        name(k).replace("|", "/"),
        ("%s" % project).replace("|", "/"),
        user_text(status) if status == "等你定" else status,
        desc.replace("|", "｜"),
    )
    append_progress_line(CFG["工作进度文件"], line)


def record_usage(k, st):
    if not ADAPTERS[k].has_usage or (is_chat(k) and st.get("usage") is None):
        return
    i, o = ADAPTERS[k].usage_tokens(st.get("usage"))
    day = datetime.date.today().isoformat()
    rec = U["tokens"][k].setdefault(day, {"in": 0, "out": 0, "runs": 0})
    rec["in"] += i
    rec["out"] += o
    rec["runs"] += 1
    if st.get("rate"):
        U["rate"][k] = {"data": st["rate"], "at": now()}
    save_usage()


# ---------- 改动：git diff 或快照 ----------

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", ".idea", ".vs"}
MAX_FILE = 512 * 1024
MAX_FILES = 3000


def walk_files(root):
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d.lower() not in SKIP_DIRS and d.lower() not in FORBID_NAMES
                  and not forbidden_reason(os.path.join(dp, d))]
        for fn in fns:
            out.append(os.path.relpath(os.path.join(dp, fn), root))
            if len(out) >= MAX_FILES:
                return out
    return out


def git(proj, *args):
    r = subprocess.run(["git", "-c", "core.quotepath=false", "-C", proj] + list(args),
                       capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=60)
    return r.returncode, r.stdout.decode("utf-8", "replace")


def read_text(p, limit=60000):
    try:
        with open(p, "rb") as f:
            b = f.read(limit + 1)
    except Exception:
        return None
    if b"\x00" in b[:8000]:
        return None
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        s = b.decode("gbk", "replace")
    return s if len(b) <= limit else s + "\n…（截断）"


def make_baseline(t):
    proj = t["project"]
    try:
        rc, _ = git(proj, "rev-parse", "--show-toplevel")
        if rc == 0:
            rc2, head = git(proj, "rev-parse", "HEAD")
            if rc2 == 0:
                _, stash = git(proj, "stash", "create")   # 不改工作区，只记下当前状态
                _, ut = git(proj, "ls-files", "--others", "--exclude-standard", "--", ".")
                return {"type": "git", "base": stash.strip() or head.strip(), "untracked": ut.splitlines()}
    except Exception as ex:
        log("git 基线失败：%s" % ex)
    dest = os.path.join(SNAP, str(t["id"]))
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest, exist_ok=True)
    idx = {}
    for rel in walk_files(proj):
        src = os.path.join(proj, rel)
        try:
            stt = os.stat(src)
        except OSError:
            continue
        idx[rel] = [stt.st_size, stt.st_mtime]
        if stt.st_size <= MAX_FILE:
            d = os.path.join(dest, rel)
            os.makedirs(os.path.dirname(d), exist_ok=True)
            try:
                shutil.copy2(src, d)
            except OSError:
                pass
    with open(os.path.join(SNAP, "%s.json" % t["id"]), "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False)
    return {"type": "snap"}


def new_file_diff(rel, path):
    s = read_text(path, 20000)
    if s is None:
        return "新文件 %s（二进制或读不了，不显示内容）" % rel
    return "".join(difflib.unified_diff([], s.splitlines(True), "/dev/null", "b/" + rel))


def _diff_stats(diff_text):
    add = del_ = 0
    for line in (diff_text or "").splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            add += 1
        elif line.startswith("-"):
            del_ += 1
    return add, del_


def _parse_git_chunks(d):
    files = []
    if not (d or "").strip():
        return files
    chunks = re.split(r"(?m)^(?=diff --git )", d.strip())
    for ch in chunks:
        ch = ch.strip()
        if not ch:
            continue
        m = re.match(r"^diff --git a/(.*?) b/(.*?)$", ch.splitlines()[0])
        rel = m.group(2) if m else "未知文件"
        if "\nnew file mode " in ch or "\n--- /dev/null" in ch:
            st = "新增"
        elif "\ndeleted file mode " in ch or "\n+++ /dev/null" in ch:
            st = "删除"
        else:
            st = "修改"
        add, del_ = _diff_stats(ch)
        files.append({"path": rel, "status": st, "add": add, "del": del_, "diff": redact(ch[:12000])})
    return files


def compute_diff_files(t):
    proj = t["project"]
    b = t.get("baseline") or {}
    files = []
    if b.get("type") == "git":
        kind = "git diff"
        _, d = git(proj, "diff", "-U3", b["base"], "--", ".")
        files.extend(_parse_git_chunks(d))
        _, ut = git(proj, "ls-files", "--others", "--exclude-standard", "--", ".")
        for rel in ut.splitlines():
            if rel not in b["untracked"]:
                df = new_file_diff(rel, os.path.join(proj, rel))
                add, del_ = _diff_stats(df)
                files.append({"path": rel, "status": "新增", "add": add, "del": del_, "diff": redact(df[:12000])})
    else:
        kind = "开始前快照对比"
        dest = os.path.join(SNAP, str(t["id"]))
        try:
            with open(os.path.join(SNAP, "%s.json" % t["id"]), encoding="utf-8") as f:
                idx = json.load(f)
        except Exception:
            idx = {}
        cur = walk_files(proj)
        for rel in sorted(set(cur) | set(idx)):
            src = os.path.join(proj, rel)
            old = os.path.join(dest, rel)
            if rel not in idx:
                df = new_file_diff(rel, src)
                add, del_ = _diff_stats(df)
                files.append({"path": rel, "status": "新增", "add": add, "del": del_, "diff": redact(df[:12000])})
            elif rel not in cur:
                files.append({"path": rel, "status": "删除", "add": 0, "del": 0, "diff": "删除了 %s" % rel})
            else:
                try:
                    stt = os.stat(src)
                except OSError:
                    continue
                if [stt.st_size, stt.st_mtime] == idx[rel]:
                    continue
                a, c = read_text(old), read_text(src)
                if a is None or c is None:
                    files.append({"path": rel, "status": "修改", "add": 0, "del": 0,
                                  "diff": "改了 %s（太大或二进制，不显示内容）" % rel})
                else:
                    df = "".join(difflib.unified_diff(a.splitlines(True), c.splitlines(True), "a/" + rel, "b/" + rel))
                    add, del_ = _diff_stats(df)
                    files.append({"path": rel, "status": "修改", "add": add, "del": del_, "diff": redact(df[:12000])})
    return kind, files


def refresh_diff_cache(t):
    if t.get("kind") != "work" or not t.get("baseline"):
        return
    try:
        kind, files = compute_diff_files(t)
        t["diff_cache"] = {"kind": kind, "files": files}
    except Exception as ex:
        log("计算diff失败：%r" % ex)


def compute_diff(t):
    kind, files = compute_diff_files(t)
    text = "\n".join(f["diff"] for f in files if f.get("diff") and f["diff"].strip()).strip() or "（没有发现文件改动）"
    if len(text) > 40000:
        text = text[:40000] + "\n…（太长，后面省略，请自己去看文件）"
    return kind, redact(text)


# ---------- 提示词 ----------

def header(k, project, readonly):
    chat = is_chat(k)
    lines = []
    if CFG["AGENTS文件"] and not chat:
        lines.append("先读 %s。" % CFG["AGENTS文件"])
    lines.append("你是%s，这是用户的中控派给你的活。" % name(k))
    if chat:
        lines.append("这次只读：不要创建、修改、删除任何文件。")
    elif readonly:
        lines.append("这次只读：不要创建、修改、删除任何文件。项目文件夹：%s" % project)
    else:
        lines.append("只能修改这个项目文件夹里的文件：%s" % project)
    if not chat:
        nope = list(CFG["不能碰的地方"]) + ["任何名为 %s 的文件夹" % n for n in CFG.get("不能碰的文件夹名", ["secrets"])]
        if nope:
            lines.append("不能碰的地方（不读、不写、不列目录、不用命令去碰）：%s。" % "、".join(nope))
    if CFG["工作进度文件"]:
        lines.append("%s 由中控代写，你不用写。" % os.path.basename(CFG["工作进度文件"]))
    return "\n".join(lines)


def prompt_with_opening(k, opening, body, *, context="", file_root=None, next_body=None):
    if not is_chat(k):
        return opening + context + body

    def prepare(resuming):
        if resuming:
            return body if next_body is None else next_body
        # ChatJob 在工作线程加载历史，再决定是否需要扫描项目。
        files = ""
        if file_root is not None:
            files = "\n项目文件清单（相对路径和大小）：\n" + project_file_list(file_root)
        return opening + files + context + body
    return prepare


def work_prompt(t):
    s = header(t["agent"], t["project"], False) + "\n\n任务要求：\n" + t["prompt"]
    p = lead_parent(t)
    if p:
        s += ("\n\n这是%s（主管）派的第 %s 张任务单。卡住了就单独写一行「【要问】问题」，%s会回答。"
              % (name(p["lead"]), child_no(p, t), name(p["lead"])))
    return s + "\n\n做完后用一两句话说明你做了什么。"


def can_resume(k, session):
    return bool(session and ADAPTERS[k].resumes)


def work_context(t):
    return "\n\n原任务要求：\n%s\n\n做方上一轮的说明：\n%s" % (t["prompt"], t.get("last_reply") or "（无）")


def followup_header(t):
    k = t["agent"]
    h = header(k, t["project"], False)
    if not can_resume(k, t.get("session")):
        h += work_context(t)
    return h


def review_prompt(t, kind, diff):
    r = t["reviewer"]
    h = header(r, t["project"], True)
    if t["round"] == 0:
        body = ("现在请你检查%s做完的一个任务。\n\n原要求：\n%s\n\n%s的说明：\n%s\n\n改动（%s）：\n```diff\n%s\n```\n"
                % (name(t["agent"]), t["prompt"], name(t["agent"]), t.get("last_reply") or "（无）", kind, diff))
    else:
        if is_chat(r) or not can_resume(r, t.get("reviewer_session")):
            h += "\n\n原任务要求：\n" + t["prompt"]
            last = next((x["text"] for x in reversed(t["reviews"]) if x["type"] == "检查" and x["who"] == r), None)
            if last is not None:
                h += "\n\n你上一轮的检查意见：\n" + last
        body = ("%s已经回应了你上次提的问题。它的回应：\n%s\n\n现在的全部改动（%s）：\n```diff\n%s\n```\n请再检查一次。\n"
                % (name(t["agent"]), t.get("last_reply") or "（无）", kind, diff))
    rule = "\n请给出问题列表，每条一行，以「- 」开头，只写真正需要改的。如果没有需要改的问题，第一行只写「无问题」。"
    return prompt_with_opening(r, h, "\n\n" + body + rule)


def respond_prompt(t):
    last = [x for x in t["reviews"] if x["type"] == "检查"][-1]
    return (followup_header(t) +
            "\n\n%s检查了你刚才做的活，提出这些问题（第%s轮）：\n%s\n\n请逐条回应：该改的就改（仍然只能改项目文件夹），不同意的说明理由。最后简短总结。"
            % (name(last["who"]), t["round"], last["text"]))


# ---------- 大活：叫主管用的提示词 ----------

LEAD_RULE = "事关上线、发布、推送、花钱、删项目以外东西的，一律 escalate。"


def doers(t):
    """大活可以分给谁：开着、能当做方、不是主管自己。"""
    members = t.get("pair_doers")
    return [k for k in KEYS if k != t["lead"] and can_do(k) and S["agents_on"].get(k)
            and (members is None or k in members)]


def project_file_list(root):
    def blocked(path):
        return forbidden_reason(path, include_ancestors=False)

    if blocked(root):
        return "（没有可列出的文件）"
    root = os.path.realpath(root)
    if blocked(root):
        return "（没有可列出的文件）"

    def local_stat(path):
        try:
            info = os.lstat(path)
        except OSError:
            return None
        # 不沿符号链接或 Windows 联接点进入另一个位置。
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        return info

    rows = []
    for folder, dirs, names in os.walk(root):
        for filename in sorted(names):
            path = os.path.join(folder, filename)
            if blocked(path):
                continue
            info = local_stat(path)
            if not info or not stat.S_ISREG(info.st_mode):
                continue
            rows.append("%s  %s 字节" % (os.path.relpath(path, root), info.st_size))
            if len(rows) == 300:
                return "\n".join(rows + ["还有更多没列。"])
        dirs[:] = [d for d in sorted(dirs) if not d.startswith(".")
                   and d.lower() not in ("node_modules", "__pycache__")
                   and not blocked(os.path.join(folder, d))
                   and local_stat(os.path.join(folder, d)) is not None]
    return "\n".join(rows) or "（没有可列出的文件）"


def lead_prompt(t, body, *, file_list=False, context=""):
    intro = (header(t["lead"], t["project"], True) +
             "\n\n你是这件大活的主管。你全程只读，也不直接叫别的 agent：每到一个节点，中控把情况发给你，你回一个决定，中控照着执行。"
             "\n\n大活目标：\n" + t["prompt"])
    if file_list and is_chat(t["lead"]):
        intro += "\n\n你看不到文件内容，需要看哪个文件就在任务单里让做方去看并在交接里说明。"
    return prompt_with_opening(t["lead"], intro, body, context=context,
                               file_root=t["project"] if file_list else None)


def lead_plan_format(t, limit):
    ds = doers(t)
    who = "、".join("%s=%s" % (k, name(k)) for k in ds) or "没有开着的其他 agent"
    tip = ("分工参考 %s 里的分工表。" % os.path.basename(CFG["AGENTS文件"])) if CFG["AGENTS文件"] and not is_chat(t["lead"]) else ""
    return ("最多 %s 张，可以分给：%s。不能分给你自己。%s\n"
            'items 格式：[{"agent": "%s", "title": "一句话标题", "prompt": "任务单正文：做什么、怎么算做完、不能碰哪里"}]'
            % (limit, who, tip, ds[0] if ds else ""))


def talk_history(t):
    rows = ["[%s] %s：%s" % (m["time"], "用户" if m["who"] == "user" else "主管", m["text"])
            for m in t.get("talk", [])]
    return "\n\n和用户的对话：\n" + ("\n".join(rows) or "（暂无）")


def new_talk_prompt(t):
    messages = [m["text"] for m in t.get("talk", [])[t.get("talk_seen", 0):] if m["who"] == "user"]
    return "\n\n本次要处理的用户消息：\n" + ("\n".join(messages) or "（暂无）")


def plan_prompt(t):
    can_ask = t.get("lead_questions", 0) < LEAD_MAX_QUESTIONS
    ask = ('可以先问：{"action": "ask", "text": "要问用户的话"}。'
           if can_ask else "这次必须给出方案，把还不确定的地方写进方案说明。")
    read_rule = ("能从项目文件里看出来的自己看，不问。" if not is_chat(t["lead"])
                 else "需要文件内容时按上面的说明交给做方。")
    body = (new_talk_prompt(t) +
            "\n\n先和用户商量怎么做。只问会影响怎么做的问题，" + read_rule +
            "\n任务单按顺序执行，前一张经过检查和验收才做下一张。"
            "\n只回一个 JSON 对象。%s\n"
            '给方案：{"action": "plan", "text": "方案说明", "items": [...]}。\n%s'
            % (ask, lead_plan_format(t, initial_item_limit(t))))
    return lead_prompt(t, body, file_list=True, context=talk_history(t))


def talk_prompt(t, stage):
    if stage == "final":
        choices = ('也可以接着派新单：{"action": "plan", "text": "给用户的说明", "items": [...]}。\n'
                   + lead_plan_format(t, lead_item_limit(t)))
    else:
        choices = ('也可以调整：{"action": "adjust", "text": "给用户的说明", '
                   '"cancel": [仍在排队的任务单编号], "add": [...], '
                   '"say": {"child": 正在干活的任务单编号, "text": "给做方的话"}}。'
                   "cancel、add、say 都可省略。\n" + lead_plan_format(t, lead_items_left(t)))
    body = (new_talk_prompt(t) +
            "\n\n现在的任务单：\n" + (lead_child_report(t) or "（暂无）") +
            '\n\n只回一个 JSON 对象。只回答：{"action": "reply", "text": "给用户的回答"}。\n'
            + choices)
    return lead_prompt(t, body, file_list=True, context=talk_history(t))


def answer_prompt(t, c, q):
    body = (("\n\n第 %s 张任务单（做方：%s）：\n%s\n\n做方卡住了，问：\n%s\n\n做方最后说的话：\n%s\n\n"
             % (child_no(t, c), name(c["agent"]), c["prompt"], q or "（没写问题原文）", c.get("last_reply") or "（无）")) +
            "请决定：你来回答，还是交给用户定。最后给一个 JSON 代码块，二选一：\n"
            "```json\n{\"action\": \"answer\", \"text\": \"给做方的回答\"}\n```\n"
            "```json\n{\"action\": \"escalate\", \"reason\": \"为什么要交给用户定\"}\n```\n" + LEAD_RULE)
    return lead_prompt(t, body, file_list=True)


def accept_prompt(t, c, why, kind, diff):
    revs = "\n\n".join("【第%s轮 · %s · %s】\n%s" % (r["round"], name(r["who"]), r["type"], r["text"])
                       for r in c.get("reviews") or []) or "（没有检查意见）"
    body = (("\n\n第 %s 张任务单（做方：%s）做完了，检查情况：%s。请你验收。"
             "\n\n任务单：\n%s\n\n%s最后的说明：\n%s\n\n改动（%s）：\n```diff\n%s\n```\n\n检查意见：\n%s\n\n"
             % (child_no(t, c), name(c["agent"]), why, c["prompt"], name(c["agent"]), c.get("last_reply") or "（无）",
                kind, diff, revs)) +
            "最后给一个 JSON 代码块，三选一：\n"
            "```json\n{\"action\": \"accept\", \"note\": \"一句话说明\"}\n```\n"
            "```json\n{\"action\": \"redo\", \"note\": \"要改什么（会原样交给做方）\"}\n```\n"
            "```json\n{\"action\": \"escalate\", \"reason\": \"为什么要交给用户定\"}\n```\n" + LEAD_RULE)
    return lead_prompt(t, body)


def lead_child_report(t):
    rows = []
    for n, cid in enumerate(t.get("children") or [], 1):
        c = find_task(cid)
        if c:
            status, step = c["status"], child_step(c)
            if step != status:
                status += " / " + step
            original_note = c.get("original_note", c.get("note"))
            note = "（%s）" % original_note if original_note else ""
            rows.append("第 %s 张 任务#%s「%s」（%s）：%s%s\n做方最后的说明：%s" % (
                n, c["id"], c["title"], name(c["agent"]), status, note,
                runner.short(c.get("last_reply") or "（无）", 1500)))
    return "\n\n".join(rows)


def summary_prompt(t):
    return lead_prompt(t, "\n\n任务单都结束了：\n\n" + lead_child_report(t) +
                       "\n\n请写一段给用户看的总结：做成了什么、哪些没做、有什么要用户留意的。直接写正文，不用 JSON。")


def watch_next_prompt(t):
    at_limit = watch_limit_reason(t, next_round=True)
    limit = WATCH_MAX_ITEMS if at_limit else lead_items_left(t)
    renewal = "\n如需继续，给出续额后要做的任务单，用户同意续额后再分派。" if at_limit else ""
    body = ("\n\n已有任务单及结果：\n" + lead_child_report(t) +
            '\n\n本轮已结束。只回一个 JSON 对象：{"action": "done", "text": "给用户的总结"}，'
            '或 {"action": "more", "text": "本轮小结和还要做什么、为什么", "items": [...]}。\n'
            + lead_plan_format(t, limit) + renewal)
    return lead_prompt(t, body, file_list=True, context=talk_history(t))


def disc_prompt(d, k, rnd):
    names = "、".join(name(x) for x in d["agents"])
    hist = "\n\n".join("【第%s轮 · %s】\n%s" % (s["round"], name(s["who"]), s["text"]) for s in d["speeches"]) or "（还没有人发言，你先说）"
    return (header(k, d["project"], True) +
            "\n\n这是一次讨论，参与者按顺序：%s，共 %s 轮。讨论时只读。\n\n话题：\n%s\n\n目前的发言：\n%s\n\n现在是第 %s 轮，轮到你（%s）。请简洁地发言，可以回应前面的人。"
            % (names, d["rounds"], d["topic"], hist, rnd, name(k)))


def _json_values(text, *, allow_list=False):
    """在回复里找 JSON。先找代码块，一个都没有再找裸写的，按出现顺序返回。"""
    text = text or ""
    types = (dict, list) if allow_list else dict
    found = []
    for b in re.findall(r"```(?:json)?\s*(.*?)```", text, re.S):
        try:
            v = json.loads(b)
        except ValueError:
            continue
        if isinstance(v, types):
            found.append(v)
    if found:
        return found
    dec = json.JSONDecoder()
    opener = re.compile(r"[\[{]" if allow_list else "{")
    pos = 0
    while match := opener.search(text, pos):
        try:
            v, pos = dec.raw_decode(text, match.start())
        except ValueError:
            pos = match.end()
            continue
        found.append(v)
    return found


def plan_item(item, allowed):
    if not isinstance(item, dict) or item.get("agent") not in allowed:
        return None
    prompt = item.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    prompt = prompt.strip()
    title = item.get("title")
    return {"agent": item["agent"], "title": (title.strip() if isinstance(title, str) else "") or title_of(prompt),
            "prompt": prompt}


def lead_items(arr, lead, allowed, limit):
    """筛掉不可分派的任务单，保留顺序并说明丢弃原因。"""
    items, mine, off, outside, invalid = [], 0, 0, 0, 0
    ineligible = {}
    if not isinstance(arr, list):
        return [], [user_text("任务单列表格式不对")]
    for x in arr:
        item = plan_item(x, KEYS)
        if not item:
            invalid += 1
        elif item["agent"] == lead:
            mine += 1
        elif not can_do(item["agent"]):
            k = item["agent"]
            ineligible[k] = ineligible.get(k, 0) + 1
        elif not S["agents_on"].get(item["agent"]):
            off += 1
        elif item["agent"] not in allowed:
            outside += 1
        else:
            items.append(item)
    notes = []
    if mine:
        notes.append(user_text("丢掉 %s 项派给主管自己的", mine))
    for k, count in ineligible.items():
        notes.append(user_text("丢掉 %s 项：%s", count, work_role_error(k)))
    if off:
        notes.append("丢掉 %s 项派给已关闭 agent 的" % off)
    if outside:
        notes.append(user_text("丢掉 %s 项派给搭档名单以外做方的", outside))
    if invalid:
        notes.append(user_text("丢掉 %s 张格式不对或做方编号不对的任务单", invalid))
    if len(items) > limit:
        notes.append(user_text("超过 %s 张的上限，丢掉后面 %s 项", limit, len(items) - limit))
    return items[:limit], notes


_DECISION_FIELDS = {"redo": "note", "accept": "note", "escalate": "reason"}
_OPTIONAL_DECISION_TEXT = {"plan", "more", "done", "adjust", "reply"}


def parse_decision(text, actions):
    """主管的决定 -> {"action": ..., ...}；解析不出来返回 None。取最后一个能用的。"""
    for d in reversed(_json_values(text, allow_list="plan" in actions)):
        if isinstance(d, list):
            if any(plan_item(item, KEYS) for item in d):
                return {"action": "plan", "text": "", "items": d}
            continue
        a = d.get("action")
        if a == "ok" and a in actions:
            return d
        if a in actions:
            field = _DECISION_FIELDS.get(a, "text")
            value = d.get(field, "")
            if isinstance(value, str) and (a == "accept" or a in _OPTIONAL_DECISION_TEXT or value.strip()):
                return {**d, field: value}
    return None


def no_issue(text):
    for line in (text or "").splitlines():
        s = re.sub(r"[\s*#>`「」\"'：:。.!！-]", "", line)
        if s:
            return s.startswith("无问题") or s.startswith("没有问题")
    return False


# ---------- 跑任务 ----------

def find_task(i):
    for t in S["tasks"]:
        if t["id"] == i:
            return t
    return None


def find_disc(i):
    for d in S["discussions"]:
        if d["id"] == i:
            return d
    return None


def running_for(kind, i):
    return [(k, r) for k, r in RUNNING.items() if r["ref"][0] == kind and r["ref"][1] == i]


def project_busy(t):
    for o in S["tasks"]:
        if o is not t and o["kind"] == "work" and o["status"] in ("进行中", "等检查") and overlap(o["project"], t["project"]):
            return True
    return False


def start_job(k, mode, prompt, cwd, model, session, ref, done):
    kind, i, label = ref
    who = name(k)
    box = {}

    def on_event(e):
        if kind == "chat":
            return
        with L:
            add_event(kind, i, who, e)

    def on_done(st):
        with L:
            if RUNNING.get(k, {}).get("job") is box.get("job"):
                RUNNING.pop(k, None)
            job = box["job"]
            record_usage(k, st)
            if kind != "chat":
                if st.get("ok"):
                    S["agent_err"].pop(k, None)
                    add_event(kind, i, who, runner.ev("信息", "%s 结束" % label))
                elif not job.stopped:
                    S["agent_err"][k] = st.get("error") or "出错"
                    add_event(kind, i, who, runner.ev("错误", "%s 出错：%s" % (label, st.get("error"))))
                else:
                    add_event(kind, i, who, runner.ev("信息", "%s 已停止" % label))
            elif st.get("ok"):
                S["agent_err"].pop(k, None)
            elif not job.stopped:
                S["agent_err"][k] = st.get("error") or "出错"
            try:
                done(st, job)
            except Exception as ex:
                log("回调出错：%r" % ex)
            save()

    job_args = (ADAPTERS[k], mode, prompt, cwd, model, session, on_event, on_done)
    job = runner.ChatJob(*job_args, data_dir=DATA) if is_chat(k) else runner.Job(*job_args)
    box["job"] = job
    RUNNING[k] = {"job": job, "ref": ref, "since": time.time()}
    if kind != "chat":
        add_event(kind, i, who, runner.ev("开始", "%s（%s，%s）" % (label, model, "只读" if mode == "readonly" else "可改项目文件夹")))
    try:
        job.start()
    except Exception as ex:
        job.st.update(ok=False, error="启动失败：%s" % ex)
        on_done(job.st)


def set_task_note(t, note, original_note=None):
    t["note"] = note
    if t.get("parent") and original_note is not None and original_note != note:
        t["original_note"] = original_note
    else:
        t.pop("original_note", None)


def to_owner(t, note, original_note=None, *, announce=True):
    t["status"] = "等你定"
    t["phase"] = None
    set_task_note(t, note, original_note)
    sync_watch_clock(t if t["kind"] == "lead" else lead_parent(t))
    refresh_diff_cache(t)
    if t.get("progress_open") and t["kind"] != "lead":   # 大活只记开工和结束两行
        progress(t["agent"], progress_project(t), "等你定", "%s；%s" % (t["title"], note))
        t["progress_open"] = False
    if announce:
        template = "任务#%s「%s」等你定（%s）"
        post_task_event(t, user_text(template, t["id"], t["title"], note), is_decision=True,
                        original_text=user_text(template, t["id"], t["title"],
                                                note if original_note is None else original_note, owner=False))


def end_task(t, status, note, original_note=None):
    was_open = t.get("progress_open")
    t["status"] = status
    t["phase"] = None
    set_task_note(t, note, original_note)
    t["ended"] = now()
    t["pending_say"] = []
    t["progress_open"] = False
    t["asked"] = False
    refresh_diff_cache(t)
    if status in ("完成", "打回") or was_open:
        desc = t["title"] if status == "完成" and not note else "%s；%s" % (t["title"], note)
        progress(t["agent"], progress_project(t), progress_end_status(status), desc)
    if status in ("完成", "打回", "已停止", "出错"):
        template = "任务#%s「%s」%s%s"
        args = (t["id"], t["title"], status)
        original_note = note if original_note is None else original_note
        post_task_event(t, template % (*args, "（%s）" % note if note else ""),
                        original_text=template % (*args, "（%s）" % original_note if original_note else ""))
    if t.get("kind") == "lead":          # 大活结束：收掉未结束的任务单
        t["lead_req"] = None
        if t.get("watch"):
            t["watch_ended"] = watch_now()
        for cid in t.get("children") or []:
            c = find_task(cid)
            if c and c["status"] in ("排队", "进行中", "等检查", "等你定"):
                stop_task(c, user_text("大活%s，跟着停掉", status))
    elif t.get("parent"):
        sync_watch_clock(lead_parent(t))
        child_ended(t)


def start_task(t):
    t["status"] = "进行中"
    t["started"] = now()
    t["progress_open"] = True
    t["asked"] = False
    if (t.get("note") or "").startswith(OUTSIDE_BUSY_PREFIX):
        t["note"] = ""
    if t["kind"] == "lead":
        post_task_event(t, user_text("任务#%s「%s」开始（大活，主管：%s）", t["id"], t["title"], name(t["lead"])))
        progress(t["lead"], progress_project(t), "开始", "大活：" + t["title"])
        t["lead_stage"] = "plan"
        t["lead_req"] = {"type": "plan"}
        start_lead_call(t)
        return
    post_task_event(t, "任务#%s「%s」开始（%s）" % (t["id"], t["title"], name(t["agent"])))
    try:
        t["baseline"] = make_baseline(t)
    except Exception as ex:
        log("快照失败：%r" % ex)
        t["baseline"] = None
    progress(t["agent"], progress_project(t), "开始", t["title"])
    run_phase(t, "work")


def run_phase(t, phase, msg=None):
    if not can_do(t["agent"]):
        to_owner(t, work_role_error(t["agent"]))
        return
    if phase == "work":
        prompt, label = work_prompt(t), "干活"
    elif phase == "followup" and isinstance(msg, dict):    # 主管的回答、转达或打回意见
        p = lead_parent(t)
        who = name(p["lead"]) if p else ""
        if msg.get("kind") == "redo":
            prompt = (followup_header(t) + "\n\n主管%s验收后打回，要你改：\n%s\n\n改完后用一两句话说明你做了什么。"
                      % (who, msg["text"]))
            label = user_text("按主管的意见重做")
        elif msg.get("kind") == "say":
            prompt = followup_header(t) + "\n\n" + user_text("主管转达：\n%s", msg["text"])
            label = user_text("接着主管的转达干")
        else:
            prompt = followup_header(t) + "\n\n主管%s的回答：\n%s" % (who, msg["text"])
            label = user_text("接着主管的回答干")
    elif phase == "followup":
        prompt, label = followup_header(t) + "\n\n用户插话：\n" + msg, user_text("接着你的插话干")
    else:
        prompt, label = respond_prompt(t), "回应检查（第%s轮）" % t["round"]
    t["phase"] = "respond" if phase == "respond" else "work"
    p = lead_parent(t)
    if t["phase"] == "work" and p and p.get("watch"):
        t["watch_since"] = watch_now()
        t["watch_event_at"] = t["watch_run_at"] = len(get_events("task", t["id"]))
    start_job(t["agent"], "work", prompt, t["project"], t["model"], t.get("session"),
              ("task", t["id"], label), lambda st, job: work_done(t, st, job, phase))


def work_done(t, st, job, phase):
    if st.get("session"):
        t["session"] = st["session"]
    if job.stopped or t["status"] not in ("进行中", "等检查"):
        return
    t["last_reply"] = st.get("text") or ""
    if st.get("asked"):
        t["asked"] = True
    if not st.get("ok") and not (st.get("asked") and lead_parent(t)):
        end_task(t, "出错", "出错：%s" % st.get("error"))
        return
    if phase == "respond":
        t["reviews"].append({"round": t["round"], "who": t["agent"], "type": "回应", "text": t["last_reply"]})
        if st.get("asked"):
            on_asked(t, (st.get("question") or "").strip())
            return
        if t["round"] >= MAX_ROUNDS:
            review_finished(t, *owner_texts("已来回 %s 轮，请你定", MAX_ROUNDS))
        else:
            refresh_diff_cache(t)
            t["phase"] = "review"
        return
    if st.get("asked") and (not t["pending_say"] or lead_parent(t)):
        on_asked(t, (st.get("question") or "").strip())
        return
    if t["pending_say"]:
        return   # 还有插话没说，留在进行中
    refresh_diff_cache(t)
    t["status"] = "等检查"
    t["phase"] = "review"
    t["round"] = 0
    r = pick_reviewer(t)
    if not r:
        review_finished(t, "没有别的开着且支持只读的 agent，跳过检查")
    else:
        t["reviewer"] = r
        t["reviewer_session"] = None
        post_task_event(t, "任务#%s「%s」已做完，进入检查（检查者：%s）" % (t["id"], t["title"], name(r)))


def on_asked(t, q):
    """做方提问：大活的任务单先交主管回答，其他的进「等你定」。"""
    p = lead_parent(t)
    if not lead_handles_child(p, t):
        if q:
            to_owner(t, "agent 提问：%s" % q)
        else:
            to_owner(t, *owner_texts("agent 提问，等你定"))
        return
    if t.get("lead_answers", 0) >= LEAD_MAX_ANSWERS:
        to_owner(t, *owner_texts("做方提问：%s；主管已经答了 %s 个问题，交给你定", q or "（没写问题原文）", LEAD_MAX_ANSWERS))
        return
    t["status"] = "进行中"
    t["phase"] = "ask"
    t["asked"] = False
    p["lead_req"] = {"type": "answer", "child": t["id"], "q": q}
    post_task_event(t, user_text("任务#%s「%s」做方提问，先交主管%s回答", t["id"], t["title"], name(p["lead"])))


def review_finished(t, note, original_note=None):
    """检查告一段落：大活的任务单交主管验收，其他的进「等你定」。"""
    p = lead_parent(t)
    if not lead_handles_child(p, t):
        to_owner(t, note, original_note)
        return
    refresh_diff_cache(t)
    t["status"] = "等检查"
    t["phase"] = "accept"
    why = note if original_note is None else original_note
    p["lead_req"] = {"type": "accept", "child": t["id"], "why": why}
    template = "任务#%s「%s」检查完（%s），交主管%s验收"
    post_task_event(t, user_text(template, t["id"], t["title"], note, name(p["lead"])),
                    original_text=user_text(template, t["id"], t["title"], why, name(p["lead"]), owner=False))


def pick_reviewer(t):
    cands = [k for k in KEYS if k != t["agent"] and can_role(k, "检查") and S["agents_on"].get(k)]
    if not cands:
        return None
    pref = t.get("reviewer_pref")
    reviewer = "auto" if pref == "@auto" else pref
    if pref != "auto" and reviewer in cands:
        return reviewer
    for n in range(len(KEYS)):
        idx = (S["rr"] + n) % len(KEYS)
        if KEYS[idx] in cands:
            S["rr"] = idx + 1
            return KEYS[idx]
    return cands[0]


def run_review(t):
    kind, diff = compute_diff(t)
    r = t["reviewer"]
    start_job(r, "readonly", review_prompt(t, kind, diff), t["project"], CFG["agents"][r]["默认模型"],
              t.get("reviewer_session"), ("task", t["id"], "检查（第%s轮）" % (t["round"] + 1)),
              lambda st, job: review_done(t, r, st, job))


def review_done(t, r, st, job):
    if st.get("session"):
        t["reviewer_session"] = st["session"]
    if job.stopped or t["status"] != "等检查":
        return
    if not st.get("ok"):
        to_owner(t, "%s检查时出错：%s" % (name(r), st.get("error")))
        return
    t["round"] += 1
    text = st.get("text") or ""
    t["reviews"].append({"round": t["round"], "who": r, "type": "检查", "text": text})
    if no_issue(text):
        post_task_event(t, "任务#%s「%s」%s检查结论：无问题" % (t["id"], t["title"], name(r)))
        review_finished(t, "%s检查：无问题" % name(r))
    else:
        post_task_event(t, "任务#%s「%s」%s第%s轮检查提出修改意见，交回%s回应" % (t["id"], t["title"], name(r), t["round"], name(t["agent"])))
        t["phase"] = "respond"


# ---------- 大活：主管每到一个节点被叫一次，回一个决定，后台照着执行 ----------

DONE_STATUSES = ("完成", "打回", "已停止", "出错")
TALK_STAGES = ("discuss", "confirm", "run", "blocked", "final", "limit")
LEAD_ACTS = {"plan": "出计划", "answer": "回答", "escalate": "交给你定", "accept": "验收通过", "redo": "打回重做",
             "summary": "写总结", "error": "出错", "bad": "回复解析不出来",
             "peek_ok": "看一眼：继续", "peek_say": "看一眼：转话",
             "peek_interrupt": "看一眼：打断并接着干", "peek_escalate": "看一眼：交给你定"}


def lead_parent(t):
    """这张任务属于哪件大活；不属于（包括旧版拆分出来的）返回 None。"""
    p = find_task(t.get("parent")) if t.get("parent") else None
    return p if p and p.get("kind") == "lead" else None


def child_no(p, c):
    ids = p.get("children") or []
    return ids.index(c["id"]) + 1 if c["id"] in ids else 0


def lead_waits_on_child(p):
    return p["status"] == "等你定" and p.get("lead_stage") == "blocked"


def lead_handles_child(p, c):
    if not p:
        return False
    if p["status"] == "进行中":
        return True
    # 后面的排队任务单被停止时，已经开始的前一张仍能答问和验收。
    return (lead_waits_on_child(p) and
            p["children"].index(c["id"]) < p["children"].index(p["lead_blocked"]))


def child_may_start(t):
    """前面的任务单已完成或经用户跳过，下一张才开始。"""
    p = lead_parent(t)
    if not p:
        return True
    if p["status"] != "进行中" or p.get("lead_stage") != "run" or has_new_talk(p):
        return False
    for cid in p["children"]:
        if cid == t["id"]:
            return True
        c = find_task(cid)
        if c and c["status"] != "完成" and cid not in p["lead_skipped"]:
            return False
    return True


def child_step(c):
    """任务单现在在哪一步（给页面看）。"""
    s = c["status"]
    if s == "进行中":
        return user_text("等主管答问") if c.get("phase") == "ask" else "干活"
    if s == "等检查":
        return "验收" if c.get("phase") == "accept" else "检查"
    return s


def lead_note(p, c, action, text, *, announce=True):
    """记一条主管的决定，并在群聊里发一条系统消息。"""
    p.setdefault("lead_log", []).append({"time": now(), "child": c["id"] if c else None, "action": action, "text": text})
    child = user_text("（任务单#%s）", c["id"]) if c else ""
    if action in ("escalate", "peek_escalate"):
        record_talk(p, "lead", child + text)
    if not announce:
        return
    detail = "，" + runner.short(text, 120) if text else ""
    template = "大活#%s 主管%s%s：%s%s"
    label = LEAD_ACTS.get(action, action)
    args = (p["id"], name(p["lead"]), child)
    post_task_event(p, user_text(template, *args, user_text(label), detail),
                    original_text=user_text(template, *args, label, detail, owner=False))


def has_new_talk(p):
    return any(m["who"] == "user" for m in p.get("talk", [])[p.get("talk_seen", 0):])


def record_talk(p, who, text):
    p.setdefault("talk", []).append({"time": now(), "who": who, "text": text})


def lead_speak(p, action, text, *, is_decision=False):
    record_talk(p, "lead", text)
    lead_note(p, None, action, text, announce=False)
    post_task_event(p, user_text("任务#%s「%s」主管%s：%s", p["id"], p["title"], name(p["lead"]), text),
                    is_decision=is_decision)


def tell_child(p, c, text, *, first=False):
    msg = {"kind": "say", "text": text}
    if first:
        c["pending_say"].insert(0, msg)
    else:
        c["pending_say"].append(msg)
    add_event("task", c["id"], name(p["lead"]), runner.ev("插话", user_text("主管转达：%s", text)))


def initial_item_limit(p):
    return min(LEAD_MAX_ITEMS, WATCH_MAX_ITEMS) if p.get("watch") else LEAD_MAX_ITEMS


def lead_item_limit(p):
    return WATCH_MAX_ITEMS if p.get("watch") else LEAD_MAX_ITEMS


def lead_item_budget_key(p):
    return "watch_budget_items" if p.get("watch") else "lead_budget_items"


def lead_items_left(p):
    used = len(p["children"]) - p.get(lead_item_budget_key(p), 0)
    return max(0, lead_item_limit(p) - used)


def sync_watch_clock(p):
    if not p or p.get("watch_started") is None or p["status"] in DONE_STATUSES:
        return
    waiting = p["status"] == "等你定" or any(
        c and c["status"] == "等你定" for c in map(find_task, p["children"])
    )
    paused = p.get("watch_paused_at")
    if waiting and paused is None:
        p["watch_paused_at"] = watch_now()
    elif not waiting and paused is not None:
        elapsed = max(0, watch_now() - paused)
        p["watch_started"] += elapsed
        p["watch_budget_start"] += elapsed
        del p["watch_paused_at"]


def watch_minutes(p, *, budget=False):
    start = p.get("watch_budget_start" if budget else "watch_started")
    if start is None:
        return 0
    end = p.get("watch_paused_at", p.get("watch_ended"))
    return max(0, int(((watch_now() if end is None else end) - start) / 60))


def watch_limit_reason(p, *, next_round=False):
    if watch_minutes(p, budget=True) >= WATCH_MAX_MINUTES:
        return "盯着最长分钟（%s 分钟）" % WATCH_MAX_MINUTES
    if next_round and p["watch_round"] - p["watch_budget_round"] >= WATCH_MAX_ROUNDS:
        return "盯着最多轮数（%s 轮）" % WATCH_MAX_ROUNDS
    if next_round and not lead_items_left(p):
        return user_text("盯着最多任务单数（%s 张）", WATCH_MAX_ITEMS)
    return None


def watch_limit(p, *, next_round=False):
    reason = watch_limit_reason(p, next_round=next_round)
    if not reason:
        return False
    finished = sum(cid in p["lead_skipped"] or c["status"] in DONE_STATUSES
                   for cid in p["children"] if (c := find_task(cid)))
    p["lead_stage"] = "limit"
    to_owner(p, user_text("达到%s。现在第 %s 轮，已用 %s 分钟，%s/%s 张任务单已处理。通过可再给一份额度。",
                          reason, p["watch_round"], watch_minutes(p), finished, len(p["children"])))
    return True


def start_watch_round(p, items):
    if watch_limit(p, next_round=True):
        p["watch_plan"] = items
        return ["到达本份额度上限，续额后再分派。"]
    limit = lead_items_left(p)
    notes = []
    if len(items) > limit:
        notes.append(user_text("本份额度还可追加 %s 张任务单，丢掉后面 %s 项", limit, len(items) - limit))
    p["watch_round"] += 1
    make_children(p, items[:limit])
    return notes


def renew_watch(p):
    items = p.pop("watch_plan", [])
    queued = not items and any(c and c["status"] == "排队" for c in map(find_task, p["children"]))
    p.update(status="进行中", lead_stage="run", note="")
    sync_watch_clock(p)
    p.update(watch_budget_start=watch_now(), watch_budget_round=p["watch_round"] - int(queued),
             watch_budget_items=len(p["children"]))
    text, original_text = owner_texts("任务#%s「%s」你再给了一份盯着额度", p["id"], p["title"])
    post_task_event(p, text, original_text=original_text)
    if items:
        start_watch_round(p, items)
    else:
        lead_next(p)


def make_children(p, items):
    """按计划建好任务单（都先排队），大活回到进行中。"""
    if p.get("watch") and not p.get("watch_round"):
        started = watch_now()
        p.update(watch_round=1, watch_started=started, watch_budget_start=started,
                 watch_budget_round=0, watch_budget_items=0)
    append_children(p, items)
    p.update(status="进行中", lead_stage="run", note="")
    sync_watch_clock(p)


def append_children(p, items):
    for x in items:
        c = new_task(x["prompt"], p["project"], x["agent"], CFG["agents"][x["agent"]]["默认模型"],
                     p.get("reviewer_pref"), parent=p["id"], title=x.get("title"))
        p["children"].append(c["id"])


def lead_next(p):
    """有任务单失败就等用户决定，所有任务单处理完才总结。"""
    pending = False
    for cid in p["children"]:
        c = find_task(cid)
        if not c or c["status"] == "完成" or cid in p["lead_skipped"]:
            continue
        if c["status"] in DONE_STATUSES:
            if lead_waits_on_child(p) and p["lead_blocked"] == cid:
                return
            p["lead_stage"] = "blocked"
            p["lead_blocked"] = cid
            note = c.get("note")
            original_note = c.get("original_note", note)
            template = "任务单#%s「%s」%s%s，后面的先不开始。通过 = 跳过这张接着做，打回 = 整件大活打回"
            args = (cid, c["title"], c["status"])
            to_owner(p, user_text(template, *args, "（%s）" % note if note else ""),
                     user_text(template, *args, "（%s）" % original_note if original_note else "", owner=False))
            return
        pending = True
    if not pending and not has_new_talk(p) and not p.get("lead_req"):
        if p.get("watch"):
            p["lead_stage"] = "next"
            p["lead_req"] = {"type": "next"}
        else:
            p["lead_stage"] = "summary"
            p["lead_req"] = {"type": "summary"}


def child_ended(c):
    """任务单结束：完成就接着走；打回、出错、已停止就让大活停下等你定。"""
    p = lead_parent(c)
    if not p or (p["status"] != "进行中" and not lead_waits_on_child(p)):
        return
    req = p.get("lead_req")
    if req and req.get("child") == c["id"]:
        p["lead_req"] = None
    lead_next(p)


def start_lead_call(p, *, peek=None):
    """叫主管处理请求（一律只读、接着同一个会话）。调用方保证主管开着且不忙。"""
    req = peek if peek is not None else p.get("lead_req")
    if req is None:
        req = {"type": "talk", "stage": p["lead_stage"]}
    c = find_task(req.get("child")) if req.get("child") else None
    typ = req["type"]
    talk_end = None
    if typ in ("plan", "talk"):
        talk_end = len(p.get("talk", []))
        if typ == "plan" or req["stage"] in ("discuss", "confirm"):
            prompt, label = plan_prompt(p), "出计划"
        else:
            prompt, label = talk_prompt(p, req["stage"]), user_text("回复用户")
    elif typ == "summary":
        prompt, label = summary_prompt(p), "写总结"
    elif typ == "next":
        prompt, label = watch_next_prompt(p), "下一步"
    elif typ == "peek":
        prompt, label = watch_peek_prompt(p, c, req["events"]), user_text("看一眼任务单#%s", c["id"])
    elif typ == "answer" and c and c["status"] == "进行中" and c.get("phase") == "ask":
        prompt, label = answer_prompt(p, c, req.get("q")), user_text("回答任务单#%s的问题", c["id"])
    elif typ == "accept" and c and c["status"] == "等检查" and c.get("phase") == "accept":
        kind, diff = compute_diff(c)
        prompt, label = accept_prompt(p, c, req.get("why") or "", kind, diff), user_text("验收任务单#%s", c["id"])
    else:
        p["lead_req"] = None     # 任务单已经不在等主管了
        return
    start_job(p["lead"], "readonly", prompt, p["project"], p["model"], p.get("lead_session"),
              ("task", p["id"], label), lambda st, job: lead_done(p, req, st, job, talk_end))


def lead_done(p, req, st, job, talk_end=None):
    if st.get("session"):
        p["lead_session"] = st["session"]
    typ = req["type"]
    if typ == "peek":
        watch_peek_done(p, req, st, job)
        return
    if typ == "talk":
        if p["status"] in DONE_STATUSES:
            return
    elif p.get("lead_req") is req:
        p["lead_req"] = None
    else:
        return
    c = find_task(req.get("child")) if req.get("child") else None
    if typ != "talk":
        active = lead_handles_child(p, c) if c else p["status"] == "进行中"
        if not active:
            return
    if talk_end is not None:
        p["talk_seen"] = talk_end
    if job.stopped:
        st = {**st, "ok": False, "error": st.get("error") or "已停止"}
    text = st.get("text") or ""
    p["last_reply"] = text
    if typ == "talk":
        if req["stage"] in ("discuss", "confirm"):
            plan_done(p, c, req, st, text)
        else:
            talk_done(p, req, st, text)
            if p["lead_stage"] in ("run", "blocked"):
                lead_next(p)
        return
    {"plan": plan_done, "answer": answer_done, "accept": accept_done,
     "summary": summary_done, "next": watch_next_done}[typ](p, c, req, st, text)


def plan_done(p, c, req, st, text):
    can_ask = p.get("lead_questions", 0) < LEAD_MAX_QUESTIONS
    actions = ("ask", "plan") if can_ask else ("plan",)
    d = parse_decision(text, actions) if st.get("ok") else None
    if d and d["action"] == "ask":
        p["lead_questions"] = p.get("lead_questions", 0) + 1
        p["lead_stage"] = "discuss"
        question = d["text"].strip()
        lead_speak(p, "ask", question, is_decision=True)
        to_owner(p, question, announce=False)
        return

    allowed = doers(p)
    items, dropped = lead_items(d.get("items"), p["lead"], allowed, initial_item_limit(p)) if d else ([], [])
    drop = "；".join(dropped)
    if not items:
        reason = user_text("没有可用的做方（需要至少一家开着的非主管 agent）") if not allowed else "没解析出计划"
        if not st.get("ok"):
            reason += user_text("；主管出计划时出错：%s", st.get("error"))
        elif not can_ask and parse_decision(text, ("ask",)):
            reason += "；提问已达上限，需要给出方案"
        if drop:
            reason += "（%s）" % drop
        note = reason + "。\n" + user_text("主管原话：") + (text or "（没说话）")
        if p.get("plan_items"):
            note += "\n原方案已保留。"
        else:
            p["plan_items"] = []
        p["lead_stage"] = "confirm"
        lead_speak(p, "bad" if st.get("ok") else "error", note, is_decision=True)
        to_owner(p, note, announce=False)
        return

    p["plan_items"] = items
    waiting = LEAD_CONFIRM or has_new_talk(p)
    explanation = d["text"].strip() + ("\n" + drop if drop else "")
    lead_speak(p, "plan", explanation, is_decision=waiting)
    if waiting:
        p["lead_stage"] = "confirm"
        to_owner(p, "计划已出，请确认\n" + explanation, announce=False)
    else:
        make_children(p, items)
        p["note"] = drop


def talk_done(p, req, st, text):
    final = req["stage"] == "final"
    d = parse_decision(text, ("reply", "plan") if final else ("reply", "adjust")) if st.get("ok") else None
    if not d:
        note = (user_text("主管回复时出错：%s", st.get("error")) if not st.get("ok")
                else user_text("主管的回复解析不出来：%s", text or "（没说话）"))
        lead_speak(p, "error" if not st.get("ok") else "bad", note)
        return

    action = d["action"]
    notes = [d["text"].strip()]
    if action == "adjust":
        notes.extend(adjust_children(p, d))
    elif action == "plan":
        items, dropped = lead_items(d.get("items"), p["lead"], doers(p), lead_item_limit(p))
        notes.extend(dropped)
        if items:
            p[lead_item_budget_key(p)] = len(p["children"])
            if p.get("watch"):
                notes.extend(start_watch_round(p, items))
            else:
                make_children(p, items)
        else:
            notes.append(user_text("没有可追加的任务单"))
    lead_speak(p, action, "\n".join(notes))


def adjust_children(p, d):
    notes = []
    cancel = d.get("cancel", [])
    if not isinstance(cancel, list):
        notes.append(user_text("取消未执行：请给出排队任务单的编号列表"))
    else:
        for cid in cancel:
            c = find_task(cid) if type(cid) is int and cid in p["children"] else None
            if not c or c["status"] != "排队":
                notes.append(user_text("未取消任务单#%s：编号不对或不在排队", cid))
                continue
            p["lead_skipped"].append(cid)
            stop_task(c, user_text("主管按用户的要求取消"), notify_parent=False)
    if "add" in d:
        items, dropped = lead_items(d["add"], p["lead"], doers(p), lead_items_left(p))
        append_children(p, items)
        notes.extend(dropped)
    if "say" in d:
        say = d["say"]
        cid = say.get("child") if isinstance(say, dict) else None
        msg = say.get("text") if isinstance(say, dict) else None
        c = find_task(cid) if type(cid) is int and cid in p["children"] else None
        if c and c["status"] == "进行中" and c["phase"] == "work" and isinstance(msg, str) and msg.strip():
            tell_child(p, c, msg.strip())
        else:
            notes.append(user_text("未转话给任务单#%s：编号不对、不在干活或转话内容为空", cid))
    return notes


def answer_done(p, c, req, st, text):
    if not c or c["status"] != "进行中" or c.get("phase") != "ask":
        return
    q = req.get("q") or "（没写问题原文）"
    c["asked"] = True
    if not st.get("ok"):
        lead_note(p, c, "error", st.get("error") or "")
        to_owner(c, user_text("做方提问：%s；主管出错：%s\n主管原话：%s", q, st.get("error"), text or "（没说话）"))
        return
    d = parse_decision(text, ("answer", "escalate"))
    if not d:
        lead_note(p, c, "bad", runner.short(text, 300))
        to_owner(c, user_text("做方提问：%s；主管的回复解析不出来：%s", q, text or "（没说话）"))
        return
    if d["action"] == "escalate":
        reason = str(d.get("reason") or "").strip()
        lead_note(p, c, "escalate", reason)
        to_owner(c, *owner_texts("做方提问：%s；主管交给你定：%s", q, reason or "（没写原因）"))
        return
    ans = str(d["text"]).strip()
    c["lead_answers"] = c.get("lead_answers", 0) + 1
    lead_note(p, c, "answer", ans)
    c["asked"] = False
    c["phase"] = "work"
    c["pending_say"].insert(0, {"kind": "answer", "text": ans})
    add_event("task", c["id"], name(p["lead"]), runner.ev("插话", user_text("主管的回答：") + ans))


def accept_done(p, c, req, st, text):
    if not c or c["status"] != "等检查" or c.get("phase") != "accept":
        return
    if not st.get("ok"):
        lead_note(p, c, "error", st.get("error") or "")
        to_owner(c, user_text("主管验收时出错：%s", st.get("error")))
        return
    d = parse_decision(text, ("accept", "redo", "escalate"))
    if not d:
        lead_note(p, c, "bad", runner.short(text, 300))
        to_owner(c, user_text("主管验收的回复解析不出来：%s", runner.short(text, 300) or "（没说话）"))
        return
    a = d["action"]
    if a == "accept":
        note = str(d.get("note") or "").strip()
        lead_note(p, c, "accept", note)
        end_task(c, "完成", user_text("主管验收通过") + ("：" + note if note else ""))
        return
    if a == "redo":
        note = str(d["note"]).strip()
        if c.get("redo", 0) >= LEAD_MAX_REDO:
            lead_note(p, c, "escalate", "要打回，但已经打回 %s 轮：%s" % (LEAD_MAX_REDO, note))
            to_owner(c, *owner_texts("主管要打回，但已经打回 %s 轮，交给你定。主管的意见：%s", LEAD_MAX_REDO, note))
            return
        c["redo"] = c.get("redo", 0) + 1
        lead_note(p, c, "redo", note)
        c["status"] = "进行中"
        c["phase"] = "work"
        c["pending_say"].append({"kind": "redo", "text": note})
        add_event("task", c["id"], name(p["lead"]), runner.ev("插话", user_text("主管打回（第%s轮）：%s", c["redo"], note)))
        return
    reason = str(d.get("reason") or "").strip()
    lead_note(p, c, "escalate", reason)
    to_owner(c, *owner_texts("主管交给你定：%s", reason or "（没写原因）"))


def watch_worker(c):
    if c and c["status"] == "进行中" and c["phase"] == "work":
        r = RUNNING.get(c["agent"])
        if r and r["ref"][:2] == ("task", c["id"]) and not r["job"].stopped:
            return r["job"]
    return None


def watch_progress_events(events):
    return [e for e in events if e["k"] not in ("开始", "信息", "插话")]


def watch_peek_prompt(p, c, events):
    rows = [("%s %s" % (e["k"], e["x"]))[:200] for e in events]
    body = ("\n\n正在干活的任务单：\n" + c["prompt"] +
            "\n\n最近的过程事件：\n" + "\n".join(rows) +
            '\n\n只回一个 JSON 对象。正常继续：{"action": "ok"}；'
            '转达一句建议：{"action": "say", "text": "给做方的话"}；'
            '立即打断后让原做方接着干：{"action": "interrupt", "text": "给做方的话"}；'
            '需要用户定：{"action": "escalate", "reason": "原因"}。'
            "\n只在做方改了不该碰的地方，或者明显在同一个问题上打转时使用 interrupt。\n" + LEAD_RULE)
    return lead_prompt(p, body, file_list=True)


def watch_peek_done(p, req, st, job):
    c = find_task(req["child"])
    if p["status"] in DONE_STATUSES:
        return
    d = None
    if not job.stopped and st.get("ok") and watch_worker(c) is req["worker"]:
        d = parse_decision(st.get("text"), ("ok", "say", "interrupt", "escalate"))
    action = d["action"] if d else "ok"
    if action == "ok":
        lead_note(p, c, "peek_ok", "", announce=False)
        return

    text = d["reason" if action == "escalate" else "text"].strip()
    if action != "escalate" and c.get("watch_corrections", 0) >= WATCH_MAX_CORRECTIONS:
        action = "escalate"
        text = user_text("任务单已达到 %s 次纠正上限。主管本次的意见：%s", WATCH_MAX_CORRECTIONS, text)

    lead_note(p, c, "peek_" + action, text, announce=action != "escalate")
    if action == "escalate":
        req["worker"].stop()
        c["asked"] = True
        to_owner(c, *owner_texts("主管查看后交给你定：%s", text))
    else:
        c["watch_corrections"] = c.get("watch_corrections", 0) + 1
        tell_child(p, c, text, first=action == "interrupt")
        if action == "interrupt":
            req["worker"].stop()


def watch_next_done(p, c, req, st, text):
    d = parse_decision(text, ("done", "more")) if st.get("ok") else None
    if d and d["action"] == "done":
        summary_done(p, c, req, st, d["text"])
        return
    if d:
        items, notes = lead_items(d.get("items"), p["lead"], doers(p), WATCH_MAX_ITEMS)
        if items:
            notes.extend(start_watch_round(p, items))
            lead_speak(p, "more", "\n".join([d["text"].strip(), *notes]))
            return
        note = "\n".join([d["text"].strip(), user_text("没有可追加的任务单"), *notes])
    else:
        note = (user_text("主管判断下一步时出错：%s", st.get("error")) if not st.get("ok")
                else user_text("主管的下一步回复解析不出来：%s", text or "（没说话）"))
    p["lead_stage"] = "final"
    lead_speak(p, "bad" if st.get("ok") else "error", note, is_decision=True)
    to_owner(p, note, announce=False)


def summary_done(p, c, req, st, text):
    p["lead_stage"] = "final"
    if not st.get("ok"):
        lead_note(p, None, "error", st.get("error") or "")
        to_owner(p, user_text("主管写总结时出错：%s", st.get("error")))
        return
    p["summary"] = text.strip()
    note = p["summary"] or user_text("（主管没写总结）")
    lead_speak(p, "summary", note, is_decision=True)
    to_owner(p, note, announce=False)


def stop_task(t, note=None, *, notify_parent=True):
    original_note = None
    if note is None:
        note, original_note = owner_texts("你停止")
    for k, r in running_for("task", t["id"]):
        r["job"].stop()
    if t["status"] == "排队":
        t["status"] = "已停止"
        t["ended"] = now()
        set_task_note(t, note, original_note)
        if notify_parent and t.get("parent"):
            child_ended(t)
    elif t["status"] in ("进行中", "等检查", "等你定"):
        end_task(t, "已停止", note, original_note)


# ---------- 讨论 ----------

def advance(d):
    n = len(d["agents"])
    total = n * d["rounds"]
    while d["turn"] < total:
        k = d["agents"][d["turn"] % n]
        rnd = d["turn"] // n + 1
        if not can_readonly(k) or not S["agents_on"].get(k):
            reason = "关着" if can_readonly(k) else "无法只读"
            d["speeches"].append({"round": rnd, "who": k, "text": "（%s%s，跳过）" % (name(k), reason)})
            d["turn"] += 1
            continue
        if k in RUNNING:
            return
        start_job(k, "readonly", disc_prompt(d, k, rnd), d["project"], CFG["agents"][k]["默认模型"], None,
                  ("disc", d["id"], "第%s轮发言" % rnd), lambda st, job: disc_done(d, k, rnd, st, job))
        return
    d["status"] = "完成"
    d["ended"] = now()


def disc_done(d, k, rnd, st, job):
    if job.stopped or d["status"] != "进行中":
        return
    text = st.get("text") if st.get("ok") else "（出错：%s）" % st.get("error")
    d["speeches"].append({"round": rnd, "who": k, "text": text or "（没说话）"})
    d["turn"] += 1


# ---------- 群聊 ----------

def mention_index():
    # 键名优先。同名别名由先配置的 agent 使用。
    aliases = {k: k for k in KEYS}
    for k in KEYS:
        for alias in [name(k), *CFG["agents"][k].get("别名", [])]:
            if alias.strip():
                aliases.setdefault(alias.strip().lower(), k)
    alt = "|".join(re.escape(x) for x in sorted(aliases, key=len, reverse=True))
    return aliases, alt, re.compile(r"@(%s)(?=[\s,，。!！?？:：;；/\\]|$)" % alt, re.I)


_MENTION_ALIASES, _MENTION_ALT, _MENTION_RE = mention_index()


def _parse_mentions(text, exclude=None):
    out = []
    for m in _MENTION_RE.finditer(text or ""):
        k = _MENTION_ALIASES.get(m.group(1).lower())
        if k and k != exclude and k not in out:
            out.append(k)
    return out


def _default_responders():
    cfg_val = CFG.get("不@时谁回", "全部开着的")
    if not cfg_val or cfg_val == "全部开着的":
        return [k for k in KEYS if can_readonly(k) and S["agents_on"].get(k)]
    items = cfg_val if isinstance(cfg_val, list) else [cfg_val]
    out = []
    for x in items:
        s = str(x).strip()
        k = _MENTION_ALIASES.get(s.lower())
        if can_readonly(k) and S["agents_on"].get(k) and k not in out:
            out.append(k)
    return out


def chat_add(sender, text, task_id=None, is_decision=False, from_agent=False, *, original_text=None):
    msg = {
        "id": CHAT["next_id"],
        "time": now()[11:16],
        "full_time": now(),
        "sender": "agent" if from_agent and sender in ("owner", "system") else sender,
        "name": name(sender) if from_agent else ("你" if sender == "owner" else "系统"),
        "text": redact(text),
        "task_id": task_id,
        "is_decision": bool(is_decision),
    }
    if original_text is not None and original_text != text:
        msg["original_text"] = redact(original_text)
    CHAT["next_id"] += 1
    CHAT["messages"].append(msg)
    if len(CHAT["messages"]) > 600:
        CHAT["messages"] = CHAT["messages"][-500:]
    save_chat()
    return msg


def post_task_event(t, text, is_decision=False, *, original_text=None):
    chat_add("system", text, task_id=t["id"], is_decision=is_decision, original_text=original_text)


def chat_prompt(k, seen=0):
    proj = CHAT["project"]
    recent = CHAT["messages"][-30:]

    def message_text(messages):
        hist = "\n".join("[%s] %s：%s" % (m["time"], m["name"], m.get("original_text", m["text"]))
                         for m in messages)
        return hist or "（暂无聊天记录）"

    opening = (header(k, proj, True) +
               "\n\n这是中控群聊（一律只读：只能看文件，不能创建/修改/删除文件，不能跑命令）。")
    reply = "\n\n现在轮到你（%s）回复。" % name(k)
    body = ("\n群里最近 %d 条消息：\n%s" % (len(recent), message_text(recent)) + reply +
            "规则：\n1. 简洁直接回答。\n"
            "2. 如需请另一个成员接着回，用 %s（不要自己 @自己，不需要接力就别 @）。\n"
            "3. 如提到某个任务，写成 任务#<编号>，方便点击跳转。"
            % "、".join("@" + x for x in KEYS if can_readonly(x)))
    if not is_chat(k):
        return opening + body
    new = [m for m in recent if m["id"] > seen and m["sender"] != k]
    return prompt_with_opening(k, opening, body, next_body="群里新消息：\n" + message_text(new) + reply)


def advance_chat():
    if any(r["ref"][0] == "chat" for r in RUNNING.values()):
        return False
    while CHAT["queue"]:
        k = CHAT["queue"][0]
        if not S["agents_on"].get(k):
            CHAT["queue"].pop(0)
            chat_add("system", "%s 关着，不回复。" % name(k))
            continue
        if k in RUNNING:
            return False
        CHAT["queue"].pop(0)
        cid = CHAT["chain_id"]
        proj = CHAT["project"]
        sess_map = CHAT["sessions"].setdefault(norm(proj), {})
        sess = sess_map.get(k)
        seen = CHAT.get("session_seen", {}).get(norm(proj), {}).get(k, 0)
        msg_id = CHAT["next_id"] - 1
        start_job(k, "readonly", chat_prompt(k, seen), proj, CFG["agents"][k]["默认模型"], sess,
                  ("chat", cid, "群聊回复"), lambda st, job: chat_done(k, cid, proj, st, job, seen=msg_id))
        save_chat()
        return True
    return False


def chat_done(k, cid, proj, st, job, *, seen=None):
    sess_map = CHAT["sessions"].setdefault(norm(proj), {})
    if st.get("session"):
        sess_map[k] = st["session"]
    if job.stopped:
        save_chat()
        return
    if not st.get("ok"):
        sess_map[k] = None   # 若旧会话失效，下次自动开新会话
        chat_add("system", "%s 群聊回复出错：%s" % (name(k), st.get("error") or "未知错误"))
        return
    if is_chat(k) and seen is not None:
        CHAT.setdefault("session_seen", {}).setdefault(norm(proj), {})[k] = seen
    reply = (st.get("text") or "").strip() or "（没说话）"
    chat_add(k, reply, from_agent=True)
    if cid != CHAT["chain_id"]:
        return
    CHAT["chain_count"] += 1
    max_chain = int(CFG.get("群聊连锁上限", 6))
    mentions = [m for m in _parse_mentions(reply, exclude=k) if can_readonly(m)]
    if mentions:
        if CHAT["chain_count"] >= max_chain:
            CHAT["queue"] = []
            chat_add("system", "已达到本条消息的连锁回复上限（%s 条），停止接力。" % max_chain)
        else:
            dropped = False
            for m in mentions:
                if not S["agents_on"].get(m):
                    chat_add("system", "%s 关着，不回复。" % name(m))
                elif CHAT["chain_count"] + len(CHAT["queue"]) >= max_chain:
                    dropped = True
                elif m not in CHAT["queue"]:
                    CHAT["queue"].append(m)
            if dropped:
                chat_add("system", "后续接力已达连锁上限（%s 条），超出部分已省略。" % max_chain)
    save_chat()


def api_chat_project(b):
    proj, err = check_project(b.get("project"))
    if err:
        return {"error": err}
    with L:
        CHAT["project"] = proj
        save_chat()
        return {"ok": True, "project": proj}


def api_chat_send(b):
    text = (b.get("text") or "").strip()
    if not text:
        return {"error": "消息是空的"}
    with L:
        if b.get("project"):
            proj, err = check_project(b.get("project"))
            if err:
                return {"error": err}
            CHAT["project"] = proj
        chat_add("owner", text)
        if re.match(r"^派活(?:[\s:：,，]|(?=@))", text):
            mentions = _parse_mentions(text)
            if not mentions:
                hint = "派活格式：以「派活」开头并 @ 一个人"
                worker = next((k for k in KEYS if can_do(k)), None)
                if worker is not None:
                    hint += "，例如：派活 @%s 把测试区的 a.txt 改成英文" % worker
                chat_add("system", hint)
                return {"ok": True}
            target = mentions[0]
            if not can_do(target):
                chat_add("system", "派活失败：" + work_role_error(target))
                return {"ok": True}
            if not S["agents_on"].get(target):
                chat_add("system", "%s 关着，没法派活。请先打开它的开关。" % name(target))
                return {"ok": True}
            proj, err = check_project(CHAT["project"])
            if err:
                chat_add("system", "派活失败：%s" % err)
                return {"ok": True}
            task_prompt = re.sub(r"^派活[\s:：,，]*", "", text).strip()
            task_prompt = re.sub(r"^@(?:%s)[\s,，:：]*" % _MENTION_ALT, "", task_prompt, count=1, flags=re.I).strip() or text
            t = new_task(task_prompt, proj, target, CFG["agents"][target]["默认模型"], None)
            save()
            chat_add("system", "已从群聊派活给 %s：任务#%s「%s」（%s）" % (name(target), t["id"], t["title"], proj), task_id=t["id"])
            return {"ok": True, "task_id": t["id"]}
        CHAT["chain_id"] += 1
        CHAT["chain_count"] = 0
        CHAT["queue"] = []
        CHAT["topic"] = title_of(text)
        CHAT["chain_started"] = time.time()
        mentions = _parse_mentions(text)
        if mentions:
            for k in mentions:
                if not can_readonly(k):
                    chat_add("system", "%s 只能干活，不参加群聊回复。" % name(k))
                elif not S["agents_on"].get(k):
                    chat_add("system", "%s 关着，不回复。" % name(k))
                else:
                    CHAT["queue"].append(k)
        else:
            targets = _default_responders()
            if not targets:
                chat_add("system", "当前没有开着且支持只读的 agent，没人回复。")
            else:
                CHAT["queue"] = list(targets)
        save_chat()
        return {"ok": True}


def chat_view(since_id):
    with L:
        msgs = [m for m in CHAT["messages"] if m["id"] > since_id] if since_id else CHAT["messages"][-200:]
        busy = bool(CHAT["queue"] or any(r["ref"][0] == "chat" for r in RUNNING.values()))
        messages = []
        for m in msgs:
            v = dict(m)
            v.pop("original_text", None)
            if v["sender"] == "owner":
                v["name"] = user_text("你")
            messages.append(v)
        return {"messages": messages, "project": CHAT["project"], "busy": busy, "queue": list(CHAT["queue"])}


# ---------- 调度 ----------

LEAD_OFF_NOTE = "主管关着（%s），打开后继续"


def set_wait_note(t, note, waiting):
    """添加或清除一条等待提示，保留已有说明。"""
    text = t.get("note") or ""
    notes = text.split("\n") if text else []
    if waiting and note not in notes:
        notes.append(note)
    elif not waiting and note in notes:
        notes.remove(note)
    else:
        return False
    t["note"] = "\n".join(notes)
    return True


def lead_request_pending(p):
    if p["status"] == "进行中" or lead_waits_on_child(p):
        if p.get("lead_req"):
            return True
    return p["status"] not in DONE_STATUSES and p.get("lead_stage") in TALK_STAGES and has_new_talk(p)


def schedule_watch_peeks():
    changed = False
    busy_leads = {p["lead"] for p in S["tasks"] if p["kind"] == "lead" and lead_request_pending(p)}
    for p in S["tasks"]:
        if not p.get("watch") or p.get("lead_stage") not in ("run", "blocked") or p["status"] in DONE_STATUSES:
            continue
        k = p["lead"]
        if k in RUNNING or k in busy_leads or not S["agents_on"].get(k) or not can_role(k, "主管"):
            continue
        for cid in p["children"]:
            c = find_task(cid)
            worker = watch_worker(c)
            if not worker or not lead_handles_child(p, c) or "watch_since" not in c:
                continue
            checked_at = watch_now()
            if checked_at - c["watch_since"] < WATCH_PEEK_MINUTES * 60:
                continue
            events = get_events("task", cid)
            if not watch_progress_events(events[c["watch_event_at"]:]):
                continue
            recent = watch_progress_events(events[c["watch_run_at"]:])[-40:]
            c.update(watch_since=checked_at, watch_event_at=len(events))
            start_lead_call(p, peek={"type": "peek", "child": cid, "events": recent, "worker": worker})
            changed = True
            break
    return changed


def tick():
    with L:
        changed = False
        for t in S["tasks"]:
            if t["kind"] == "split" or running_for("task", t["id"]):
                continue
            if t["status"] == "进行中" and t["kind"] == "work" and t["phase"] != "ask" and t["pending_say"]:
                if t["agent"] not in ADAPTERS:
                    to_owner(t, "设置里没有 agent %s，任务无法继续" % t["agent"])
                    changed = True
                elif t["agent"] not in RUNNING:
                    run_phase(t, "followup", t["pending_say"].pop(0))
                    changed = True
            elif t["status"] == "等检查":
                if t["phase"] == "review":
                    r = t.get("reviewer")
                    if not can_role(r, "检查") or not S["agents_on"].get(r):
                        nr = pick_reviewer(t)
                        if not nr:
                            review_finished(t, "没有别的开着且支持只读的 agent，跳过检查")
                            changed = True
                            continue
                        if nr != r:
                            t["reviewer"], t["reviewer_session"] = nr, None
                            changed = True
                        r = nr
                    if r not in RUNNING:
                        run_review(t)
                        changed = True
                elif t["phase"] == "respond" and t["agent"] not in RUNNING:
                    if t["agent"] in ADAPTERS:
                        run_phase(t, "respond")
                    else:
                        to_owner(t, "设置里没有 agent %s，任务无法继续" % t["agent"])
                    changed = True
            elif t["kind"] == "lead" and lead_request_pending(t):
                k = t["lead"]
                on = can_role(k, "主管") and S["agents_on"].get(k)
                changed = set_wait_note(t, user_text(LEAD_OFF_NOTE, name(k)), not on) or changed
                if on and k not in RUNNING:
                    start_lead_call(t)      # 主管忙着别的活时等下一轮，不并发
                    changed = True
        for d in S["discussions"]:
            if d["status"] == "进行中" and not running_for("disc", d["id"]):
                before = (d["turn"], d["status"])
                advance(d)
                changed = changed or before != (d["turn"], d["status"]) or bool(running_for("disc", d["id"]))
        for t in S["tasks"]:
            if t["status"] != "排队":
                continue
            if t["kind"] not in ("work", "lead"):
                continue    # 旧版的拆分任务不再跑
            if t["kind"] == "work" and not child_may_start(t):
                continue
            k = t["agent"]
            role = "主管" if t["kind"] == "lead" else "做方"
            on = S["agents_on"].get(k) and can_role(k, role)
            p = lead_parent(t)
            if p and p.get("watch") and watch_limit(p):
                changed = True
                continue
            if t["kind"] == "lead":
                changed = set_wait_note(t, user_text(LEAD_OFF_NOTE, name(k)), not on) or changed
            elif p:
                note = user_text("任务单#%s 的做方%s关着，打开后开始", t["id"], name(k))
                changed = set_wait_note(t, note, not on) or changed
                changed = set_wait_note(p, note, not on) or changed
            if not on or k in RUNNING:
                continue
            if t["kind"] == "work" and project_busy(t):
                continue
            if t["kind"] == "work" and not t.get("ignore_outside"):
                holder = outside_project_busy(t["project"])
                if holder:
                    note = OUTSIDE_BUSY_PREFIX + "%s，%s（%s）" % (holder["who"], holder["project"], holder["time"])
                    if t.get("note") != note:
                        t["note"] = note
                        changed = True
                    continue
                if (t.get("note") or "").startswith(OUTSIDE_BUSY_PREFIX):
                    t["note"] = ""
                    changed = True
            start_task(t)
            changed = True
        if advance_chat():
            changed = True
        if schedule_watch_peeks():
            changed = True
        if changed:
            save()


def loop():
    while True:
        try:
            tick()
        except Exception as ex:
            log("调度出错：%r" % ex)
        time.sleep(1)


# ---------- 给页面的数据 ----------

def title_of(prompt):
    s = (prompt or "").strip().splitlines()[0] if (prompt or "").strip() else "（空）"
    return s if len(s) <= 40 else s[:40] + "…"


def ref_text(ref):
    kind, i, label = ref
    if kind == "task":
        t = find_task(i)
        return "任务#%s · %s · %s" % (i, label, t["title"] if t else "")
    if kind == "chat":
        return "群聊回复"
    d = find_disc(i)
    return "讨论#%s · %s · %s" % (i, label, (d["topic"][:30] if d else ""))


def ref_info(k, ref):
    """某个 agent 手上这件事：哪个项目、什么类型、一句话标题。"""
    kind, i, label = ref
    if kind == "task":
        t = find_task(i)
        if not t:
            return {"proj": "其他", "type": "写", "title": label, "label": label}
        reviewing = t.get("phase") == "review" and t.get("reviewer") == k
        return {"proj": project_name(t["project"]), "type": "审" if reviewing else task_type(t),
                "title": t["title"], "label": label}
    if kind == "chat":
        return {"proj": project_name(CHAT.get("project")), "type": "商讨",
                "title": CHAT.get("topic") or "群聊回复", "label": "群聊回复"}
    d = find_disc(i)
    return {"proj": project_name(d["project"]) if d else "其他", "type": "商讨",
            "title": d["topic"][:40] if d else label, "label": label}


def chat_card():
    """群聊里正在进行的一轮回复，算一张「商讨」卡。"""
    ks = [k for k, r in RUNNING.items() if r["ref"][0] == "chat"]
    if not ks and not CHAT["queue"]:
        return None
    return {"proj": project_name(CHAT.get("project")), "type": "商讨", "title": CHAT.get("topic") or "群聊回复",
            "agents": ks + [k for k in CHAT["queue"] if k not in ks], "since": CHAT.get("chain_started")}


def outside_view():
    """中控以外的会话自己报到的卡。太久没动静的自动清掉。"""
    box = S.setdefault("outside", {})
    t = time.time()
    for w in [w for w, o in box.items() if t - o.get("updated", 0) > REPORT_KEEP]:
        box.pop(w)
    return [dict(o, proj=project_name(o.get("project")),
                 steps=list(o.get("steps") or []),
                 question=o.get("question") or "") for o in box.values()]


def api_report(b):
    """报到接口：不在中控里的会话说一声「我在干什么」。只是显示，中控不会去动它。"""
    who = redact(str(b.get("who") or "").strip())[:30]
    if not who:
        return {"error": "请写是谁（who）"}
    raw_status = normalize_wait_status(b.get("status"))
    if raw_status is not None and raw_status != "":
        if raw_status not in ("进行中", "等你定", "卡住要问", "完成", "离开"):
            return {"error": user_text("status 只能是：进行中 / 等你定 / 卡住要问 / 完成 / 离开")}
    is_new = bool(b.get("new"))
    with L:
        box = S.setdefault("outside", {})
        if raw_status == "离开":
            box.pop(who, None)
            save()
            return {"ok": True}
        old = box.get(who) or {}
        if raw_status:
            status = raw_status
        elif is_new or not old:
            status = "进行中"
        else:
            status = old.get("status") or "进行中"
        raw_title = redact(re.sub(r"\s+", " ", str(b.get("title") or "")).strip())[:80]
        title = raw_title or old.get("title") or "（没写在干什么）"
        new_title = bool(old) and title != old.get("title")
        fresh = is_new or (not old) or new_title or (old.get("status") == "完成" and status != "完成")
        steps = [] if fresh else list(old.get("steps") or [])
        step_txt = redact(re.sub(r"\s+", " ", str(b.get("step") or "")).strip())[:200]
        if step_txt:
            steps.append({"t": runner.now_hms(), "x": step_txt})
            steps = steps[-30:]
        raw_q = redact(str(b.get("question") or "").strip())[:300]
        if status == "卡住要问":
            question = raw_q or ("" if fresh else old.get("question", ""))
        else:
            question = raw_q
        if "note" in b:
            note = redact(str(b.get("note") or "").strip())[:120]
        else:
            note = "" if fresh else old.get("note", "")
        now_ts = time.time()
        box[who] = {"who": who, "project": str(b.get("project") or old.get("project") or "")[:200],
                    "type": b.get("type") if b.get("type") in TYPES else (old.get("type") or TYPES[0]),
                    "title": title, "status": status, "note": note,
                    "steps": steps, "question": question,
                    "since": now_ts if fresh else (old.get("since") or now_ts), "updated": now_ts}
        save()
        return {"ok": True}


def quota_view(k):
    c = CFG["agents"][k]
    quota = {"url": c.get("用量页面"), "label": c.get("用量页面说明") or "用量页面"}
    if not ADAPTERS[k].has_usage:
        return dict(quota, today=None, week=None, rate=None)
    today = datetime.date.today()
    monday = today - datetime.timedelta(days=today.weekday())
    tk = U["tokens"].get(k, {})
    if is_chat(k) and not tk:
        return dict(quota, today=None, week=None, rate=None)
    day = tk.get(today.isoformat(), {"in": 0, "out": 0, "runs": 0})
    week = {"in": 0, "out": 0, "runs": 0}
    for ds, v in tk.items():
        try:
            if datetime.date.fromisoformat(ds) >= monday:
                for x in week:
                    week[x] += v.get(x, 0)
        except ValueError:
            pass
    return dict(quota, today=day, week=week, rate=U["rate"].get(k))


def agent_view(k):
    r = RUNNING.get(k)
    cur = None
    if r:
        status = "干活中"
        cur = {"text": ref_text(r["ref"]), "kind": r["ref"][0], "id": r["ref"][1], "since": r.get("since")}
        cur.update(ref_info(k, r["ref"]))
    else:
        waiting = [t for t in S["tasks"] if t["agent"] == k and t["status"] == "等检查"]
        if waiting:
            status = "等检查"
            cur = {"text": "任务#%s · %s" % (waiting[0]["id"], waiting[0]["title"]), "kind": "task", "id": waiting[0]["id"],
                   "proj": project_name(waiting[0]["project"]), "type": task_type(waiting[0]),
                   "title": waiting[0]["title"], "label": "等别人检查"}
        elif S["agent_err"].get(k):
            status = "出错"
            cur = {"text": S["agent_err"][k]}
        else:
            status = "空闲"
    c = CFG["agents"][k]
    return {"key": k, "name": c["名字"], "on": S["agents_on"].get(k, True), "status": status, "current": cur,
            "model": c["默认模型"], "models": c.get("可选模型") or [c["默认模型"]],
            "readonly": can_readonly(k), "chat_only": is_chat(k),
            "can_do": can_do(k), "can_lead": can_role(k, "主管"), "can_review": can_role(k, "检查"),
            "exe": bool(ADAPTERS[k].exe()), "quota": quota_view(k)}


def task_summary(t):
    v = {k: t.get(k) for k in ("id", "kind", "title", "project", "agent", "model", "status", "phase", "reviewer",
                               "round", "created", "started", "ended", "note", "parent", "asked")}
    v["proj"] = project_name(t["project"])
    v["type"] = task_type(t)
    lead_fields(t, v)
    return v


def lead_fields(t, v):
    """大活：主管是谁、到哪一步、几张单做完了几张；任务单：属于哪件大活、第几张。"""
    if t.get("kind") == "lead":
        kids = [find_task(i) for i in t.get("children") or []]
        v["lead"] = t.get("lead")
        v["lead_stage"] = t.get("lead_stage")
        v["talk_pending"] = has_new_talk(t)
        v["children_total"] = len(kids)
        v["children_done"] = sum(1 for c in kids if c and c["status"] == "完成")
        v["watch"] = bool(t.get("watch"))
        if v["watch"]:
            v["watch_round"] = t.get("watch_round", 0)
            v["watch_minutes"] = watch_minutes(t)
    p = lead_parent(t)
    if p:
        v["lead_parent"] = p["id"]
        v["lead_parent_title"] = p["title"]
        v["lead_name"] = name(p["lead"])
        v["lead_no"] = child_no(p, t)


def state_view():
    with L:
        projects = []
        for p in [CFG["默认项目文件夹"], CHAT.get("project")] + [t["project"] for t in reversed(S["tasks"])]:
            if p and p not in projects:
                projects.append(p)
        return {
            "agents": [agent_view(k) for k in KEYS],
            "tasks": [task_summary(t) for t in reversed(S["tasks"][-300:])],
            "discussions": [{k: d.get(k) for k in ("id", "topic", "agents", "rounds", "status", "created", "turn")}
                            for d in reversed(S["discussions"][-100:])],
            "default_project": CFG["默认项目文件夹"], "default_rounds": CFG.get("讨论默认轮数", 2),
            "chat_project": CHAT.get("project") or CFG["默认项目文件夹"],
            "chat_busy": bool(CHAT["queue"] or any(r["ref"][0] == "chat" for r in RUNNING.values())),
            "projects": projects[:15], "forbid": CFG["不能碰的地方"],
            "names": {k: name(k) for k in KEYS}, "terms": UI_TERMS,
            "pairs": [{"name": d["名字"], "lead": d["主管"]} for d in CFG["搭档"]],
            "project_defs": [{"name": d["name"], "color": d["color"], "folder": d["folder"]} for d in PROJECT_DEFS],
            "types": TYPES, "chat_card": chat_card(), "outside": outside_view(), "now": time.time(),
        }


def task_view(i, since):
    with L:
        t = find_task(i)
        if not t:
            return None
        if t.get("kind") == "work" and t.get("baseline") and "diff_cache" not in t and t["status"] in ("等检查", "等你定", "完成", "打回", "已停止", "出错"):
            refresh_diff_cache(t)
        v = dict(t)
        v.pop("baseline", None)
        v.pop("original_note", None)
        v["proj"] = project_name(t["project"])
        v["type"] = task_type(t)
        v["running"] = bool(running_for("task", i))
        lead_fields(t, v)
        if t.get("kind") == "lead":
            v["talk"] = t.get("talk", [])
            v["child_rows"] = [{"id": c["id"], "agent": c["agent"], "title": c["title"], "status": c["status"],
                                "step": child_step(c), "note": c.get("note") or ""}
                               for c in (find_task(x) for x in t.get("children") or []) if c]
            if t.get("lead_stage") == "confirm":
                v["plan_agents"] = doers(t)
                v["plan_limit"] = initial_item_limit(t)
        evs = get_events("task", i)
        v["events"] = evs[since:]
        v["events_total"] = len(evs)
        return v


def disc_view(i, since):
    with L:
        d = find_disc(i)
        if not d:
            return None
        v = dict(d)
        evs = get_events("disc", i)
        v["events"] = evs[since:]
        v["events_total"] = len(evs)
        v["running"] = bool(running_for("disc", i))
        return v


# ---------- 操作 ----------

def api_new_task(b):
    prompt = (b.get("prompt") or "").strip()
    if not prompt:
        return {"error": "请写要求"}
    proj, err = check_project(b.get("project"))
    if err:
        return {"error": err}
    agent = b.get("agent")
    lead, pair = None, None
    if agent == "!lead" or (agent == "lead" and agent not in KEYS):
        # “lead”兼容旧页面，“!lead”与任何配置键名都不冲突。
        lead = b.get("lead")
        if b.get("pair"):
            pair = next((p for p in CFG["搭档"] if p["名字"] == b["pair"]), None)
            if pair is None:
                return {"error": "没有这个搭档"}
            lead = pair["主管"]
        if lead not in KEYS:
            return {"error": user_text("请选谁当主管")}
        if not can_role(lead, "主管"):
            return {"error": lead_role_error(lead)}
        agent = lead
    elif agent not in KEYS:
        return {"error": "请选给谁"}
    elif not can_do(agent):
        return {"error": work_role_error(agent)}
    model = b.get("model") or CFG["agents"][agent]["默认模型"]
    reviewer = b.get("reviewer") or None
    if reviewer == "auto" and reviewer in KEYS:
        reviewer = "@auto"  # 旧存档中的 "auto" 仍表示自动轮换。
    with L:
        t = new_task(prompt, proj, agent, model, reviewer, lead=lead, watch=b.get("watch") is True)
        if pair is not None:
            t.update(pair=pair["名字"], pair_doers=list(pair["做方"]))
        save()
        return {"ok": True, "id": t["id"]}


def new_task(prompt, proj, agent, model, reviewer, parent=None, lead=None, title=None, watch=False):
    t = {"id": S["next_id"], "kind": "lead" if lead else "work", "prompt": prompt,
         "title": title or title_of(prompt), "project": proj, "agent": agent,
         "model": model, "reviewer_pref": reviewer, "status": "排队", "phase": None, "session": None,
         "reviewer": None, "reviewer_session": None, "round": 0, "pending_say": [], "created": now(),
         "started": None, "ended": None, "note": "", "reviews": [], "parent": parent,
         "baseline": None, "progress_open": False, "last_reply": ""}
    if lead:
        t.update({"lead": lead, "lead_session": None, "lead_stage": None, "lead_req": None,
                  "plan_items": None, "children": [], "lead_log": [], "summary": "",
                  "lead_skipped": [], "lead_blocked": None, "talk": [], "talk_seen": 0, "lead_questions": 0,
                  "watch": watch})
    if parent:
        t.update({"lead_answers": 0, "redo": 0})
    S["next_id"] += 1
    S["tasks"].append(t)
    return t


def api_task_action(i, action, b):
    with L:
        t = find_task(i)
        if not t:
            return {"error": "没有这个任务"}
        if t["kind"] == "split":
            return {"error": "旧版拆分任务只保留历史记录"}
        if action == "talk":
            if t["kind"] != "lead" or t["status"] in DONE_STATUSES:
                return {"error": user_text("只有尚未结束的大活可以和主管聊")}
            text = b.get("text")
            if not isinstance(text, str) or not text.strip():
                return {"error": "请写要说的话"}
            record_talk(t, "user", text.strip())
        elif action == "say":
            if t["agent"] not in ADAPTERS:
                return {"error": "设置里没有 agent %s" % t["agent"]}
            text = (b.get("text") or "").strip()
            if not text:
                return {"error": "插话是空的"}
            if t["status"] == "等你定" and t.get("asked") and lead_handles_child(lead_parent(t), t):
                if project_busy(t):
                    return {"error": "这个项目有别的任务在做，请等它结束再插话"}
                t.update(status="进行中", phase="work", progress_open=True)
                set_task_note(t, "")
                sync_watch_clock(lead_parent(t))
                progress(t["agent"], progress_project(t), "开始", t["title"])
            elif t["status"] != "进行中" or t["kind"] != "work":
                return {"error": "只有进行中的任务能插话"}
            elif lead_parent(t):
                return {"error": user_text("请在大活详情里和主管聊")}
            t["asked"] = False
            t["pending_say"].append(text)
            add_event("task", i, user_text("你"), runner.ev("插话", text + ("（它说完这一步后马上转给它）" if running_for("task", i) else "")))
        elif action == "stop":
            if t["status"] not in ("排队", "进行中", "等检查") and not (t["kind"] == "lead" and t["status"] == "等你定"):
                return {"error": "这个任务不在跑"}
            stop_task(t)
        elif action == "force":
            if t["status"] != "排队" or t["kind"] != "work":
                return {"error": "只有排队的干活任务能强制开始"}
            if t["agent"] not in ADAPTERS:
                return {"error": "设置里没有 agent %s" % t["agent"]}
            t["ignore_outside"] = True
            t["note"] = ""
        elif action in ("approve", "reject"):
            if t["status"] != "等你定":
                return {"error": user_text("这个任务不在等你定")}
            if action == "approve" and t["kind"] == "lead":
                if t.get("lead_stage") == "blocked":      # 跳过出事的那张，接着跑后面的
                    t["lead_skipped"].append(t["lead_blocked"])
                    t["lead_blocked"] = None
                    t["status"] = "进行中"
                    t["lead_stage"] = "run"
                    t["note"] = ""
                    sync_watch_clock(t)
                    text, original_text = owner_texts("任务#%s「%s」你选了跳过出事的任务单，接着做后面的",
                                                      t["id"], t["title"])
                    post_task_event(t, text, original_text=original_text)
                    lead_next(t)
                elif t.get("lead_stage") == "final":
                    end_task(t, "完成", "")
                elif t.get("lead_stage") == "limit":
                    renew_watch(t)
                else:
                    return {"error": "计划请在详情里确认，或者打回"}
            elif action == "approve":
                end_task(t, "完成", "")
            else:
                note = (b.get("note") or "").strip()
                end_task(t, "打回", *owner_texts("你打回%s", "：" + note if note else ""))
        elif action == "plan_confirm":
            if t["kind"] != "lead" or t["status"] != "等你定" or t.get("lead_stage") != "confirm":
                return {"error": user_text("这件大活现在不能确认计划")}
            if has_new_talk(t):
                return {"error": user_text("请等主管回复后再确认计划")}
            allowed = doers(t)
            submitted = b.get("items")
            items = [plan_item(x, allowed) for x in submitted] if isinstance(submitted, list) else []
            if not items:
                return {"error": user_text("没有可分派的任务单")}
            if any(x is None for x in items):
                return {"error": user_text("每张任务单都要填写正文，并选开着的非主管 agent")}
            if len(items) > initial_item_limit(t):
                return {"error": user_text("初始方案最多 %s 张任务单", initial_item_limit(t))}
            t["plan_items"] = items
            make_children(t, items)
            post_task_event(t, user_text("任务#%s「%s」计划已确认，%s 张任务单按顺序做", t["id"], t["title"], len(items)))
        else:
            return {"error": "不认识的操作"}
        save()
        return {"ok": True}


def api_rename(k, b):
    global _MENTION_ALIASES, _MENTION_ALT, _MENTION_RE
    with L:
        if k not in ADAPTERS:
            return {"error": "没有这个 agent"}
        new_name = b.get("name")
        if not isinstance(new_name, str) or not new_name.strip():
            return {"error": "名字不能为空"}
        new_name = new_name.strip()
        normalized_name = new_name.casefold()
        if any(other != k and name(other).strip().casefold() == normalized_name for other in KEYS):
            return {"error": "这个名字已被另一家使用"}
        tmp = _CFG_PATH + ".tmp"
        try:
            with open(_CFG_PATH, encoding="utf-8") as f:
                saved = json.load(f)
            saved_agents = saved["agents"]
            if any(other != k and str(agent.get("名字", "")).strip().casefold() == normalized_name
                   for other, agent in saved_agents.items()):
                return {"error": "这个名字已被另一家使用"}
            saved_agents[k]["名字"] = new_name
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(saved, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, _CFG_PATH)
        except (OSError, AttributeError, KeyError, TypeError, ValueError) as ex:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return {"error": "保存 config.json 失败：%s" % ex}
        CFG["agents"][k]["名字"] = new_name
        _MENTION_ALIASES, _MENTION_ALT, _MENTION_RE = mention_index()
        return {"ok": True, "name": new_name}


def api_toggle(k, b):
    with L:
        if k not in KEYS:
            return {"error": "没有这个 agent"}
        if b.get("on"):
            S["agents_on"][k] = True
            save()
            return {"ok": True}
        own = [t for t in S["tasks"] if t["agent"] == k and t["status"] in ("进行中", "等检查")]
        handle = b.get("handle")
        if (own or k in RUNNING) and handle not in ("stop", "finish"):
            items = ["任务#%s %s（%s）" % (t["id"], t["title"], t["status"]) for t in own]
            if k in RUNNING:
                ref = RUNNING[k]["ref"]
                if ref[0] == "disc" or ref[1] not in [t["id"] for t in own]:
                    items.append(ref_text(ref))
            return {"need_choice": True, "items": items}
        S["agents_on"][k] = False
        if handle == "stop":
            for t in own:
                stop_task(t)
            if k in RUNNING:
                RUNNING[k]["job"].stop()
        save()
        return {"ok": True}


def api_new_disc(b):
    topic = (b.get("topic") or "").strip()
    agents = [k for k in (b.get("agents") or []) if can_readonly(k)]
    if not topic:
        return {"error": "请写话题"}
    if len(agents) < 2:
        return {"error": "至少选两个参与者"}
    proj, err = check_project(b.get("project") or CFG["默认项目文件夹"])
    if err:
        return {"error": err}
    try:
        rounds = max(1, min(10, int(b.get("rounds") or CFG.get("讨论默认轮数", 2))))
    except ValueError:
        rounds = 2
    with L:
        d = {"id": S["next_disc"], "topic": topic, "agents": agents, "rounds": rounds, "project": proj,
             "status": "进行中", "speeches": [], "turn": 0, "created": now(), "ended": None}
        S["next_disc"] += 1
        S["discussions"].append(d)
        save()
        return {"ok": True, "id": d["id"]}


def api_disc_stop(i):
    with L:
        d = find_disc(i)
        if not d or d["status"] != "进行中":
            return {"error": "这个讨论不在进行"}
        for k, r in running_for("disc", i):
            r["job"].stop()
        d["status"] = "已停止"
        d["ended"] = now()
        save()
        return {"ok": True}


def shutdown():
    time.sleep(0.3)
    with L:
        for r in list(RUNNING.values()):
            r["job"].stop()
        save()
        save_chat()
    log("中控关闭")
    os._exit(0)


# ---------- HTTP ----------

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        if obj is None:
            obj, code = {"error": "没找到"}, 404
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._host_ok():
            return self._json({"error": "forbidden"}, 403)
        u = urlparse(self.path)
        p = u.path
        qs = parse_qs(u.query)
        since = int((qs.get("since") or ["0"])[0] or 0)
        if p in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if p == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if p == "/api/ping":
            return self._json({"app": "zhongkong"})
        if p == "/api/state":
            return self._json(state_view())
        if p == "/api/chat":
            return self._json(chat_view(since))
        m = re.match(r"^/api/task/(\d+)$", p)
        if m:
            return self._json(task_view(int(m.group(1)), since))
        m = re.match(r"^/api/disc/(\d+)$", p)
        if m:
            return self._json(disc_view(int(m.group(1)), since))
        self._json(None)

    def do_POST(self):
        # 只接受本页发来的请求（自定义头 + Host 检查，挡住别的网页偷偷发请求）
        if not self._host_ok() or self.headers.get("X-ZK") != "1":
            return self._json({"error": "forbidden"}, 403)
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) or b"{}"
        try:
            try:
                b = json.loads(raw)
            except UnicodeDecodeError:      # Windows 命令行直接发中文时常是 GBK
                b = json.loads(raw.decode("gbk"))
        except Exception:
            return self._json({"error": "请求格式不对"}, 400)
        p = urlparse(self.path).path
        try:
            if p == "/api/task":
                return self._json(api_new_task(b))
            if p == "/api/chat/send":
                return self._json(api_chat_send(b))
            if p == "/api/chat/project":
                return self._json(api_chat_project(b))
            if p == "/api/report":
                return self._json(api_report(b))
            m = re.match(r"^/api/task/(\d+)/(\w+)$", p)
            if m:
                return self._json(api_task_action(int(m.group(1)), m.group(2), b))
            m = re.fullmatch(r"/api/agent/(%s)/toggle" % AGENT_KEY_PATTERN, p)
            if m:
                return self._json(api_toggle(m.group(1), b))
            m = re.fullmatch(r"/api/agent/(%s)/rename" % AGENT_KEY_PATTERN, p)
            if m:
                return self._json(api_rename(m.group(1), b))
            if p == "/api/disc":
                return self._json(api_new_disc(b))
            m = re.match(r"^/api/disc/(\d+)/stop$", p)
            if m:
                return self._json(api_disc_stop(int(m.group(1))))
            if p == "/api/quit":
                threading.Thread(target=shutdown, daemon=True).start()
                return self._json({"ok": True})
        except Exception as ex:
            log("接口出错：%r" % ex)
            return self._json({"error": "后台出错：%s" % ex}, 500)
        self._json(None)


def main():
    for d in (DATA, LOGS, SNAP):
        os.makedirs(d, exist_ok=True)
    if _DEFAULT_PROJ_AUTO:
        os.makedirs(CFG["默认项目文件夹"], exist_ok=True)
    if sys.stdout is None or sys.stderr is None:   # pythonw 下没有控制台
        f = open(os.path.join(DATA, "server.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or f
        sys.stderr = sys.stderr or f
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", int(CFG["端口"])), H)
    except OSError as ex:
        log("端口被占用，可能已经开着：%s" % ex)
        return
    load()
    log("中控启动，端口 %s，pid %s" % (CFG["端口"], os.getpid()))
    with open(os.path.join(DATA, "server.pid"), "w") as f:
        f.write(str(os.getpid()))
    threading.Thread(target=loop, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
