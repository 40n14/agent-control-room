# -*- coding: utf-8 -*-
"""agent 的命令行与聊天接口。"""
import glob
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from urllib import error, request
from urllib.parse import urlsplit
import uuid

CREATE_NO_WINDOW = 0x08000000

# ---------- 小工具 ----------

_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"xox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|passwd)\s*[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]{6,}"),
]


def redact(s):
    """日志里不留密钥 / token 内容。"""
    if not s:
        return s
    for p in _SECRET_PATTERNS:
        if p.groups:
            s = p.sub(lambda m: m.group(1) + "***", s)
        else:
            s = p.sub("***", s)
    return s


def clean_env():
    """去掉 CLAUDE_* / CLAUDECODE / ANTHROPIC_*，保证走订阅不走 API。"""
    out = {}
    for k, v in os.environ.items():
        u = k.upper()
        if u.startswith("CLAUDE") or u == "CLAUDECODE" or u.startswith("ANTHROPIC"):
            continue
        out[k] = v
    return out


def find_exe(pattern):
    pattern = os.path.expandvars(pattern)
    if not re.search(r"[\\/*?\[]", pattern):      # 只写了命令名（如 agy）：去 PATH 里找
        return shutil.which(pattern)
    hits = glob.glob(pattern)
    hits = [h for h in hits if os.path.isfile(h)]
    if not hits:
        return None
    return max(hits, key=os.path.getmtime)


def now_hms():
    return time.strftime("%H:%M:%S")


def short(s, n=300):
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def ev(kind, text):
    return {"t": now_hms(), "k": kind, "x": redact(text)}


_FENCE_RE = re.compile(r"^(`{3,})(.*)$")


def extract_question(text):
    """在文字里找以「【要问】」开头的行（跳过 ``` 代码块），返回后面的问题原文；没找到返回 None。"""
    fence_len = 0
    for line in (text or "").splitlines():
        s = line.strip()
        m = _FENCE_RE.match(s)
        if m:
            ticks, rest = m.group(1), m.group(2)
            if fence_len == 0:
                if "`" not in rest:
                    fence_len = len(ticks)
                    continue
            else:
                if len(ticks) >= fence_len and not rest.strip():
                    fence_len = 0
                continue
        if fence_len:
            continue
        if s.startswith("【要问】"):
            return redact(s[len("【要问】"):].strip())[:300]
    return None


def _check_asked(text, st):
    q = extract_question(text)
    if q is not None:
        st["asked"] = True
        if q:
            st["question"] = q


# ---------- 各家适配 ----------

class Adapter:
    key = ""
    can_readonly = True
    text_output = False
    output_encoding = "utf-8"
    empty_text_error = None
    resumes = True
    has_usage = True

    def __init__(self, cfg, forbid_list, agents_md):
        self.cfg = cfg
        self.forbid = forbid_list
        self.agents_md = agents_md

    def subprocess_env(self):
        return clean_env()

    def exe(self):
        return find_exe(self.cfg["程序"])

    def build(self, mode, cwd, model, session, prompt=""):
        """返回 (命令列表, 写进 stdin 的函数)。mode: work / readonly"""
        raise NotImplementedError

    def new_parse_state(self):
        return {"session": None, "text": "", "usage": None, "rate": None, "error": None, "ok": None, "asked": False, "question": None}

    def finish(self, st):
        """输出读完后，按适配器需要处理完整回复。"""


