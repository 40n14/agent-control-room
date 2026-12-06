from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import threading
import unittest
from unittest.mock import patch
import uuid

import runner
from test_lead import FakeJob, fenced


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
KEY_NAME = "ZK_CHAT_TEST_KEY"
FAKE_KEY = "fake-credential"


def chat_config(address="http://127.0.0.1:1/v1", **settings):
    return {"接法": "聊天", "名字": "聊天主管", "地址": address, "默认模型": "demo-chat", **settings}


def cli_config(name, **settings):
    return {"接法": "codex", "名字": name, "默认模型": "demo-code", "程序": "fake-code-cli", **settings}


def generic_work_config():
    return {"接法": "通用", "名字": "只写通用接法", "程序": "fake-cli", "参数": []}


def sse(text=None, **fields):
    choices = [] if text is None else [{"delta": {"content": text}}]
    chunk = json.dumps({"choices": choices, **fields}, ensure_ascii=False)
    return ("data: " + chunk + "\n\n").encode("utf-8")


DONE = b"data: [DONE]\n\n"


class FakeChatHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers.get("Authorization"), payload))
        status, parts = self.server.replies.popleft()
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if status == 200 else "text/plain")
        self.end_headers()
        try:
            for part in parts:
                self.wfile.write(part)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class ChatWorkspace(unittest.TestCase):
    def setUp(self):
        self.folder = HERE / ("chat-run-" + uuid.uuid4().hex)
        self.folder.mkdir()
        self.addCleanup(self.remove_workspace)
        self.project = self.folder / "project"
        self.project.mkdir()

    def remove_workspace(self):
        folder = self.folder.resolve()
        if folder.parent != HERE or not folder.name.startswith("chat-run-"):
            raise ValueError("测试目录不在预期范围")
        shutil.rmtree(folder)

    def load_server(self, agents, **settings):
        for name in ("server.py", "runner.py"):
            shutil.copyfile(ROOT / name, self.folder / name)
        config = {
            "agents": agents, "默认项目文件夹": str(self.project),
            "大活先确认计划": False, **settings,
        }
        (self.folder / "config.json").write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("server", self.folder / "server.py")
        module = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(self.folder), *sys.path]), patch.dict(sys.modules):
            sys.modules.pop("runner", None)
            sys.modules["server"] = module
            spec.loader.exec_module(module)
        for path in (module.DATA, module.LOGS, module.SNAP):
            Path(path).mkdir(exist_ok=True)
        return module

    def task_request(self, agent, **fields):
        return {"agent": agent, "project": str(self.project), "prompt": "大活目标", **fields}


