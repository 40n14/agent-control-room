import importlib
import io
import json
from pathlib import Path
import shutil
import sys
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
EXAMPLE = ROOT / "config.example.json"
FAKE_CLI = HERE / "fake_cli.py"


def generic_config(name, **fields):
    return {"名字": name, "程序": sys.executable, "默认模型": "chosen",
            "参数": [str(FAKE_CLI)], **fields}


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.folder = HERE / ("agents-run-" + uuid4().hex)
        self.folder.mkdir()
        self.addCleanup(self.remove_workspace)
        self.project = self.folder / "project"
        self.project.mkdir()
        for filename in ("server.py", "runner.py"):
            shutil.copyfile(ROOT / filename, self.folder / filename)

    def remove_workspace(self):
        target = self.folder.resolve()
        if target.parent != HERE or not target.name.startswith("agents-run-"):
            raise ValueError("测试目录不在预期范围")
        shutil.rmtree(target)

    def import_module(self, name):
        with patch.object(sys, "path", [str(self.folder), *sys.path]), patch.dict(sys.modules):
            for key in ("runner", "server"):
                sys.modules.pop(key, None)
            return importlib.import_module(name)

    def server(self, agents=None, **settings):
        config_file = self.folder / "config.json"
        if agents is None and not settings:
            shutil.copyfile(EXAMPLE, config_file)
        else:
            config = json.loads(EXAMPLE.read_text(encoding="utf-8"))
            config.update(settings)
            if agents is not None:
                config["agents"] = agents
            config_file.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        s = self.import_module("server")
        for folder in (s.DATA, s.LOGS, s.SNAP):
            Path(folder).mkdir(exist_ok=True)
        s.start_job = Mock()  # 调度测试不启动内置 CLI。
        s.make_baseline = Mock(return_value=None)
        return s

    def request(self, agent, **fields):
        return {"agent": agent, "project": str(self.project), "prompt": "示例任务", **fields}

    def run_cli(self, cfg, prompt, *, mode="work", session=None):
        runner = self.import_module("runner")
        adapter = runner.GenericAdapter(cfg, [], "")
        done = threading.Event()
        events = []
        state = {}

        def finish(st):
            state.update(st)
            done.set()

        job = runner.Job(adapter, mode, prompt, str(self.project), "chosen", session, events.append, finish)
        job.start()
        if job.proc is not None:
            self.addCleanup(self.close_process, job.proc)
        self.assertTrue(done.wait(5), "假的命令行程序没有回调结束")
        return state, events

    @staticmethod
    def close_process(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()

    def test_plain_text_stdout_and_stdin(self):
        prompt = ' 第一行\n\n{"也是": "文字"}\n末行 '
        st, events = self.run_cli(generic_config("文字"), prompt)
        self.assertTrue(st["ok"], st)
        self.assertEqual(st["text"], prompt)
        self.assertEqual([(e["k"], e["x"]) for e in events],
                         [("说", line) for line in prompt.split("\n")])
        self.assertIsNone(st["usage"])

    def test_jsonl_nested_fields_and_hints(self):
        cfg = generic_config("JSONL", 参数=[str(FAKE_CLI), "--output", "jsonl"],
                             输出="jsonl", 文字字段="message.content", 会话字段="meta.session")
        st, events = self.run_cli(cfg, "多段回答\n下一行")
        self.assertTrue(st["ok"], st)
        self.assertEqual(st["text"], "多段回答\n下一行")
        self.assertEqual(st["session"], "session-new")
        self.assertEqual([(e["k"], e["x"]) for e in events],
                         [("提示", "这行不是 JSON"), ("说", "多段回"), ("说", "答\n下一行")])

    def test_resume_arguments_are_optional_and_appended(self):
        cfg = generic_config("续聊", 参数=[str(FAKE_CLI), "--output", "jsonl"],
                             输出="jsonl", 文字字段="message.content", 会话字段="meta.session")
        resume = {**cfg, "接着聊参数": ["--session", "{session}"]}
        first, _ = self.run_cli(resume, "第一轮")
        self.assertEqual(first["session"], "session-new")
        resumed, _ = self.run_cli(resume, "续聊", session="session-old")
        self.assertEqual(resumed["session"], "session-old")
        new, _ = self.run_cli(cfg, "新一轮", session="session-old")
        self.assertEqual(new["session"], "session-new")

    def test_question_skips_fences_and_joins_jsonl_chunks(self):
        fence = chr(96) * 3
        text = f"{fence}\n【要问】代码里的例子\n{fence}\n【要问】需要哪份文档？"
        plain, _ = self.run_cli(generic_config("文字"), text)
        self.assertTrue(plain["asked"])
        self.assertEqual(plain["question"], "需要哪份文档？")

        cfg = generic_config("JSONL", 参数=[str(FAKE_CLI), "--output", "jsonl"],
                             输出="jsonl", 文字字段="message.content")
        chunks, _ = self.run_cli(cfg, "【要问】哪个目录？")
        self.assertTrue(chunks["asked"])
        self.assertEqual(chunks["question"], "哪个目录？")

    def test_readonly_replaces_work_arguments(self):
        cfg = generic_config("只读", 参数=[str(FAKE_CLI), "--show-args"],
                             只读参数=[str(FAKE_CLI), "--show-args", "--readonly",
                                       "--model", "{model}", "--cwd", "{cwd}"])
        st, _ = self.run_cli(cfg, "请检查", mode="readonly")
        self.assertTrue(st["ok"], st)
        self.assertEqual(json.loads(st["text"]), {"model": "chosen", "cwd": str(self.project),
                                                 "readonly": True, "prompt": "请检查", "stdin": "请检查"})

    def test_prompt_argument_is_one_value_and_stdin_is_empty(self):
        cfg = generic_config("参数", 参数=[str(FAKE_CLI), "--show-args", "--prompt", "{prompt}"],
                             要求怎么给="参数")
        prompt = '有空格的 "要求"\n{model}'
        st, _ = self.run_cli(cfg, prompt)
        self.assertTrue(st["ok"], st)
        report = json.loads(st["text"])
        self.assertEqual(report["prompt"], prompt)
        self.assertEqual(report["stdin"], "")

    def test_missing_program_fails_cleanly(self):
        missing = str(self.folder / "missing-cli.exe")
        st, events = self.run_cli(generic_config("不存在", 程序=missing), "测试")
        self.assertFalse(st["ok"])
        self.assertIn("找不到程序", st["error"])
        self.assertIn(missing, st["error"])
        self.assertEqual(events, [])

    def test_success_requires_zero_exit_and_an_answer(self):
        st, _ = self.run_cli(generic_config("空回答"), "")
        self.assertFalse(st["ok"])
        self.assertEqual(st["rc"], 0)
        cfg = generic_config("失败", 参数=[str(FAKE_CLI), "--exit", "3"])
        st, _ = self.run_cli(cfg, "有回答")
        self.assertFalse(st["ok"])
        self.assertEqual(st["rc"], 3)

    def test_batch_scripts_reject_prompt_argument_before_launch(self):
        runner = self.import_module("runner")
        for suffix in (".cmd", ".BAT"):
            with self.subTest(suffix=suffix):
                script = self.folder / ("fake-cli" + suffix)
                script.write_text("@echo off\nexit /b 0\n", encoding="utf-8")
                adapter = runner.GenericAdapter(generic_config(
                    "批处理", 程序=str(script), 要求怎么给="参数", 参数=["{prompt}"]), [], "")
                job = runner.Job(adapter, "work", "第一行\n第二行", str(self.project),
                                 "chosen", None, Mock(), Mock())
                with patch.object(runner.subprocess, "Popen") as launch:
                    with self.assertRaisesRegex(ValueError, suffix.lower().replace(".", r"\.") + r".*stdin"):
                        job.start()
                    launch.assert_not_called()
                adapter.cfg["要求怎么给"] = "stdin"
                self.assertEqual(adapter.build("work", str(self.project), "chosen", None)[0][0], str(script))

    def test_jsonl_array_indices_and_nonstring_values(self):
        cfg = generic_config("JSONL", 参数=[str(FAKE_CLI), "--output", "jsonl-values"],
                             输出="jsonl", 文字字段="a.0.b")
        expected = ["文字", "0", "false", '{"值": 3}', "[1, 2]", "null"]
        values = [{"a": [{"b": v}]} for v in ("文字", 0, False, {"值": 3}, [1, 2], None)]
        values.extend([{"a": []}, {"a": "不是数组"}, {"a": [{"键": "没有字段"}]}])
        st, events = self.run_cli(cfg, json.dumps(values, ensure_ascii=False))
        self.assertTrue(st["ok"], st)
        self.assertEqual(st["text"], "".join(expected))
        self.assertEqual([e["x"] for e in events if e["k"] == "说"], expected)

    def test_jsonl_empty_answer_names_the_text_field(self):
        cfg = generic_config("JSONL", 参数=[str(FAKE_CLI), "--output", "jsonl"],
                             输出="jsonl", 文字字段="message.other")
        st, events = self.run_cli(cfg, "不会从这个字段取到")
        self.assertFalse(st["ok"], st)
        self.assertEqual(st["rc"], 0)
        self.assertEqual(st["error"], "没从输出里取到文字，检查文字字段")
        self.assertEqual([e["k"] for e in events], ["提示"])

    def test_output_encoding_decodes_stdout_and_stderr(self):
        for encoding in ("gbk", "utf-16"):
            with self.subTest(encoding=encoding):
                cfg = generic_config("自定义编码", 输出编码=encoding, 参数=[
                    str(FAKE_CLI), "--encoding", encoding, "--stderr", "中文错误", "--exit", "3"])
                st, events = self.run_cli(cfg, "中文回答\n下一行")
                self.assertFalse(st["ok"], st)
                self.assertEqual(st["text"], "中文回答\n下一行")
                self.assertEqual([e["x"] for e in events], ["中文回答", "下一行"])
                self.assertIn("中文错误", st["error"])

    def test_generic_environment_inherits_or_drops_configured_prefixes(self):
        values = {"ANTHROPIC_ZK_TEST": "keep by default", "CLAUDE_ZK_TEST": "also keep",
                  "ZK_DROP_TEST": "drop only if configured", "ZK_KEEP_TEST": "keep"}
        args = [str(FAKE_CLI)]
        for key in values:
            args += ["--env", key]
        cfg = generic_config("通用环境", 参数=args)
        with patch.dict("os.environ", values):
            default, _ = self.run_cli(cfg, "")
            filtered, _ = self.run_cli({**cfg, "去掉环境变量": ["zk_drop_", "anthropic_zk_"]}, "")
            runner = self.import_module("runner")
            for kind in ("claude", "codex", "agy"):
                preset_env = runner.ADAPTERS[kind]({}, [], "").subprocess_env()
                self.assertNotIn("ANTHROPIC_ZK_TEST", preset_env)
                self.assertNotIn("CLAUDE_ZK_TEST", preset_env)
                self.assertIn("ZK_DROP_TEST", preset_env)
        self.assertEqual(json.loads(default["text"]), values)
        self.assertEqual(json.loads(filtered["text"]), {
            **values, "ANTHROPIC_ZK_TEST": None, "ZK_DROP_TEST": None})

    def test_example_import_and_watcher_adapter_registry(self):
        s = self.server()
        self.assertEqual((self.folder / "config.json").read_bytes(), EXAMPLE.read_bytes())
        self.assertEqual(s.KEYS, ["claude", "codex", "agy"])
        for key, adapter in s.ADAPTERS.items():
            self.assertIsInstance(adapter, s.runner.ADAPTERS[key])
            self.assertTrue(adapter.can_readonly)
        for key in ("agy", "codex"):
            self.assertEqual(s.runner.ADAPTERS[key]({}, [], "").new_parse_state()["text"], "")
        self.assertEqual(s._parse_mentions("@GeMiNi"), ["agy"])
        self.assertEqual(s.quota_view("agy")["label"], "套餐说明（TUI 输入 /usage）")

    def test_one_agent_dispatch_review_and_plan_candidates(self):
        s = self.server({"only-agent": generic_config("唯一", 只读参数=[str(FAKE_CLI)])})
        self.assertEqual(s.KEYS, ["only-agent"])
        self.assertIsInstance(s.ADAPTERS["only-agent"], s.runner.GenericAdapter)
        self.assertEqual(s.ADAPTERS["only-agent"].usage_tokens(None), (0, 0))
        s.record_usage("only-agent", {"usage": None})
        self.assertEqual(s.U["tokens"]["only-agent"], {})
        self.assertIsNone(s.quota_view("only-agent")["today"])
        self.assertIn("error", s.api_new_task(self.request("codex")))
        issued = s.api_new_task(self.request("only-agent"))
        self.assertTrue(issued["ok"])
        task = s.find_task(issued["id"])
        self.assertIsNone(s.pick_reviewer(task))
        s.tick()
        self.assertEqual(s.start_job.call_args.args[:2], ("only-agent", "work"))
        issued = s.api_new_task(self.request("lead", lead="only-agent"))
        self.assertTrue(issued["ok"])
        plan = s.find_task(issued["id"])
        self.assertEqual(s.doers(plan), [])
        self.assertIn("没有开着的其他 agent", s.plan_prompt(plan))

    def four_agents(self):
        return {
            "worker-1": generic_config("做方", 别名=["Builder", "施工"]),
            "lead": generic_config("主管甲", 接法="claude"),
            "auto": generic_config("主管乙", 接法="claude"),
            "reader_4": generic_config("检查人", 只读参数=[str(FAKE_CLI)]),
        }

    def test_four_agents_dispatch_review_and_plan_candidates(self):
        s = self.server(self.four_agents())
        self.assertEqual(s.KEYS, ["worker-1", "lead", "auto", "reader_4"])
        self.assertEqual([a["key"] for a in s.state_view()["agents"]], s.KEYS)
        self.assertIsInstance(s.ADAPTERS["lead"], s.runner.ClaudeAdapter)
        self.assertIsInstance(s.ADAPTERS["auto"], s.runner.ClaudeAdapter)
        issued = s.api_new_task(self.request("!lead", lead="lead", reviewer="auto"))
        self.assertTrue(issued["ok"])
        parent = s.find_task(issued["id"])
        s.tick()
        call = s.start_job.call_args.args
        self.assertEqual(call[:2], ("lead", "readonly"))
        self.assertIn("可以分给：worker-1=做方、auto=主管乙、reader_4=检查人", call[2])
        item = {"agent": "worker-1", "title": "做一张单", "prompt": "任务正文"}
        call[-1]({"ok": True, "text": json.dumps({"action": "plan", "text": "分工说明", "items": [item]})},
                 Mock(stopped=False))
        view = s.task_view(parent["id"], 0)
        self.assertEqual(view["plan_agents"], ["worker-1", "auto", "reader_4"])
        self.assertEqual(view["plan_items"], [item])
        result = s.api_task_action(parent["id"], "plan_confirm", {"items": [item]})
        self.assertTrue(result["ok"])
        child = s.find_task(parent["children"][0])
        s.tick()
        self.assertEqual(s.start_job.call_args.args[:2], ("worker-1", "work"))
        self.assertEqual(s.pick_reviewer(child), "auto")
        self.assertEqual(s.pick_reviewer({**child, "reviewer_pref": "auto"}), "lead")
        ordinary = s.api_new_task(self.request("lead"))
        self.assertEqual(s.find_task(ordinary["id"])["kind"], "work")

    def test_work_only_agent_cannot_supervise_or_review(self):
        s = self.server(self.four_agents())
        self.assertFalse(s.agent_view("worker-1")["readonly"])
        self.assertTrue(s.agent_view("reader_4")["readonly"])
        refused = s.api_new_task(self.request("!lead", lead="worker-1"))
        self.assertIn("没有配置只读参数", refused["error"])
        issued = s.api_new_task(self.request("lead", reviewer="worker-1"))
        task = s.find_task(issued["id"])
        self.assertEqual(s.pick_reviewer(task), "auto")
        s.S["agents_on"].update(auto=False, reader_4=False)
        self.assertIsNone(s.pick_reviewer(task))

    def test_alias_dispatch_and_readonly_chat_and_discussions(self):
        s = self.server(self.four_agents())
        self.assertEqual(s._parse_mentions("@BuIlDeR，@施工 @WORKER-1 @主管乙"),
                         ["worker-1", "auto"])
        sent = s.api_chat_send({"project": str(self.project), "text": "派活 @BUILDER 完成一张单"})
        self.assertEqual(s.find_task(sent["task_id"])["agent"], "worker-1")
        self.assertEqual(s.find_task(sent["task_id"])["prompt"], "完成一张单")
        s.api_chat_send({"text": "问题 @施工 @reader_4"})
        self.assertEqual(s.CHAT["queue"], ["reader_4"])
        s.api_chat_send({"text": "没有点名"})
        self.assertEqual(s.CHAT["queue"], ["lead", "auto", "reader_4"])
        s.CFG["不@时谁回"] = ["builder", "reader_4"]
        self.assertEqual(s._default_responders(), ["reader_4"])
        s.CHAT["queue"].clear()
        s.chat_done("reader_4", s.CHAT["chain_id"], str(self.project),
                    {"ok": True, "text": "@施工 @主管乙"}, Mock(stopped=False))
        self.assertEqual(s.CHAT["queue"], ["auto"])
        disc = s.api_new_disc({"project": str(self.project), "topic": "话题",
                               "agents": ["worker-1", "lead", "reader_4"]})
        self.assertEqual(s.find_disc(disc["id"])["agents"], ["lead", "reader_4"])

    def test_saved_removed_agent_stays_visible_and_cannot_run(self):
        s = self.server(self.four_agents())
        old = s.new_task("旧任务", str(self.project), "worker-1", "chosen", None)
        active = s.new_task("待回应检查", str(self.project), "worker-1", "chosen", None)
        active.update(status="等检查", phase="respond")
        s.S["agents_on"]["lead"] = False
        s.U["tokens"]["worker-1"] = {"2026-12-05": {"in": 1, "out": 2, "runs": 1}}
        s.save()
        s.save_usage()

        agents = self.four_agents()
        del agents["worker-1"]
        agents["new-agent"] = generic_config("新增")
        s = self.server(agents)
        s.load()
        self.assertTrue(s.S["agents_on"]["new-agent"])
        self.assertFalse(s.S["agents_on"]["lead"])
        self.assertNotIn("worker-1", s.S["agents_on"])
        self.assertEqual(s.U["tokens"]["worker-1"]["2026-12-05"]["out"], 2)
        self.assertEqual(s.state_view()["tasks"][1]["agent"], "worker-1")
        self.assertEqual(s.task_view(old["id"], 0)["agent"], "worker-1")
        self.assertEqual(s.name("worker-1"), "worker-1")
        self.assertIn("error", s.api_new_task(self.request("worker-1")))
        s.tick()
        s.start_job.assert_not_called()
        self.assertEqual(s.find_task(active["id"])["status"], "等你定")

    def test_invalid_agent_key_reports_which_key(self):
        with self.assertRaisesRegex(ValueError, r"Bad Agent.*不合规"):
            self.server({"Bad Agent": generic_config("无效")})
        self.assertIn("Bad Agent", self.startup_log())

    def startup_log(self):
        return (self.folder / "data" / "server.log").read_text(encoding="utf-8")

    def test_invalid_settings_are_logged_before_main(self):
        config_file = self.folder / "config.json"
        config_file.write_text("{ broken config", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            self.import_module("server")
        last = self.startup_log().splitlines()[-1]
        self.assertIn("读取 config.json 失败", last)
        self.assertIn("line 1", last)

        cases = [("名字", {}), ("程序", {"接法": "codex"}), ("参数", {}), ("文字字段", {"输出": "jsonl"})]
        for field, overrides in cases:
            with self.subTest(field=field):
                cfg = generic_config("示例", **overrides)
                cfg.pop(field, None)
                with self.assertRaisesRegex(ValueError, "broken.*" + field):
                    self.server({"broken": cfg})
                self.assertIn("broken", self.startup_log().splitlines()[-1])
                self.assertIn(field, self.startup_log().splitlines()[-1])

    def test_worker_followups_include_context_only_if_session_unavailable(self):
        jsonl = {"输出": "jsonl", "文字字段": "message.content", "会话字段": "meta.session"}
        resume = {"接着聊参数": ["--session", "{session}"]}
        agents = {
            "new-thread": generic_config("每次重开", **jsonl),
            "resumable": generic_config("能续聊", **jsonl, **resume),
            "text": generic_config("纯文字", **resume),
            "lead-agent": generic_config("主管甲", 接法="claude"),
        }
        s = self.server(agents)
        parent = s.new_task("大活", str(self.project), "lead-agent", "chosen", None, lead="lead-agent")
        for agent, session, needs_context in (("new-thread", "old", True), ("text", "old", True),
                                               ("resumable", None, True), ("resumable", "old", False)):
            with self.subTest(agent=agent, session=session):
                t = s.new_task("原要求正文", str(self.project), agent, "chosen", None, parent=parent["id"])
                t.update(session=session, last_reply="做方上一轮正文", round=1,
                         reviews=[{"type": "检查", "who": "lead-agent", "text": "检查修改正文"}])
                for phase, message, body in (
                    ("followup", "用户追加正文", "用户追加正文"),
                    ("followup", {"kind": "answer", "text": "主管回答正文"}, "主管回答正文"),
                    ("followup", {"kind": "redo", "text": "主管打回正文"}, "主管打回正文"),
                    ("respond", None, "检查修改正文"),
                ):
                    with self.subTest(phase=phase, body=body):
                        s.run_phase(t, phase, message)
                        prompt = s.start_job.call_args.args[2]
                        self.assertIn(body, prompt)
                        self.assertEqual("原要求正文" in prompt, needs_context)
                        self.assertEqual("做方上一轮正文" in prompt, needs_context)

    def test_checker_without_session_gets_own_previous_feedback(self):
        s = self.server(self.four_agents())
        t = s.new_task("原要求正文", str(self.project), "worker-1", "chosen", None)
        t.update(reviewer="reader_4", round=1, last_reply="做方的回应正文", reviewer_session="old")
        t["reviews"] = [
            {"type": "检查", "who": "reader_4", "text": "自己的检查意见"},
            {"type": "检查", "who": "lead", "text": "别人的检查意见"},
        ]
        prompt = s.review_prompt(t, "测试", "改动")
        for expected in ("原要求正文", "自己的检查意见", "做方的回应正文"):
            self.assertIn(expected, prompt)
        self.assertNotIn("别人的检查意见", prompt)
        t["reviewer"] = "lead"
        prompt = s.review_prompt(t, "测试", "改动")
        self.assertIn("做方的回应正文", prompt)
        self.assertNotIn("原要求正文", prompt)
        self.assertNotIn("别人的检查意见", prompt)

    def test_removed_agent_stops_queued_work_and_lead_tasks_on_load(self):
        s = self.server(self.four_agents())
        work = s.new_task("排队普通任务", str(self.project), "worker-1", "chosen", None)
        lead = s.new_task("排队大活", str(self.project), "lead", "chosen", None, lead="lead")
        keep = s.new_task("还能派的任务", str(self.project), "auto", "chosen", None)
        finished = s.new_task("旧任务历史", str(self.project), "worker-1", "chosen", None)
        finished.update(status="完成", note="历史备注")
        s.save()

        s = self.server({k: v for k, v in self.four_agents().items() if k not in ("worker-1", "lead")})
        s.load()
        stored = json.loads(Path(s.STATE_FILE).read_text(encoding="utf-8"))["tasks"]
        for task in (work, lead):
            current = s.find_task(task["id"])
            self.assertEqual(current["status"], "已停止")
            self.assertIn(task["agent"], current["note"])
            self.assertIn("设置里没有", current["note"])
            self.assertTrue(current["ended"])
            self.assertEqual(stored[task["id"] - 1]["status"], "已停止")
        self.assertEqual(s.find_task(keep["id"])["status"], "排队")
        self.assertEqual(s.find_task(finished["id"])["note"], "历史备注")
        s.start_job.assert_not_called()

    def call_handler(self, s, url, body=None):
        handler = object.__new__(s.H)
        handler.path = url
        handler.headers = {"Host": "127.0.0.1"}
        handler._json = Mock()
        if body is None:
            handler.do_GET()
        else:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            handler.headers.update({"X-ZK": "1", "Content-Length": str(len(raw))})
            handler.rfile = io.BytesIO(raw)
            handler.do_POST()
        return handler._json.call_args.args[0]

    def rename_via_http_handler(self, s, key, name):
        return self.call_handler(s, "/api/agent/" + key + "/rename", {"name": name})

    def test_rename_persists_and_refreshes_mentions_without_restart(self):
        s = self.server(self.four_agents())
        config_file = Path(s._CFG_PATH)
        cfg = json.loads(config_file.read_text(encoding="utf-8"))
        cfg["额外设置"] = {"内容": "保留"}
        config_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        result = self.rename_via_http_handler(s, "worker-1", "  新名字  ")
        self.assertEqual(result, {"ok": True, "name": "新名字"})
        self.assertEqual(s.state_view()["names"]["worker-1"], "新名字")
        self.assertEqual(s.ADAPTERS["worker-1"].cfg["名字"], "新名字")
        self.assertEqual(s._parse_mentions("@新名字 @Builder"), ["worker-1"])
        self.assertEqual(s._parse_mentions("@做方"), [])
        sent = s.api_chat_send({"project": str(self.project), "text": "派活 @新名字 改字"})
        self.assertEqual(s.find_task(sent["task_id"])["prompt"], "改字")
        cfg["agents"]["worker-1"]["名字"] = "新名字"
        saved = config_file.read_text(encoding="utf-8")
        self.assertEqual(saved, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
        self.assertEqual(self.import_module("server").name("worker-1"), "新名字")

    def test_rename_rejects_empty_duplicates_and_failed_write(self):
        s = self.server({"agent-1": generic_config("Original"), "agent-2": generic_config("Existing")})
        config_file = Path(s._CFG_PATH)
        before = config_file.read_bytes()

        self.assertIn("不能为空", self.rename_via_http_handler(s, "agent-1", "  ")["error"])
        self.assertIn("已被另一家使用", self.rename_via_http_handler(s, "agent-1", "existing")["error"])
        with patch.object(s.os, "replace", side_effect=PermissionError("设置文件暂不可写")):
            self.assertIn("保存 config.json 失败", self.rename_via_http_handler(s, "agent-1", "新名字")["error"])
        self.assertEqual(config_file.read_bytes(), before)
        self.assertEqual(s.name("agent-1"), "Original")
        self.assertEqual(s._parse_mentions("@Original @新名字"), ["agent-1"])
        self.assertEqual(s._parse_mentions("@新名字"), [])
        self.assertFalse(config_file.with_suffix(".json.tmp").exists())

        disk_cfg = json.loads(before)
        disk_cfg["agents"]["agent-2"]["名字"] = "磁盘上刚改的名字"
        config_file.write_text(json.dumps(disk_cfg, ensure_ascii=False), encoding="utf-8")
        duplicate = self.rename_via_http_handler(s, "agent-1", "磁盘上刚改的名字")
        self.assertIn("已被另一家使用", duplicate["error"])
        self.assertEqual(json.loads(config_file.read_text(encoding="utf-8")), disk_cfg)

    def test_custom_terms_apply_to_notes_and_system_messages(self):
        s = self.server(self.four_agents(), 叫法={"主管": "协调员%", "大活": "事项", "任务单": "工单"})
        self.assertEqual(s.state_view()["terms"], {"主管": "协调员%", "大活": "事项", "任务单": "工单", "你": "你"})
        issued = s.api_new_task(self.request("!lead", lead="lead", prompt="主管自己的大活"))
        task = s.find_task(issued["id"])
        s.S["agents_on"]["lead"] = False
        s.tick()
        self.assertEqual(s.task_view(task["id"], 0)["note"], "协调员%关着（主管甲），打开后继续")
        s.S["agents_on"]["lead"] = True
        s.tick()
        call = s.start_job.call_args.args
        self.assertIn("你是这件大活的主管", call[2])
        self.assertIn("主管自己的大活", call[2])
        self.assertNotIn("协调员%", call[2])
        self.assertIn("「主管自己的大活」开始（事项，协调员%：主管甲）", s.CHAT["messages"][-1]["text"])
        call[-1]({"ok": True, "text": "主管原话提到大活"}, Mock(stopped=False))
        self.assertIn("协调员%原话：主管原话提到大活", s.task_view(task["id"], 0)["note"])
        child = s.new_task("正文", str(self.project), "worker-1", "chosen", None, parent=task["id"])
        s.lead_note(task, child, "answer", "回复提到任务单")
        self.assertIn("（工单#%s）：回答，回复提到任务单" % child["id"], s.CHAT["messages"][-1]["text"])

    def test_custom_terms_default_for_old_or_partial_settings(self):
        cfg = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        del cfg["叫法"]
        config_file = self.folder / "config.json"
        config_file.write_text(json.dumps(cfg), encoding="utf-8")
        s = self.import_module("server")
        self.assertEqual(s.state_view()["terms"], {"主管": "主管", "大活": "大活", "任务单": "任务单", "你": "你"})
        s = self.server(叫法={"主管": "项目负责人", "大活": " ", "任务单": None})
        self.assertEqual(s.state_view()["terms"], {"主管": "项目负责人", "大活": "大活", "任务单": "任务单", "你": "你"})

    def test_owner_terms_in_task_progress_and_chat(self):
        for owner, terms in (("你", {}), ("主人", {"叫法": {"你": "主人"}})):
            with self.subTest(owner=owner):
                progress = self.folder / ("progress-" + ("custom" if terms else "default") + ".md")
                s = self.server(self.four_agents(), 工作进度文件=str(progress), **terms)
                task = s.new_task("给你看的任务", str(self.project), "worker-1", "chosen", None)
                s.progress(task["agent"], task["project"], "开始", task["title"])
                task.update(status="进行中", progress_open=True, round=s.MAX_ROUNDS)
                s.work_done(task, {"ok": True, "text": "答复"}, Mock(stopped=False), "respond")

                wait_status = "等%s定" % owner
                note = "已来回 %s 轮，请%s定" % (s.MAX_ROUNDS, owner)
                state = self.call_handler(s, "/api/state")
                self.assertEqual(state["terms"]["你"], owner)
                self.assertEqual((task["status"], task["note"]), ("等你定", note))
                self.assertEqual((state["tasks"][0]["status"], state["tasks"][0]["note"]), ("等你定", note))
                rows = progress.read_text(encoding="utf-8").splitlines()
                status_fields = [line.split("|")[3].strip() for line in rows]
                self.assertEqual(status_fields, ["开始", wait_status])

                s.chat_add("owner", "请你继续")
                messages = self.call_handler(s, "/api/chat")["messages"]
                self.assertEqual(messages[-2]["text"],
                                 "任务#%s「给你看的任务」%s（%s）" % (task["id"], wait_status, note))
                self.assertEqual((messages[-1]["name"], messages[-1]["text"]), (owner, "请你继续"))
                prompt = s.chat_prompt("lead")
                self.assertIn("「给你看的任务」等你定（已来回 %s 轮，请你定）" % s.MAX_ROUNDS, prompt)
                self.assertIn("你：请你继续", prompt)
                self.assertNotIn("主人", prompt)

                s.api_task_action(task["id"], "reject", {"note": "请你再看一遍"})
                self.assertEqual(task["note"], owner + "打回：请你再看一遍")
                self.assertIn(task["note"], s.CHAT["messages"][-1]["text"])
                other = s.new_task("要停止的任务", str(self.project), "worker-1", "chosen", None)
                s.api_task_action(other["id"], "stop", {})
                self.assertEqual(other["note"], owner + "停止")

    def test_both_wait_statuses_release_outside_project(self):
        progress = self.folder / "external-progress.md"
        s = self.server(self.four_agents(), 工作进度文件=str(progress), 叫法={"你": "主人"})
        entry = "2026-12-06 09:00 | 别的会话 | %s | " % self.project
        for status in ("等你定", "等主人定"):
            with self.subTest(status=status):
                with progress.open("a", encoding="utf-8") as f:
                    f.write(entry + "开始 | 干活\n")
                self.assertEqual(s.outside_project_busy(str(self.project))["who"], "别的会话")
                with progress.open("a", encoding="utf-8") as f:
                    f.write(entry + status + " | 等决定\n")
                self.assertIsNone(s.outside_project_busy(str(self.project)))

    def test_report_accepts_both_wait_statuses(self):
        s = self.server(self.four_agents(), 叫法={"你": "主人"})
        for status in ("等你定", "等主人定"):
            with self.subTest(status=status):
                response = self.call_handler(s, "/api/report", {"who": status, "status": status})
                self.assertEqual(response, {"ok": True})
        state = self.call_handler(s, "/api/state")
        self.assertEqual({card["who"]: card["status"] for card in state["outside"]},
                         {"等你定": "等你定", "等主人定": "等你定"})

    def test_load_normalizes_legacy_and_custom_wait_statuses(self):
        s = self.server(self.four_agents(), 叫法={"你": "负责人"})
        for status in ("等你定", "等主人定", "等负责人定", "完成"):
            task = s.new_task(status, str(self.project), "worker-1", "chosen", None)
            task["status"] = status
            s.S.setdefault("outside", {})[status] = {"status": status}
        s.save()

        s = self.server(self.four_agents(), 叫法={"你": "负责人"})
        s.load()
        saved = json.loads(Path(s.STATE_FILE).read_text(encoding="utf-8"))
        expected = {"等你定": "等你定", "等主人定": "等你定", "等负责人定": "等你定", "完成": "完成"}
        self.assertEqual({t["title"]: t["status"] for t in saved["tasks"]}, expected)
        self.assertEqual({who: card["status"] for who, card in saved["outside"].items()}, expected)


if __name__ == "__main__":
    unittest.main()