class ClaudeAdapter(Adapter):
    key = "claude"

    def build(self, mode, cwd, model, session, prompt=""):
        allow = ["Read(%s)" % self.agents_md.replace("\\", "/")] if self.agents_md else []
        settings = json.dumps({"permissions": {"allow": allow}}, ensure_ascii=False)
        cmd = [self.exe(), "-p", "--output-format", "stream-json", "--verbose",
               "--model", model, "--permission-prompts", "none", "--settings", settings]
        if mode == "work":
            cmd += ["--permission-mode", "acceptEdits"]
        else:
            cmd += ["--permission-mode", "dontAsk",
                    "--disallowed-tools", "Edit,Write,NotebookEdit,MultiEdit,Bash,PowerShell"]
        if session:
            cmd += ["--resume", session]
        return cmd, (lambda prompt: prompt)

    def parse(self, obj, st):
        out = []
        t = obj.get("type")
        if obj.get("session_id"):
            st["session"] = obj["session_id"]
        if t == "system" and obj.get("subtype") == "init":
            out.append(ev("信息", "开始（模型 %s，权限 %s）" % (obj.get("model"), obj.get("permissionMode"))))
        elif t == "assistant":
            for c in (obj.get("message") or {}).get("content") or []:
                ct = c.get("type")
                if ct == "text" and c.get("text", "").strip():
                    _check_asked(c["text"], st)
                    out.append(ev("说", c["text"]))
                elif ct == "thinking" and c.get("thinking", "").strip():
                    out.append(ev("想", short(c["thinking"], 600)))
                elif ct == "tool_use":
                    tname = c.get("name", "")
                    if tname in ("AskUserQuestion", "ask_question"):
                        st["asked"] = True
                    out.append(self._tool(tname, c.get("input") or {}))
        elif t == "user":
            content = (obj.get("message") or {}).get("content")
            if isinstance(content, list):
                for c in content:
                    if c.get("type") == "tool_result" and c.get("is_error"):
                        body = c.get("content")
                        if isinstance(body, list):
                            body = " ".join(x.get("text", "") for x in body if isinstance(x, dict))
                        out.append(ev("错误", "工具出错：" + short(str(body), 400)))
        elif t == "rate_limit_event":
            st["rate"] = obj.get("rate_limit_info")
        elif t == "result":
            st["text"] = obj.get("result") or st["text"]
            st["usage"] = obj.get("usage")
            st["ok"] = not obj.get("is_error")
            if obj.get("is_error"):
                st["error"] = short(str(obj.get("result") or obj.get("subtype")), 400)
            for d in obj.get("permission_denials") or []:
                if d.get("tool_name") in ("AskUserQuestion", "ask_question"):
                    st["asked"] = True
                out.append(ev("错误", "权限拒绝：%s %s" % (d.get("tool_name"), short(json.dumps(d.get("tool_input"), ensure_ascii=False), 200))))
        return out

    @staticmethod
    def _tool(name, inp):
        fp = inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or ""
        if name in ("Read",):
            return ev("读", fp)
        if name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            return ev("改", fp)
        if name in ("Bash", "PowerShell"):
            return ev("命令", inp.get("command", ""))
        if name in ("Glob", "Grep"):
            return ev("读", "搜索 %s %s" % (inp.get("pattern", ""), fp))
        return ev("工具", "%s %s" % (name, short(json.dumps(inp, ensure_ascii=False), 200)))

    @staticmethod
    def usage_tokens(u):
        if not u:
            return 0, 0
        i = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
        return i, u.get("output_tokens") or 0


