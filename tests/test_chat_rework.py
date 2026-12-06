"""聊天接法返工的回归测试。"""
from collections import deque
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
from unittest.mock import patch
import uuid

import runner
from test_chat import ChatWorkspace, DONE, FakeChatHandler, KEY_NAME, chat_config, cli_config, sse


class ChatReworkTests(ChatWorkspace):
    def setUp(self):
        super().setUp()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), FakeChatHandler)
        self.http.requests = []
        self.http.replies = deque()
        self.address = "http://127.0.0.1:%s/v1" % self.http.server_port
        thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()

        def close():
            self.http.shutdown()
            thread.join()
            self.http.server_close()
        self.addCleanup(close)

    def call_chat(self, *, prompt="要求", session=None, **settings):
        adapter = runner.ChatAdapter(chat_config(self.address, **settings), [], "")
        finished, result, events = threading.Event(), [], []

        def complete(st):
            result.append(st)
            finished.set()

        job = runner.ChatJob(adapter, "readonly", prompt, str(self.project), "demo-chat", session,
                             events.append, complete, data_dir=self.folder)
        job.start()
        self.assertTrue(finished.wait(5), "聊天请求未结束")
        return result[0], events

    def tick_chat(self, server):
        original_run = server.runner.ChatJob._run
        finished, result = threading.Event(), []

        def run(job):
            try:
                original_run(job)
            finally:
                result.append(job.st)
                finished.set()

        with patch.object(server.runner.ChatJob, "_run", run):
            server.tick()
            self.assertTrue(finished.wait(5), "调度的聊天任务未结束")
        return result[0]

    def newest_messages(self):
        return self.http.requests[-1][2]["messages"]

    def test_invalid_key_is_rejected_before_sending(self):
        for key in ("fake\nkey", "fake\tkey", "fake\x7fkey", "fake密钥"):
            with self.subTest(key=key), patch.object(os, "environ", {KEY_NAME: key}):
                state, events = self.call_chat(密钥环境变量=KEY_NAME)
                self.assertFalse(state["ok"])
                self.assertIn("密钥环境变量 %s 的内容不能用" % KEY_NAME, state["error"])
                self.assertNotIn(key, state["error"])
                self.assertEqual(events, [])
        self.assertEqual(self.http.requests, [])

    def test_literal_credentials_are_redacted_in_server_outputs(self):
        s = self.load_server({"chat": chat_config(self.address, 密钥环境变量=KEY_NAME), "cli": cli_config("做方")})
        for raw in ("K9!", "demo+short/value=one:2", "  demo+trail/end=key:3\r\n"):
            with self.subTest(key=raw), patch.object(os, "environ", {KEY_NAME: raw}):
                key = raw.strip()
                midpoint = len(raw) // 2
                s.api_chat_send({"text": "@chat 发言"})
                self.http.replies.append((200, [sse("回显：" + raw[:midpoint]),
                                                sse(raw[midpoint:] + "及" + key), DONE]))
                state = self.tick_chat(s)
                self.assertTrue(state["ok"], state)
                self.assertEqual(state["text"], "回显：***及***")
                self.assertEqual(self.http.requests[-1][1], "Bearer " + key)

                task = s.api_new_task(self.task_request("!lead", lead="chat"))["id"]
                self.http.replies.append((500, [("回显：" + raw + "及" + key).encode("utf-8")]))
                failed = self.tick_chat(s)
                self.assertFalse(failed["ok"])
                self.assertIn("回显：***及***", failed["error"])
                s.log(s.S["agent_err"]["chat"])
                self.assertTrue(s.get_events("task", task))
                self.assertTrue(s.find_task(task)["note"])
                self.assertEqual(self.http.requests[-1][1], "Bearer " + key)

                outputs = {f.name: f.read_text(encoding="utf-8") for f in Path(s.DATA).rglob("*") if f.is_file()}
                for path in ("/api/state", "/api/chat", "/api/task/%s" % task):
                    handler = object.__new__(s.H)
                    handler.path = path
                    handler.headers = {"Host": "127.0.0.1"}
                    with patch.object(handler, "_send") as send:
                        handler.do_GET()
                    self.assertEqual(send.call_args.args[0], 200)
                    outputs[path] = send.call_args.args[1].decode("utf-8")
                for output, text in outputs.items():
                    self.assertNotIn(raw, text, output)
                    self.assertNotIn(key, text, output)

    def test_default_history_keeps_first_of_eight_turns(self):
        session = None
        for turn in range(1, 11):
            self.http.replies.append((200, [sse("回答%s" % turn), DONE]))
            state, _ = self.call_chat(prompt="要求%s" % turn, session=session)
            self.assertTrue(state["ok"], state)
            session = state["session"]
        self.assertEqual([m["content"] for m in self.newest_messages() if m["role"] == "user"],
                         ["要求%s" % n for n in (1, *range(3, 11))])

    def test_interrupted_stream_does_not_save_an_answer(self):
        self.http.replies.append((200, [sse("半截开场\n")]))
        first, _ = self.call_chat()
        self.assertFalse(first["ok"])
        self.assertIn("回答传到一半断了", first["error"])
        self.assertFalse((self.folder / "chat-sessions").exists())

        self.http.replies.append((200, [sse("先前的完整回答"), DONE]))
        initial, _ = self.call_chat()
        session = initial["session"]
        saved = self.folder / "chat-sessions" / (session + ".json")
        original = saved.read_bytes()
        self.http.replies.append((200, [sse("半截回答\n")]))
        state, _ = self.call_chat(session=session)
        self.assertFalse(state["ok"])
        self.assertIn("回答传到一半断了", state["error"])
        self.assertEqual(state["text"], "")
        self.assertEqual(saved.read_bytes(), original)

    def test_finish_reason_completes_stream_and_trailing_usage_is_read(self):
        finish = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        usage = {"prompt_tokens": 2, "completion_tokens": 3}
        self.http.replies.append((200, [sse("完整回答"), finish, sse(usage=usage)]))
        state, _ = self.call_chat()
        self.assertTrue(state["ok"], state)
        self.assertEqual(state["text"], "完整回答")
        self.assertEqual(state["usage"], usage)

    def test_lead_scans_in_worker_and_sends_opening_only_once(self):
        nested = self.project / "nested"
        nested.mkdir()
        (nested / "visible.txt").write_bytes(b"abc")
        forbidden = nested / "excluded"
        forbidden.mkdir()
        (forbidden / "never-listed.txt").write_bytes(b"x")
        s = self.load_server({"chat": chat_config(self.address), "cli": cli_config("做方")},
                             不能碰的地方=[str(forbidden)], AGENTS文件="示例规矩.md")
        task = s.new_task("请计划", str(self.project), "chat", "demo-chat", None, lead="chat")["id"]
        scheduler = threading.current_thread()
        scan = s.project_file_list
        scanned = []

        def check_scan(root):
            scanned.append((threading.current_thread(), s.L._is_owned()))
            return scan(root)

        with patch.object(s, "project_file_list", side_effect=check_scan):
            self.http.replies.append((200, [sse(json.dumps({"action": "ask", "text": "请选择范围"})), DONE]))
            first = self.tick_chat(s)
            self.assertTrue(first["ok"], first)
            original = self.newest_messages()[0]["content"]
            self.assertIn("项目文件清单", original)
            self.assertIn(os.path.join("nested", "visible.txt") + "  3 字节", original)
            self.assertNotIn("never-listed.txt", original)
            self.assertNotIn("不能碰的地方", original)
            self.assertNotIn(str(self.project), original)
            self.assertNotIn(str(forbidden), original)

            self.assertTrue(s.api_task_action(task, "talk", {"text": "只做最小范围"})["ok"])
            plan = {"action": "plan", "items": [{"agent": "cli", "prompt": "执行"}]}
            self.http.replies.append((200, [sse(json.dumps(plan)), DONE]))
            second = self.tick_chat(s)
            self.assertTrue(second["ok"], second)
        self.assertEqual(first["session"], second["session"])
        self.assertEqual(len(scanned), 1)
        self.assertIsNot(scanned[0][0], scheduler)
        self.assertFalse(scanned[0][1])
        messages = self.newest_messages()
        self.assertEqual(messages[0]["content"], original)
        self.assertIn("只做最小范围", messages[-1]["content"])
        self.assertNotIn("项目文件清单", messages[-1]["content"])
        self.assertNotIn("你是这件大活的主管", messages[-1]["content"])
        self.assertNotIn("请选择范围", messages[-1]["content"])
        cli_opening = s.header("cli", str(self.project), True)
        self.assertIn("先读 示例规矩.md", cli_opening)
        self.assertIn(str(self.project), cli_opening)
        self.assertIn(str(forbidden), cli_opening)

    def test_manifest_stops_at_300_without_visiting_remaining_entries(self):
        s = self.load_server({"chat": chat_config()})
        names = ["file-%03d.txt" % i for i in range(304)]
        for name in names[:300]:
            (self.project / name).write_bytes(b"x")
        original = os.lstat

        def walk(_):
            yield str(self.project), [], names
            self.fail("第 300 条之后还继续遍历项目")

        def lstat(path):
            self.assertNotIn(os.path.basename(path), names[300:])
            return original(path)

        with patch.object(s.os, "walk", walk), patch.object(s.os, "lstat", lstat):
            rows = s.project_file_list(str(self.project)).splitlines()
        self.assertEqual(rows[:300], [name + "  1 字节" for name in names[:300]])
        self.assertEqual(rows[300:], ["还有更多没列。"])

    def test_resume_filters_local_paths_from_legacy_history_and_current_material(self):
        private = self.folder / "excluded-location"
        s = self.load_server({"chat": chat_config(self.address)}, 不能碰的地方=[str(private)])
        session = uuid.uuid4().hex
        sessions_dir = Path(s.DATA) / "chat-sessions"
        sessions_dir.mkdir()
        saved = sessions_dir / (session + ".json")
        old_prompt = ("你是聊天主管，这是用户的中控派给你的活。\n"
                      "这次只读：不要创建、修改、删除任何文件。项目文件夹：%s\n"
                      "不能碰的地方（不读、不写、不列目录、不用命令去碰）：%s。" % (self.project, private))
        saved.write_text(json.dumps([[{"role": "user", "content": old_prompt},
                                      {"role": "assistant", "content": private.as_posix()}]]), encoding="utf-8")
        s.CHAT["sessions"] = {s.norm(str(self.project)): {"chat": session}}
        s.api_chat_send({"text": "@chat 帮我看 " + self.project.as_posix()})
        self.http.replies.append((200, [sse("收到"), DONE]))
        state = self.tick_chat(s)
        self.assertTrue(state["ok"], state)
        messages = self.newest_messages()
        self.assertEqual(len(messages), 3)
        self.assertIn("帮我看", messages[-1]["content"])
        for message in messages:
            for path in (self.project, private):
                self.assertNotIn(str(path), message["content"])
                self.assertNotIn(path.as_posix(), message["content"])
            self.assertNotIn("不能碰的地方", message["content"])

    def test_chat_review_and_acceptance_keep_diff_without_path_headers(self):
        private = self.folder / "unrelated-local-folder"
        s = self.load_server({"chat": chat_config(), "cli": cli_config("做方")}, 不能碰的地方=[str(private)])
        parent = s.new_task("计划", str(self.project), "chat", "demo-chat", None, lead="chat")
        work = s.new_task("写代码", str(self.project), "cli", "demo-code", None, parent=parent["id"])
        work["reviewer"] = "chat"
        parent["children"].append(work["id"])
        for prepare in (s.review_prompt(work, "快照", "+改动示例"),
                        s.accept_prompt(parent, work, "完成", "快照", "+改动示例")):
            for resuming in (False, True):
                prompt = prepare(resuming)
                self.assertIn("+改动示例", prompt)
                self.assertNotIn("项目文件清单", prompt)
                self.assertNotIn(str(self.project), prompt)
                self.assertNotIn(str(private), prompt)
                self.assertNotIn("不能碰的地方", prompt)

    def test_group_chat_resume_sends_only_new_messages_and_no_opening_rules(self):
        s = self.load_server({"chat": chat_config(self.address)})
        s.api_chat_send({"text": "@chat 第一条群聊消息"})
        self.http.replies.append((200, [sse("第一轮回复"), DONE]))
        self.assertTrue(self.tick_chat(s)["ok"])
        self.assertIn("简洁直接回答", self.newest_messages()[-1]["content"])
        s.api_chat_send({"text": "@chat 第二条群聊消息"})
        self.http.replies.append((200, [sse("第二轮回复"), DONE]))
        self.assertTrue(self.tick_chat(s)["ok"])
        messages = self.newest_messages()
        self.assertIn("第一条群聊消息", messages[0]["content"])
        self.assertEqual(messages[1]["content"], "第一轮回复")
        self.assertIn("第二条群聊消息", messages[-1]["content"])
        self.assertNotIn("第一条群聊消息", messages[-1]["content"])
        self.assertNotIn("第一轮回复", messages[-1]["content"])
        self.assertNotIn("简洁直接回答", messages[-1]["content"])