class ChatJobTests(ChatWorkspace):
    def setUp(self):
        super().setUp()
        http = ThreadingHTTPServer(("127.0.0.1", 0), FakeChatHandler)
        http.requests = []
        http.replies = deque()
        self.http = http
        self.address = "http://127.0.0.1:%s/v1" % http.server_port
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()

        def close():
            http.shutdown()
            thread.join()
            http.server_close()
        self.addCleanup(close)

    def start_chat(self, *, prompt="这一轮", session=None, settings=None, mode="readonly"):
        adapter = runner.ChatAdapter(chat_config(**{"address": self.address, **(settings or {})}), [], "")
        events, result = [], []
        done = threading.Event()

        def complete(st):
            result.append(st)
            done.set()
        job = runner.ChatJob(adapter, mode, prompt, str(self.project), "demo-chat", session,
                            events.append, complete, data_dir=self.folder)
        job.start()
        return job, events, result, done

    def call_chat(self, **kwargs):
        job, events, result, done = self.start_chat(**kwargs)
        self.assertTrue(done.wait(5), "聊天请求未结束")
        return result[0], events

    def test_stream_events_and_usage(self):
        usage = {"prompt_tokens": 11, "completion_tokens": 13, "total_tokens": 24}
        self.http.replies.append((200, [sse("第一"), sse("行\n"), sse("补充"), sse(usage=usage), DONE]))
        state, events = self.call_chat(mode="work")
        self.assertTrue(state["ok"], state)
        self.assertEqual(state["text"], "第一行\n补充")
        self.assertEqual(state["usage"], usage)
        self.assertEqual([(e["k"], e["x"]) for e in events], [("说", "第一行\n"), ("说", "补充")])
        self.assertEqual(self.http.requests[0], ("/v1/chat/completions", None, {
            "model": "demo-chat", "messages": [{"role": "user", "content": "这一轮"}], "stream": True
        }))

    def test_long_unbroken_answer_flushes_while_stream_is_open(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def parts():
            yield sse("字" * 200)
            release.wait(5)
            yield sse("末")
            yield DONE
        self.http.replies.append((200, parts()))
        first_event, finished = threading.Event(), threading.Event()
        adapter = runner.ChatAdapter(chat_config(self.address), [], "")
        job = runner.ChatJob(adapter, "readonly", "测试", str(self.project), "demo-chat", None,
                             lambda _: first_event.set(), lambda _: finished.set(), data_dir=self.folder)
        job.start()
        self.assertTrue(first_event.wait(3), "200 字后应在连接结束前发出事件")
        self.assertFalse(finished.is_set())
        release.set()
        self.assertTrue(finished.wait(5))

    def test_resume_keeps_first_and_latest_turns_in_order(self):
        session = None
        for turn in range(1, 6):
            self.http.replies.append((200, [sse("回答%s" % turn), DONE]))
            state, _ = self.call_chat(prompt="要求%s" % turn, session=session, settings={"最多带几轮": 3})
            self.assertTrue(state["ok"], state)
            if session is not None:
                self.assertEqual(state["session"], session)
            session = state["session"]
        requests = [r[2]["messages"] for r in self.http.requests]
        self.assertEqual([m["content"] for m in requests[2]], ["要求1", "回答1", "要求2", "回答2", "要求3"])
        self.assertEqual([m["content"] for m in requests[4]],
                         ["要求1", "回答1", "要求3", "回答3", "要求4", "回答4", "要求5"])
        self.assertEqual([m["role"] for m in requests[4]], ["user", "assistant"] * 3 + ["user"])
        files = list((self.folder / "chat-sessions").iterdir())
        self.assertEqual([f.name for f in files], [session + ".json"])
        turns = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual([t[0]["content"] for t in turns], ["要求1", "要求4", "要求5"])

    def test_bearer_is_used_and_echo_is_redacted_in_events_and_storage(self):
        s = self.load_server({"chat": chat_config(self.address, 密钥环境变量=KEY_NAME)})
        self.http.replies.append((200, [sse("一" * 200 + FAKE_KEY[:6]), sse(FAKE_KEY[6:] + "\n结束"), DONE]))
        finished = threading.Event()
        result = []

        def complete(st, job):
            result.append((st, job))
            finished.set()

        with patch.object(os, "environ", {KEY_NAME: FAKE_KEY}):
            with s.L:
                s.start_job("chat", "readonly", "要求", str(self.project), "demo-chat", None,
                            ("disc", 1, "发言"), complete)
            self.assertTrue(finished.wait(5))
            with s.L:
                state, job = result[0]
                self.assertIsInstance(job, s.runner.ChatJob)
                self.assertTrue(state["ok"], state)
                self.assertTrue(state["text"].endswith("***\n结束"))
                self.assertIsNone(state["usage"])
                self.assertIsNone(s.quota_view("chat")["today"])
                self.assertNotIn(FAKE_KEY, str(s.get_events("disc", 1)))
                self.assertNotIn(FAKE_KEY[:6], str(s.get_events("disc", 1)))
        self.assertEqual(self.http.requests[0][1], "Bearer " + FAKE_KEY)
        for f in Path(s.DATA).rglob("*"):
            if f.is_file():
                self.assertNotIn(FAKE_KEY, f.read_text(encoding="utf-8"), f.name)

    def test_key_named_but_empty_fails_before_request(self):
        for environment in ({}, {KEY_NAME: ""}):
            with self.subTest(environment=environment), patch.object(os, "environ", environment):
                state, events = self.call_chat(settings={"密钥环境变量": KEY_NAME})
                self.assertFalse(state["ok"])
                self.assertIn(KEY_NAME, state["error"])
                self.assertIn("没设", state["error"])
                self.assertEqual(self.http.requests, [])
                self.assertEqual(events, [])

    def test_http_500_reports_status_redacted_body_and_limit(self):
        body = ("服务出错 " + FAKE_KEY + " sk-" + "a" * 24 + "长" * 350 + "末尾").encode()
        self.http.replies.append((500, [body]))
        with patch.object(os, "environ", {KEY_NAME: FAKE_KEY}):
            state, _ = self.call_chat(settings={"密钥环境变量": KEY_NAME})
        self.assertFalse(state["ok"])
        self.assertIn("HTTP 500", state["error"])
        self.assertIn("服务出错 *** ***", state["error"])
        self.assertNotIn(FAKE_KEY, state["error"])
        self.assertNotIn("末尾", state["error"])
        self.assertLessEqual(len(state["error"].splitlines()[-1]), 300)

    def test_connection_refused(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            address = "http://127.0.0.1:%s/v1" % listener.getsockname()[1]
            state, _ = self.call_chat(settings={"address": address})
        self.assertFalse(state["ok"])
        self.assertIn("聊天请求失败", state["error"])
        self.assertTrue(state["error"].split("：", 1)[1])

    def test_empty_content(self):
        self.http.replies.append((200, [sse(usage={"prompt_tokens": 2}), DONE]))
        state, events = self.call_chat()
        self.assertFalse(state["ok"])
        self.assertIn("HTTP 200", state["error"])
        self.assertIn("没有返回内容", state["error"])
        self.assertEqual(events, [])
        self.assertEqual(state["text"], "")

    def test_stop_interrupts_blocked_read_without_waiting_for_server(self):
        release = threading.Event()
        reading = threading.Event()
        self.addCleanup(release.set)

        def parts():
            yield sse("先说\n")
            reading.set()
            release.wait(8)
            yield DONE
        self.http.replies.append((200, parts()))
        connection_timeout = []
        connect = runner.http.client.HTTPConnection.connect

        def observe_connect(conn):
            connection_timeout.append(conn.timeout)
            return connect(conn)

        with patch.object(runner.http.client.HTTPConnection, "connect", observe_connect):
            job, _, result, done = self.start_chat()
            self.assertTrue(reading.wait(5))
            self.assertEqual(connection_timeout, [15])
            self.assertEqual(job._socket.gettimeout(), 120)
            job.stop()
        self.assertTrue(done.wait(3), "服务器还没结束响应，stop() 应已唤醒读取和回调")
        self.assertTrue(job.stopped)
        self.assertFalse(result[0]["ok"])
        self.assertEqual(result[0]["error"], "已停止")
        self.assertFalse((self.folder / "chat-sessions").exists())
        release.set()

    def test_question_uses_full_answer_and_ignores_code_fence(self):
        fence = "```"
        self.http.replies.append((200, [sse(f"{fence}\n【要问】例子\n{fence}\n【要"), sse("问】选哪种？"), DONE]))
        state, _ = self.call_chat()
        self.assertTrue(state["ok"], state)
        self.assertTrue(state["asked"])
        self.assertEqual(state["question"], "选哪种？")



class ChatDispatchTests(ChatWorkspace):
    def issue(self, s, agent, **fields):
        reply = s.api_new_task(self.task_request(agent, **fields))
        self.assertTrue(reply.get("ok"), reply)
        return s.find_task(reply["id"])

    def test_chat_can_lead_review_and_speak_but_cannot_receive_work(self):
        s = self.load_server({"chat": chat_config(别名=["聊天模型"]), "cli": cli_config("代码")})
        view = s.agent_view("chat")
        self.assertTrue(view["chat_only"])
        self.assertTrue(view["exe"])
        self.assertTrue(view["can_lead"] and view["can_review"])
        self.assertFalse(view["can_do"])
        refused = s.api_new_task(self.task_request("chat"))
        self.assertIn("只聊天", refused["error"])
        self.assertNotIn("task_id", s.api_chat_send({"text": "派活 @chat 写代码"}))
        self.assertIn("只聊天", s.CHAT["messages"][-1]["text"])

        t = self.issue(s, "!lead", lead="chat")
        self.assertEqual(t["lead"], "chat")
        self.assertEqual(s.doers(t), ["cli"])
        cli_task = self.issue(s, "cli", reviewer="chat")
        self.assertEqual(s.pick_reviewer(cli_task), "chat")
        cli_lead = self.issue(s, "!lead", lead="cli")
        self.assertEqual(s.doers(cli_lead), [])
        items, notes = s.lead_items([{"agent": "chat", "prompt": "写代码"}], "cli", [], 6)
        self.assertEqual(items, [])
        self.assertIn("只聊天，不能当做方", " ".join(notes))
        self.assertTrue(s.api_chat_send({"text": "@聊天模型 请发言"}).get("ok"))
        self.assertEqual(s.CHAT["queue"], ["chat"])
        discussion = s.api_new_disc({"topic": "讨论", "agents": ["chat", "cli"]})
        self.assertTrue(discussion.get("ok"), discussion)

    def test_manifest_skips_forbidden_paths_and_keeps_other_files(self):
        nested = self.project / "folder"
        forbidden = nested / "excluded-dir"
        forbidden_file = nested / "excluded-file.txt"
        s = self.load_server(
            {"chat": chat_config(), "cli": cli_config("代码")},
            不能碰的地方=[str(forbidden), str(forbidden_file)],
            不能碰的文件夹名=["excluded-name"],
            AGENTS文件="示例规矩.md",
        )
        for directory in (forbidden, self.project / "excluded-name", self.project / ".cache",
                          self.project / "node_modules", self.project / "__pycache__"):
            directory.mkdir(parents=True)
            (directory / "never-listed.txt").write_bytes(b"x")
        forbidden_file.write_bytes(b"x")
        (nested / "visible.txt").write_bytes(b"abc")
        (self.project / "top.txt").write_bytes(b"ab")
        parent = s.new_task("计划", str(self.project), "chat", "demo-chat", None, lead="chat")
        parent.update(watch_round=1, watch_budget_round=0)
        for prompt in (s.plan_prompt(parent), s.talk_prompt(parent, "run"), s.watch_next_prompt(parent)):
            prompt = prompt(False) if callable(prompt) else prompt
            self.assertIn("你看不到文件内容", prompt)
            self.assertIn("项目文件清单", prompt)
            self.assertIn(os.path.join("folder", "visible.txt") + "  3 字节", prompt)
            self.assertIn("top.txt  2 字节", prompt)
            self.assertNotIn("never-listed.txt", prompt)
            self.assertNotIn("excluded-file.txt", s.project_file_list(str(self.project)))
            self.assertNotIn("先读 示例规矩.md", prompt)
        cli = s.new_task("计划", str(self.project), "cli", "demo-code", None, lead="cli")
        with patch.object(s, "project_file_list", side_effect=AssertionError("CLI 不需要文件清单")):
            cli_prompt = s.plan_prompt(cli)
        self.assertNotIn("项目文件清单", cli_prompt)
        self.assertIn("先读 示例规矩.md", cli_prompt)
        child = s.new_task("执行", str(self.project), "cli", "demo-code", None, parent=parent["id"])
        child["reviewer"] = "chat"
        parent["children"].append(child["id"])
        for prompt in (s.accept_prompt(parent, child, "完成", "快照", "+示例"),
                       s.review_prompt(child, "快照", "+示例")):
            prompt = prompt(False) if callable(prompt) else prompt
            self.assertIn("+示例", prompt)
            self.assertNotIn("项目文件清单", prompt)
        with patch.object(s, "FORBID", [s.norm(self.project.anchor)]):
            self.assertEqual(s.project_file_list(str(self.project)), "（没有可列出的文件）")

    def test_manifest_caps_at_300_entries_and_reports_exact_remaining(self):
        s = self.load_server({"chat": chat_config()})
        for i in range(304):
            (self.project / ("file-%03d.txt" % i)).write_bytes(b"x")
        parent = self.issue(s, "!lead", lead="chat")
        prompt = s.plan_prompt(parent)
        prompt = prompt(False) if callable(prompt) else prompt
        self.assertIn("file-299.txt", prompt)
        self.assertNotIn("file-300.txt", prompt)
        self.assertEqual(sum(row.startswith("file-") for row in prompt.splitlines()), 300)
        self.assertIn("还有更多没列。", prompt)

    def test_roles_restrict_dispatch_but_do_not_restrict_conversation(self):
        s = self.load_server({
            "lead": cli_config("只当主管", 能当=["主管"]),
            "review": cli_config("只检查", 能当=["检查"]),
            "write": cli_config("只当做方", 能当=["做方"]),
            "generic": {**generic_work_config(), "能当": ["主管", "做方", "检查"]},
            "chat": chat_config(能当=["检查", "做方"]),
            "plain": cli_config("全能"),
        })
        self.assertEqual([s.ADAPTERS[k].roles for k in s.KEYS], [
            {"主管"}, {"检查"}, {"做方"}, {"做方"}, {"检查"}, {"主管", "做方", "检查"}
        ])
        self.assertIn("能当", s.api_new_task(self.task_request("lead"))["error"])
        self.assertIn("能当", s.api_new_task(self.task_request("!lead", lead="write"))["error"])
        self.assertIn("没有配置只读参数", s.api_new_task(self.task_request("!lead", lead="generic"))["error"])
        big = self.issue(s, "!lead", lead="lead")
        self.assertEqual(s.doers(big), ["write", "generic", "plain"])
        work = self.issue(s, "write", reviewer="lead")
        s.S["agents_on"].update(chat=False, plain=False)
        self.assertEqual(s.pick_reviewer(work), "review")
        self.assertTrue(s.api_chat_send({"text": "@write 能否发言"}).get("ok"))
        self.assertEqual(s.CHAT["queue"], ["write"])
        result = s.api_new_disc({"topic": "只读", "agents": ["write", "review"]})
        self.assertTrue(result.get("ok"), result)

    def test_empty_role_intersections_are_logged_at_startup(self):
        configs = (chat_config(能当=["做方"]), {**generic_work_config(), "能当": ["检查"]}, cli_config("无角色", 能当=[]))
        for config in configs:
            with self.subTest(config=config):
                with self.assertRaisesRegex(ValueError, "bad.*能当.*没有交集"):
                    self.load_server({"bad": config})
        log = (self.folder / "data" / "server.log").read_text(encoding="utf-8")
        self.assertEqual(log.count("读取 config.json 失败"), 3)
        self.assertIn("bad", log)
        self.assertIn("能当", log)

    def test_invalid_pairs_are_logged_at_startup(self):
        agents = {"lead": cli_config("主管", 能当=["主管"]),
                  "worker": cli_config("做方", 能当=["做方"]), "chat": chat_config()}
        valid = {"名字": "同家", "主管": "lead", "做方": ["worker"]}
        cases = (({"主管": "unknown"}, "主管.*unknown"), ({"主管": "worker"}, "主管.*worker"),
                 ({"做方": ["unknown"]}, "做方.*unknown"), ({"做方": ["chat"]}, "做方.*chat"))
        for invalid, message in cases:
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, message):
                    self.load_server(agents, 搭档=[{**valid, **invalid}])
        log = (self.folder / "data" / "server.log").read_text(encoding="utf-8")
        self.assertEqual(log.count("读取 config.json 失败"), len(cases))
        self.assertIn("同家", log)

    def test_pair_selects_lead_and_keeps_allowed_workers_after_reload(self):
        config = {"chat": chat_config(), "a": cli_config("做方甲"), "b": cli_config("做方乙"),
                  "c": cli_config("其他做方")}
        s = self.load_server(config, 搭档=[{"名字": "一组", "主管": "chat", "做方": ["a", "b"]}])
        self.assertIn("没有这个搭档", s.api_new_task(self.task_request("!lead", pair="不存在"))["error"])
        parent = self.issue(s, "!lead", pair="一组")
        self.assertEqual((parent["lead"], parent["pair_doers"]), ("chat", ["a", "b"]))
        self.assertEqual(s.doers(parent), ["a", "b"])
        s.S["agents_on"]["b"] = False
        s.save()
        s.S["tasks"].clear()
        s.load()
        parent = s.find_task(parent["id"])
        self.assertEqual(s.doers(parent), ["a"])
        items, notes = s.lead_items([{"agent": k, "prompt": "要求"} for k in "abc"], "chat", s.doers(parent), 6)
        self.assertEqual([item["agent"] for item in items], ["a"])
        self.assertIn("已关闭", " ".join(notes))
        self.assertIn("搭档名单以外", " ".join(notes))
        independent = self.issue(s, "!lead", lead="chat")
        self.assertEqual(s.doers(independent), ["a", "c"])
        with patch.object(s.runner, "find_exe", return_value=None):
            self.assertEqual(s.state_view()["pairs"], [{"name": "一组", "lead": "chat"}])

    def test_two_roles_using_the_same_cli_complete_a_paired_task(self):
        s = self.load_server({
            "lead": cli_config("同家主管", 能当=["主管", "检查"]),
            "worker": cli_config("同家做方", 能当=["做方"]),
        }, 搭档=[{"名字": "同家", "主管": "lead", "做方": ["worker"]}])
        self.assertIs(type(s.ADAPTERS["lead"]), type(s.ADAPTERS["worker"]))
        self.assertEqual(s.ADAPTERS["lead"].cfg["程序"], s.ADAPTERS["worker"].cfg["程序"])
        s.make_baseline = lambda _: None
        s.compute_diff = lambda _: ("快照", "+改动示例")
        calls = []

        def start(agent, mode, prompt, cwd, model, session, ref, done):
            self.assertNotIn(agent, s.RUNNING)
            job = FakeJob(agent, mode, prompt, model, session, ref, done)
            calls.append(job)
            s.RUNNING[agent] = {"job": job, "ref": ref}

        def reply(agent, text, session=None):
            job = s.RUNNING.pop(agent)["job"]
            job.done({"ok": True, "text": text, "session": session}, job)

        s.start_job = start
        parent = self.issue(s, "!lead", pair="同家", reviewer="lead")
        s.tick()
        self.assertIn("worker=同家做方", calls[-1].prompt)
        reply("lead", fenced({"action": "plan", "items": [{"agent": "worker", "prompt": "做任务"}]}), "lead-session")
        s.tick()
        reply("worker", "做完了")
        s.tick()
        self.assertIn("+改动示例", calls[-1].prompt)
        reply("lead", "无问题")
        s.tick()
        self.assertIn("+改动示例", calls[-1].prompt)
        self.assertEqual(calls[-1].session, "lead-session")
        reply("lead", fenced({"action": "accept", "note": "通过"}))
        s.tick()
        reply("lead", "全部做完")
        self.assertTrue(s.api_task_action(parent["id"], "approve", {}).get("ok"))
        self.assertEqual(parent["status"], "完成")
        self.assertEqual(s.find_task(parent["children"][0])["status"], "完成")
        self.assertEqual([(job.agent, job.mode) for job in calls],
                         [("lead", "readonly"), ("worker", "work")] + [("lead", "readonly")] * 3)