class CodexAdapter(Adapter):
    key = "codex"

    def build(self, mode, cwd, model, session, prompt=""):
        sandbox = "workspace-write" if mode == "work" else "read-only"
        exe = self.exe()
        if session:
            cmd = [exe, "exec", "resume", session, "--json", "--skip-git-repo-check", "-m", model,
                   "-c", 'sandbox_mode="%s"' % sandbox, "-"]
        else:
            cmd = [exe, "exec", "--json", "--skip-git-repo-check", "-m", model,
                   "--sandbox", sandbox, "-C", cwd, "-"]
        return cmd, (lambda prompt: prompt)

    def parse(self, obj, st):
        out = []
        t = obj.get("type")
        if t == "thread.started":
            st["session"] = obj.get("thread_id")
            out.append(ev("信息", "开始（会话 %s）" % obj.get("thread_id")))
        elif t in ("item.started", "item.completed"):
            it = obj.get("item") or {}
            ty = it.get("type")
            if ty == "command_execution":
                if t == "item.started":
                    out.append(ev("命令", it.get("command", "")))
                elif it.get("exit_code") not in (0, None):
                    out.append(ev("错误", "命令退出码 %s：%s" % (it.get("exit_code"), short(it.get("aggregated_output", ""), 300))))
            elif t == "item.completed":
                if ty == "agent_message":
                    txt = it.get("text", "")
                    st["text"] = txt
                    _check_asked(txt, st)
                    out.append(ev("说", txt))
                elif ty == "reasoning":
                    out.append(ev("想", short(it.get("text", ""), 600)))
                elif ty == "file_change":
                    for ch in it.get("changes") or []:
                        out.append(ev("改", "%s（%s）" % (ch.get("path"), ch.get("kind"))))
                elif ty == "web_search":
                    out.append(ev("工具", "联网搜索 " + str(it.get("query", ""))))
                elif ty == "mcp_tool_call":
                    out.append(ev("工具", "%s.%s" % (it.get("server"), it.get("tool"))))
                elif ty == "error":
                    out.append(ev("提示", short(it.get("message", ""), 300)))
                elif ty == "todo_list":
                    out.append(ev("想", "计划：" + "；".join(x.get("text", "") for x in it.get("items") or [])))
        elif t == "turn.completed":
            st["usage"] = obj.get("usage")
            st["ok"] = True
        elif t == "turn.failed":
            st["ok"] = False
            st["error"] = short(json.dumps(obj.get("error"), ensure_ascii=False), 400)
            out.append(ev("错误", st["error"]))
        elif t == "error":
            st["error"] = short(obj.get("message", ""), 400)
            out.append(ev("错误", st["error"]))
        for k in ("rate_limits", "rate_limit_info"):
            if k in obj:
                st["rate"] = obj[k]
        return out

    @staticmethod
    def usage_tokens(u):
        if not u:
            return 0, 0
        return u.get("input_tokens") or 0, (u.get("output_tokens") or 0)


class AgyAdapter(Adapter):
    key = "agy"
    READ = {"read_file", "view_file", "list_dir", "grep_search", "find_by_name", "read_url_content", "read_resource", "search_web"}
    EDIT = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content", "sed_file", "notebook_edit"}
    CMD = {"run_command", "command", "send_command_input"}

    def build(self, mode, cwd, model, session, prompt=""):
        agents_md = self.agents_md
        allow = ["read_file(%s)" % cwd] + (["read_file(%s)" % agents_md] if agents_md else [])
        deny = []
        for f in self.forbid:
            deny += ["read_file(%s)" % f, "write_file(%s)" % f]
        if mode == "work":
            allow.append("write_file(%s)" % cwd)
            allow += list(self.cfg.get("额外允许") or [])
            cmd_mode = ["--mode", "accept-edits"]
        else:
            deny.append("write_file(%s)" % cwd)
            deny.append("command(regex:.*)")
            cmd_mode = []
        settings = json.dumps({"permissions": {"allow": allow, "deny": deny}}, ensure_ascii=False)
        cmd = [self.exe(), "-p", "", "--input-format", "stream-json", "--output-format", "stream-json",
               "--model", model, "--settings", settings] + cmd_mode
        if session:
            cmd += ["--conversation", session]

        def stdin(prompt):
            return json.dumps({"event": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False) + "\n"
        return cmd, stdin

    def new_parse_state(self):
        st = super().new_parse_state()
        st["buf"] = {}
        st["seen"] = set()
        return st

    def parse(self, obj, st):
        out = []
        e = obj.get("event")
        if e == "init":
            st["session"] = obj.get("conversation_id")
            init = obj.get("init") or {}
            out.append(ev("信息", "开始（模型 %s，权限 %s）" % (init.get("model"), init.get("permission_mode"))))
        elif e == "step_update":
            su = obj.get("step_update") or {}
            if su.get("conversation_id"):
                st["session"] = su["conversation_id"]
            idx = su.get("step_index")
            stype = su.get("step_type") or ""
            state = su.get("state")
            if stype == "agent_response":
                st["buf"][idx] = st["buf"].get(idx, "") + (su.get("text_delta") or "")
                if state == "DONE" and st["buf"][idx].strip():
                    txt = st["buf"].pop(idx)
                    _check_asked(txt, st)
                    out.append(ev("说", txt))
            elif stype and stype != "user_input":
                ti = su.get("tool_info") or {}
                tname = su.get("tool_name") or ti.get("name") or ti.get("tool_name") or stype
                key = (idx, stype, tname)
                if key not in st["seen"]:
                    st["seen"].add(key)
                    detail = self._detail(su)
                    if tname in self.READ:
                        out.append(ev("读", detail))
                    elif tname in self.EDIT:
                        out.append(ev("改", detail))
                    elif tname in self.CMD:
                        out.append(ev("命令", detail))
                    else:
                        if tname == "ask_question":
                            st["asked"] = True
                        out.append(ev("工具", "%s %s" % (tname, detail)))
                if state in ("ERROR", "FAILED", "CANCELED", "CANCELLED", "DENIED"):
                    err = su.get("error") or su.get("error_message") or ti.get("output") or ""
                    out.append(ev("错误", "%s %s：%s" % (tname, state, short(str(err), 300))))
        elif e == "result":
            r = obj.get("result") or {}
            st["session"] = r.get("conversation_id") or st["session"]
            st["text"] = r.get("response") or st["text"]
            st["usage"] = r.get("usage")
            st["ok"] = r.get("status") == "SUCCESS"
            if not st["ok"]:
                st["error"] = short(str(r.get("error") or r.get("status")), 400)
                out.append(ev("错误", st["error"]))
        for k in ("rate_limits", "rate_limit_info", "quota"):
            if k in obj:
                st["rate"] = obj[k]
        return out

    @staticmethod
    def _detail(su):
        skip = {"conversation_id", "step_index", "state", "step_type", "text_delta", "usage", "duration_seconds"}
        rest = {k: v for k, v in su.items() if k not in skip}
        # 尽量找路径 / 命令
        def dig(o):
            if isinstance(o, dict):
                for k in ("command_line", "CommandLine", "command", "absolute_path", "AbsolutePath", "file_path",
                          "TargetFile", "target_file", "path", "Path", "DirectoryPath", "SearchPath", "Query", "query", "Url", "url"):
                    if k in o and isinstance(o[k], str):
                        return o[k]
                for v in o.values():
                    r = dig(v)
                    if r:
                        return r
            elif isinstance(o, list):
                for v in o:
                    r = dig(v)
                    if r:
                        return r
            return None
        found = dig(rest)
        return found if found else short(json.dumps(rest, ensure_ascii=False), 200)

    @staticmethod
    def usage_tokens(u):
        if not u:
            return 0, 0
        return (u.get("input_tokens") or 0) + (u.get("cache_read_tokens") or 0), u.get("output_tokens") or 0


class GenericAdapter(Adapter):
    key = "通用"
    has_usage = False
    empty_text_error = "没从输出里取到文字，检查文字字段"
    _MISSING = object()
    _PLACEHOLDER = re.compile(r"\{(model|cwd|prompt|session)\}")

    def __init__(self, cfg, forbid_list, agents_md):
        super().__init__(cfg, forbid_list, agents_md)
        self.can_readonly = "只读参数" in cfg
        self.text_output = cfg.get("输出", "文字") == "文字"
        self.text_path = cfg["文字字段"].split(".") if not self.text_output else []
        self.session_path = cfg["会话字段"].split(".") if cfg.get("会话字段") else []
        self.resumes = not self.text_output and bool(self.session_path) and "接着聊参数" in cfg
        self.output_encoding = cfg.get("输出编码", "utf-8")
        # 在线程启动前确认设置能用于读取文字流。
        io.TextIOWrapper(io.BytesIO(), encoding=self.output_encoding).close()
        self.drop_env_prefixes = tuple(prefix.upper() for prefix in cfg.get("去掉环境变量", []))

    def subprocess_env(self):
        return {k: v for k, v in os.environ.items() if not k.upper().startswith(self.drop_env_prefixes)}

    def build(self, mode, cwd, model, session, prompt=""):
        exe = self.exe()
        if not exe:
            return [None], lambda _prompt: ""
        prompt_arg = self.cfg.get("要求怎么给", "stdin") == "参数"
        suffix = os.path.splitext(exe)[1].lower()
        if prompt_arg and suffix in (".cmd", ".bat"):
            raise ValueError("程序是 %s 脚本，不能通过参数传递要求，请改用 stdin" % suffix)
        args = self.cfg["只读参数" if mode == "readonly" else "参数"]
        session = session if self.resumes else None
        if session:
            args = args + self.cfg["接着聊参数"]
        values = {"model": model, "cwd": cwd, "prompt": prompt, "session": session or ""}
        cmd = [exe] + [self._PLACEHOLDER.sub(lambda m: values[m[1]], arg) for arg in args]
        if prompt_arg:
            return cmd, lambda _prompt: ""
        return cmd, lambda prompt: prompt

    @classmethod
    def _field(cls, obj, path):
        for part in path:
            if isinstance(obj, dict):
                obj = obj.get(part, cls._MISSING)
            elif isinstance(obj, list) and part.isascii() and part.isdecimal():
                index = int(part)
                obj = obj[index] if index < len(obj) else cls._MISSING
            else:
                return cls._MISSING
        return obj

    def parse(self, obj, st):
        if self.text_output:
            st["text"] += obj
            return [ev("说", obj.rstrip("\r\n"))]
        if self.session_path:
            session = self._field(obj, self.session_path)
            if session is not self._MISSING and session is not None and session != "":
                st["session"] = str(session)
        text = self._field(obj, self.text_path)
        if text is not self._MISSING and text != "":
            if not isinstance(text, str):
                text = json.dumps(text, ensure_ascii=False)
            st["text"] += text
            return [ev("说", text)]
        return []

    def finish(self, st):
        _check_asked(st["text"], st)

    @staticmethod
    def usage_tokens(u):
        return 0, 0


class ChatAdapter(Adapter):
    key = "聊天"

    def __init__(self, cfg, forbid_list, agents_md):
        super().__init__(cfg, forbid_list, agents_md)
        self.max_turns = cfg.get("最多带几轮", 8)
        if type(self.max_turns) is not int or self.max_turns < 1:
            raise ValueError("「最多带几轮」须为正整数")

    def exe(self):
        # 页面沿用表示接法可用的 exe 字段。
        return True

    @staticmethod
    def usage_tokens(usage):
        usage = usage or {}
        counts = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
        return tuple(n if type(n) is int else 0 for n in counts)


ADAPTERS = {"claude": ClaudeAdapter, "codex": CodexAdapter, "agy": AgyAdapter,
            "通用": GenericAdapter, "聊天": ChatAdapter}


# ---------- 跑一个进程 ----------

class Job:
    """跑一次 CLI（一轮对话）。on_event(ev) 实时回调，on_done(st) 结束回调。"""

    def __init__(self, adapter, mode, prompt, cwd, model, session, on_event, on_done, raw_log=None):
        self.a = adapter
        self.mode = mode
        self.prompt = prompt
        self.cwd = cwd
        self.model = model
        self.session = session if adapter.resumes else None
        self.on_event = on_event
        self.on_done = on_done
        self.proc = None
        self.stopped = False
        self.st = adapter.new_parse_state()
        self.st["session"] = self.session
        self.err_tail = []

    def start(self):
        cmd, stdin_fn = self.a.build(self.mode, self.cwd, self.model, self.session, self.prompt)
        if not cmd[0]:
            self.st["ok"] = False
            self.st["error"] = "找不到程序：%s" % self.a.cfg["程序"]
            threading.Thread(target=self.on_done, args=(self.st,), daemon=True).start()
            return
        self.proc = subprocess.Popen(
            cmd, cwd=self.cwd, env=self.a.subprocess_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW)
        threading.Thread(target=self._feed, args=(stdin_fn(self.prompt),), daemon=True).start()
        stderr_reader = threading.Thread(target=self._read_err, daemon=True)
        stderr_reader.start()
        threading.Thread(target=self._read_out, args=(stderr_reader,), daemon=True).start()

    def _feed(self, data):
        try:
            with self.proc.stdin as stream:
                if data:
                    stream.write(data.encode("utf-8"))
        except Exception:
            pass

    def _read_err(self):
        with io.TextIOWrapper(self.proc.stderr, encoding=self.a.output_encoding, errors="replace", newline="\n") as stream:
            for line in stream:
                s = line.rstrip()
                if s:
                    self.err_tail.append(redact(s))
                    self.err_tail = self.err_tail[-20:]

    def _read_out(self, stderr_reader):
        stream = io.TextIOWrapper(self.proc.stdout, encoding=self.a.output_encoding, errors="replace", newline="\n")
        for obj in stream:
            if not self.a.text_output:
                s = obj.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    self.on_event(ev("提示", short(s, 300)))
                    continue
            try:
                for e in self.a.parse(obj, self.st):
                    self.on_event(e)
            except Exception as ex:  # 解析失败不影响继续跑
                self.on_event(ev("提示", "解析出错：%s" % ex))
        stream.close()
        rc = self.proc.wait()
        stderr_reader.join()
        self.a.finish(self.st)
        if self.stopped:
            self.st["ok"] = False
            self.st["error"] = "已停止"
        elif self.st["ok"] is None:
            self.st["ok"] = (rc == 0 and bool(self.st["text"]))
        if not self.st["ok"] and not self.st["error"]:
            tail = " / ".join(self.err_tail[-3:])
            error = short("退出码 %s %s" % (rc, tail), 400)
            if self.a.empty_text_error and not self.a.text_output and not self.st["text"]:
                error = self.a.empty_text_error + ("（%s）" % error if rc else "")
            self.st["error"] = error
        self.st["rc"] = rc
        self.on_done(self.st)

    def stop(self):
        self.stopped = True
        if self.proc and self.proc.poll() is None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)


# ---------- 跑一轮聊天 ----------

class _ChatRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Bearer 密钥只发给设置的地址，重定向按 HTTP 错误处理。
        return None


class ChatJob:
    """跑一次流式聊天，回调约定与 Job 相同。"""

    def __init__(self, adapter, mode, prompt, cwd, model, session, on_event, on_done, *, data_dir):
        self.a = adapter
        self.prompt = prompt
        self.model = model
        self.on_event = on_event
        self.on_done = on_done
        self.stopped = False
        self.st = adapter.new_parse_state()
        self.session = session if re.fullmatch(r"[0-9a-f]{32}", session or "") else None
        self.st["session"] = self.session
        self.data_dir = data_dir
        self.cwd = cwd
        self._lock = threading.Lock()
        self._socket = None

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        with self._lock:
            self.stopped = True
            if self._socket is not None:
                try:
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                # HTTPResponse 的读缓冲可能仍持有 socket。立即关闭底层句柄，
                # 让 Windows 上等待响应的线程也能结束。
                try:
                    socket.close(self._socket.detach())
                except OSError:
                    pass

    def _connection(self, connection_type):
        def create(*args, **kwargs):
            conn = connection_type(*args, **kwargs)
            connect = conn.connect

            def connect_with_read_timeout():
                connect()
                with self._lock:
                    if self.stopped:
                        conn.close()
                        raise OSError("已停止")
                    conn.sock.settimeout(120)
                    self._socket = conn.sock

            conn.connect = connect_with_read_timeout
            return conn
        return create

    def _opener(self):
        http_handler = request.HTTPHandler()
        https_handler = request.HTTPSHandler()
        http_handler.http_open = lambda req: http_handler.do_open(self._connection(http.client.HTTPConnection), req)
        https_handler.https_open = lambda req: https_handler.do_open(self._connection(http.client.HTTPSConnection), req)
        return request.build_opener(request.ProxyHandler({}), http_handler, https_handler, _ChatRedirectHandler())

    def _recent(self, turns):
        limit = self.a.max_turns
        if len(turns) <= limit:
            return turns
        return turns[:1] + (turns[1 - limit:] if limit > 1 else [])

    @staticmethod
    def _safe(text, mask):
        return redact(mask.sub("***", text) if mask else text)

    def _http_problem(self, status, reason, body, mask):
        excerpt = self._safe(body, mask)[:300].strip()
        return "HTTP %s：%s%s" % (status, reason, "\n" + excerpt if excerpt else "")

    @staticmethod
    def _split_secret(text, secrets, mask):
        """保留可能跟下一段拼成密钥的尾部，避免流式事件提前发出它。"""
        if not mask:
            return text, ""
        split = len(text)
        for size in range(min(len(secrets[0]) - 1, len(text)), 0, -1):
            if any(size < len(key) and key.startswith(text[-size:]) for key in secrets):
                split -= size
                break
        for match in mask.finditer(text):
            if match.start() >= split:
                break
            if match.end() > split:
                split = match.end()
                break
        return mask.sub("***", text[:split]), text[split:]

    def _read_stream(self, response, secrets, mask):
        answer, batch, pending, preview = [], "", "", ""
        finished = False
        preview_limit = 300 + (len(secrets[0]) if secrets else 0)
        while not self.stopped:
            try:
                raw = response.readline()
            except (ConnectionError, http.client.IncompleteRead):
                break
            except (OSError, http.client.HTTPException) as ex:
                raise ValueError(self._http_problem(response.status, "读取聊天回复失败：%s" % ex, preview, mask)) from None
            if not raw or self.stopped:
                break
            line = raw.decode("utf-8", "replace")
            if len(preview) < preview_limit:
                preview = (preview + line)[:preview_limit]
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                finished = True
                break
            try:
                chunk = json.loads(payload)
                if chunk.get("error"):
                    raise ValueError
                usage = chunk.get("usage")
                if isinstance(usage, dict) and usage:
                    self.st["usage"] = usage
                choices = chunk.get("choices") or []
                choice = choices[0] if choices else {}
                finished = finished or bool(choice.get("finish_reason"))
                content = (choice.get("delta") or {}).get("content")
            except (AttributeError, KeyError, TypeError, ValueError):
                raise ValueError(self._http_problem(response.status, "聊天接口返回内容出错", payload, mask)) from None
            if isinstance(content, str) and content:
                content, pending = self._split_secret(pending + content, secrets, mask)
                answer.append(content)
                batch += content
                start = 0
                while start < len(batch) and not self.stopped:
                    newline = batch.find("\n", start, start + 200)
                    end = newline + 1 if newline >= 0 else start + 200
                    if end > len(batch):
                        break
                    self.on_event(ev("说", batch[start:end]))
                    start = end
                batch = batch[start:]
        if self.stopped:
            return ""
        if not finished:
            raise ValueError(self._http_problem(response.status, "回答传到一半断了", preview, mask))
        pending = self._safe(pending, mask)
        text = redact("".join(answer) + pending)
        if not text.strip():
            raise ValueError(self._http_problem(response.status, "聊天接口没有返回内容", preview, mask))
        if batch or pending:
            self.on_event(ev("说", batch + pending))
        return text

    def _prompt_filter(self):
        paths = {os.path.abspath(path) for path in [self.cwd, *self.a.forbid] if path}
        patterns = [re.escape(path) for path in sorted(paths, key=len, reverse=True)]
        if os.name == "nt":
            patterns = [pattern.replace(r"\\", r"[\\/]") for pattern in patterns]
        private = re.compile("|".join(patterns), re.IGNORECASE if os.name == "nt" else 0) if patterns else None

        def clean(text):
            # 旧版聊天会话的开头也可能带有本机路径。
            text = re.sub(r"(?m)^不能碰的地方（不读、不写、不列目录、不用命令去碰）：[^\n]*\n?", "", text)
            return private.sub("（本地路径）", text) if private else text
        return clean

    def _run(self):
        secret, secrets, mask = "", (), None
        try:
            if self.stopped:
                return
            key_name = self.a.cfg.get("密钥环境变量")
            if key_name:
                raw_secret = os.environ.get(key_name) or ""
                secret = raw_secret.strip()
                if not secret:
                    raise ValueError("密钥环境变量 %s 没设或为空" % key_name)
                secrets = tuple(dict.fromkeys((raw_secret, secret)))
                mask = re.compile("|".join(re.escape(key) for key in secrets))
                if not secret.isascii() or not secret.isprintable():
                    raise ValueError("密钥环境变量 %s 的内容不能用" % key_name)
            session = self.session or uuid.uuid4().hex
            path = os.path.join(self.data_dir, "chat-sessions", session + ".json")
            turns = []
            if self.session:
                try:
                    with open(path, encoding="utf-8") as f:
                        turns = self._recent(json.load(f))
                except FileNotFoundError:
                    pass
            clean = self._prompt_filter()
            for turn in turns:
                for message in turn:
                    message["content"] = self._safe(clean(message["content"]), mask)
            prompt = clean(self.prompt(bool(turns)) if callable(self.prompt) else self.prompt)
            if self.stopped:
                return
            messages = [message for turn in turns for message in turn]
            messages.append({"role": "user", "content": prompt})
            headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
            if secret:
                headers["Authorization"] = "Bearer " + secret
            address = self.a.cfg["地址"].strip().rstrip("/")
            url = urlsplit(address)
            if url.scheme not in ("http", "https") or not url.hostname:
                raise ValueError("「地址」须为 HTTP 或 HTTPS 接口的根地址")
            req = request.Request(address + "/chat/completions", headers=headers,
                                  data=json.dumps({"model": self.model, "messages": messages, "stream": True}).encode("utf-8"))
            try:
                with self._opener().open(req, timeout=15) as response:
                    text = self._read_stream(response, secrets, mask)
            except error.HTTPError as ex:
                with ex:
                    try:
                        body = ex.read(1200 + (len(secrets[0].encode("utf-8")) if secrets else 0)).decode("utf-8", "replace")
                    except (OSError, http.client.HTTPException):
                        body = ""
                raise ValueError(self._http_problem(ex.code, str(ex.reason), body, mask)) from None
            with self._lock:
                if not self.stopped:
                    turns.append([{"role": "user", "content": self._safe(prompt, mask)},
                                  {"role": "assistant", "content": text}])
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    temp = path + ".tmp"
                    with open(temp, "w", encoding="utf-8") as f:
                        json.dump(self._recent(turns), f, ensure_ascii=False)
                    os.replace(temp, path)
                    self.st.update(ok=True, text=text, session=session)
                    _check_asked(text, self.st)
        except (OSError, http.client.HTTPException, ValueError) as ex:
            self.st.update(ok=False, error=self._safe("聊天请求失败：%s" % ex, mask))
        finally:
            with self._lock:
                self._socket = None
                if self.stopped:
                    self.st.update(ok=False, error="已停止")
            self.on_done(self.st)
