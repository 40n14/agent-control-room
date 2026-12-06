import importlib.util
import json
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch
import uuid


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def fenced(value):
    return '```json\n' + json.dumps(value, ensure_ascii=False) + '\n```'


class FakeJob:
    def __init__(self, agent, mode, prompt, model, session, ref, done):
        self.agent = agent
        self.mode = mode
        self.prompt = prompt
        self.model = model
        self.session = session
        self.ref = ref
        self.done = done
        self.stopped = False

    def stop(self):
        self.stopped = True


class LeadTests(unittest.TestCase):
    def setUp(self):
        self.folder = HERE / ("lead-run-" + uuid.uuid4().hex)
        self.folder.mkdir()
        self.addCleanup(self.remove_workspace)
        for filename in ("server.py", "runner.py", "config.example.json"):
            shutil.copyfile(ROOT / filename, self.folder / filename)
        self.cfg = self.folder / "config.json"
        self.assertFalse(self.cfg.exists())
        shutil.copyfile(self.folder / "config.example.json", self.cfg)
        self.s = self.import_server()
        self.project = self.folder / "project"
        self.project.mkdir()
        for path in (self.s.DATA, self.s.LOGS, self.s.SNAP):
            Path(path).mkdir(exist_ok=True)
        self.progress = self.folder / "progress.txt"
        self.progress.touch()
        self.s.CFG["工作进度文件"] = str(self.progress)
        self.calls = []
        self.s.start_job = self.start_job
        self.s.make_baseline = lambda task: None
        self.s.compute_diff = lambda task: ("快照", "+改动示例")

    def remove_workspace(self):
        target = self.folder.resolve()
        if target.parent != HERE or not target.name.startswith("lead-run-"):
            raise ValueError("测试目录不在预期范围")
        shutil.rmtree(target)

    def import_server(self):
        spec = importlib.util.spec_from_file_location("server", self.folder / "server.py")
        module = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(self.folder), *sys.path]), patch.dict(sys.modules):
            sys.modules.pop("runner", None)
            sys.modules["server"] = module
            spec.loader.exec_module(module)
        return module

    def start_job(self, agent, mode, prompt, cwd, model, session, ref, done):
        self.assertNotIn(agent, self.s.RUNNING)
        self.assertEqual(cwd, str(self.project))
        job = FakeJob(agent, mode, prompt, model, session, ref, done)
        self.calls.append(job)
        self.s.RUNNING[agent] = {"job": job, "ref": ref}
        self.s.add_event(ref[0], ref[1], self.s.name(agent), self.s.runner.ev("开始", ref[2]))

    def reply(self, agent, text="", *, session=None, question=None, error=None):
        job = self.s.RUNNING.pop(agent)["job"]
        job.done({"ok": error is None, "error": error, "text": text, "session": session,
                  "asked": question is not None, "question": question}, job)
        self.s.save()
        return job

    def issue(self, *, confirm=False, **fields):
        self.s.LEAD_CONFIRM = confirm
        result = self.s.api_new_task({"agent": "lead", "lead": "claude", "reviewer": "agy",
                                      "prompt": "大活目标", "project": str(self.project), **fields})
        self.assertTrue(result.get("ok"), result)
        parent = self.s.find_task(result["id"])
        self.s.tick()
        call = self.calls[-1]
        self.assertEqual((call.agent, call.mode, call.session), (parent["lead"], "readonly", None))
        return parent

    def act(self, task, action, **body):
        result = self.s.api_task_action(task["id"], action, body)
        self.assertTrue(result.get("ok"), result)

    def plan(self, *, count=1, confirm=False, **fields):
        parent = self.issue(confirm=confirm, **fields)
        items = [self.item(i) for i in range(1, count + 1)]
        self.reply(parent["lead"], fenced({"action": "plan", "text": "分工说明", "items": items}), session="lead-session")
        return parent

    @staticmethod
    def item(number, agent="codex"):
        return {"agent": agent, "title": "任务单 %s" % number, "prompt": "正文 %s" % number}

    def children(self, parent):
        return [self.s.find_task(i) for i in parent["children"]]

    def restart(self, parent):
        self.s.save()
        self.s.S["tasks"].clear()
        self.s.RUNNING.clear()
        self.s.EVENTS.clear()
        self.s.load()
        return self.s.find_task(parent["id"])

    def until_accept(self, child, *, work_reply="做完了", session="worker-session"):
        self.s.tick()
        self.reply(child["agent"], work_reply, session=session)
        self.s.tick()
        reviewer = child["reviewer"]
        self.assertNotEqual(reviewer, child["agent"])
        self.assertEqual(self.s.RUNNING[reviewer]["job"].mode, "readonly")
        self.reply(reviewer, "无问题")
        self.s.tick()
        return self.s.RUNNING["claude"]["job"]

    def test_clean_import_and_defaults(self):
        names = ("大活先确认计划", "大活最多任务单数", "任务单最多打回轮数", "主管最多答问数")
        attrs = ("LEAD_CONFIRM", "LEAD_MAX_ITEMS", "LEAD_MAX_REDO", "LEAD_MAX_ANSWERS")
        expected = (True, 6, 2, 3)
        self.assertEqual(tuple(getattr(self.s, attr) for attr in attrs), expected)
        cfg = json.loads(self.cfg.read_text(encoding="utf-8"))
        for name in names:
            del cfg[name]
        self.cfg.write_text(json.dumps(cfg), encoding="utf-8")
        fallback = self.import_server()
        self.assertEqual(tuple(getattr(fallback, attr) for attr in attrs), expected)

    def test_requires_supervisor_and_uses_selected_model(self):
        request = {"agent": "lead", "prompt": "目标", "project": str(self.project)}
        self.assertIn("error", self.s.api_new_task(request))
        self.assertIn("error", self.s.api_new_task({**request, "agent": "split"}))
        parent = self.issue(lead="agy", model="chosen-model")
        self.assertEqual(parent["model"], "chosen-model")
        self.assertEqual(self.calls[-1].model, "chosen-model")

    def test_plan_discards_supervisor_and_disabled_worker_before_capping(self):
        self.s.LEAD_MAX_ITEMS = 2
        self.s.S["agents_on"]["agy"] = False
        parent = self.issue(confirm=True)
        self.reply("claude", fenced({"action": "plan", "text": "分工说明", "items": [
            self.item(0, "claude"), self.item(1), self.item(2, "agy"), self.item(3), self.item(4)]}),
            session="lead-session")
        self.assertEqual(parent["plan_items"], [self.item(1), self.item(3)])
        self.assertIn("丢掉 1 项派给主管自己", parent["note"])
        self.assertIn("丢掉 1 项派给已关闭 agent", parent["note"])
        self.assertIn("丢掉后面 1 项", parent["note"])
        self.assertEqual(self.s.task_view(parent["id"], 0)["plan_agents"], ["codex"])

    def test_no_doers_and_invalid_plan_go_to_owner_with_raw_reply(self):
        parent = self.issue()
        self.s.S["agents_on"].update(codex=False, agy=False)
        raw = fenced({"action": "plan", "text": "只有我能做。", "items": [self.item(1, "claude")]})
        self.reply("claude", raw)
        self.assertEqual(parent["status"], "等你定")
        self.assertIn("没有可用的做方", parent["note"])
        self.assertIn(raw, parent["note"])
        self.assertEqual(parent["children"], [])
        self.s.S["agents_on"]["codex"] = True
        parent = self.issue()
        raw = "计划回复没有任务单。"
        self.reply("claude", raw)
        self.assertIn("没解析出计划", parent["note"])
        self.assertIn(raw, parent["note"])
        self.assertEqual(parent["status"], "等你定")

    def test_confirm_accepts_edited_plan_and_validates_assignments(self):
        parent = self.plan(count=2, confirm=True)
        self.assertEqual(parent["status"], "等你定")
        self.assertFalse(parent["children"])
        self.s.tick()
        self.assertEqual(len(self.calls), 1)
        self.s.LEAD_MAX_ITEMS = 2
        for invalid in ([self.item(1, "claude")], [self.item(1)] * 3):
            r = self.s.api_task_action(parent["id"], "plan_confirm", {"items": invalid})
            self.assertIn("error", r)
        self.s.S["agents_on"]["agy"] = False
        r = self.s.api_task_action(parent["id"], "plan_confirm", {"items": [self.item(1, "agy")]})
        self.assertIn("error", r)
        self.s.S["agents_on"]["agy"] = True
        edited = [{"agent": "agy", "title": "改过的标题", "prompt": "改过的正文"}, self.item(3)]
        self.act(parent, "plan_confirm", items=edited)
        self.assertEqual(parent["plan_items"], edited)
        self.assertEqual(parent["status"], "进行中")
        self.assertEqual([(c["agent"], c["title"], c["prompt"], c["parent"]) for c in self.children(parent)],
                         [(x["agent"], x["title"], x["prompt"], parent["id"]) for x in edited])

    def test_auto_plan_review_accept_and_summary_in_order(self):
        parent = self.plan(count=2)
        self.assertEqual(parent["status"], "进行中")
        first, second = self.children(parent)
        call = self.until_accept(first)
        self.assertEqual((call.mode, call.session, call.ref[1]), ("readonly", "lead-session", parent["id"]))
        for context in (first["prompt"], "做完了", "+改动示例", "无问题"):
            self.assertIn(context, call.prompt)
        self.assertIn("主管", self.calls[1].prompt)
        self.assertIn("第 1 张", self.calls[1].prompt)
        self.assertEqual(second["status"], "排队")
        self.reply("claude", fenced({"action": "accept", "note": "第一张通过"}))
        self.assertEqual(first["status"], "完成")
        self.assertEqual(self.s.task_summary(parent)["children_done"], 1)
        self.assertEqual(self.s.task_summary(second)["lead_parent"], parent["id"])
        self.until_accept(second)
        self.assertIn("第 2 张", self.calls[-3].prompt)
        self.reply("claude", fenced({"action": "accept", "note": "第二张通过"}))
        self.s.tick()
        call = self.s.RUNNING["claude"]["job"]
        self.assertEqual((call.mode, call.session, call.ref[2]), ("readonly", "lead-session", "写总结"))
        self.assertIn("任务单 1", call.prompt)
        self.assertIn("任务单 2", call.prompt)
        self.reply("claude", "两张任务单都做完了。")
        self.assertEqual((parent["status"], parent["note"]), ("等你定", "两张任务单都做完了。"))
        self.act(parent, "approve")
        self.assertEqual(parent["status"], "完成")
        self.assertEqual([d["action"] for d in parent["lead_log"]], ["plan", "accept", "accept", "summary"])
        detail = self.s.task_view(parent["id"], 0)
        self.assertEqual([r["step"] for r in detail["child_rows"]], ["完成", "完成"])
        self.assertTrue(all(e["w"] == self.s.name("claude") for e in detail["events"]))
        self.assertTrue(any("验收通过" in m["text"] and m["task_id"] == parent["id"] for m in self.s.CHAT["messages"]))
        records = self.s.parse_progress_records(self.progress.read_bytes())
        supervisor = [r for r in records if r["project"].endswith("（大活）")]
        self.assertEqual([(r["who"], r["status"]) for r in supervisor], [("Claude(中控)", "开始"), ("Claude(中控)", "完成")])

    def test_supervisor_answers_and_worker_resumes_same_session(self):
        parent = self.plan()
        child, = self.children(parent)
        self.s.tick()
        self.reply("codex", question="文件名是什么？", session="worker-session", error="做方停在提问这一步")
        self.assertEqual(child["phase"], "ask")
        self.s.tick()
        call = self.s.RUNNING["claude"]["job"]
        self.assertEqual((call.mode, call.session), ("readonly", "lead-session"))
        for context in ("大活目标", child["prompt"], "文件名是什么？", "上线、发布、推送、花钱、删项目以外东西"):
            self.assertIn(context, call.prompt)
        self.reply("claude", fenced({"action": "answer", "text": "用 result.txt"}))
        self.assertEqual(child["lead_answers"], 1)
        self.s.tick()
        call = self.s.RUNNING["codex"]["job"]
        self.assertEqual((call.mode, call.session), ("work", "worker-session"))
        self.assertIn("主管Claude的回答", call.prompt)
        self.assertIn("用 result.txt", call.prompt)
        self.reply("codex", "已处理")
        self.assertEqual(child["phase"], "review")

    def test_answer_limit_escalates_and_user_can_reply(self):
        self.s.LEAD_MAX_ANSWERS = 1
        parent = self.plan()
        child, = self.children(parent)
        self.s.tick()
        self.reply("codex", question="第一个问题", session="worker-session")
        self.s.tick()
        self.reply("claude", fenced({"action": "answer", "text": "答案"}))
        self.s.tick()
        self.reply("codex", question="第二个问题")
        self.s.tick()
        self.assertEqual(child["status"], "等你定")
        self.assertIn("第二个问题", child["note"])
        self.assertIn("已经答了 1 个", child["note"])
        self.assertNotIn("claude", self.s.RUNNING)
        self.act(child, "say", text="用户亲自答")
        self.s.tick()
        call = self.s.RUNNING["codex"]["job"]
        self.assertEqual(call.session, "worker-session")
        self.assertIn("用户亲自答", call.prompt)

    def test_supervisor_escalates_question_with_reason(self):
        parent = self.plan()
        child, = self.children(parent)
        self.s.tick()
        self.reply("codex", question="可以发布吗？")
        self.s.tick()
        self.reply("claude", fenced({"action": "escalate", "reason": "发布需要用户决定"}))
        self.assertEqual(child["status"], "等你定")
        self.assertIn("可以发布吗？", child["note"])
        self.assertIn("发布需要用户决定", child["note"])
        self.assertEqual(child["lead_answers"], 0)

    def test_bad_answer_and_supervisor_error_go_to_owner(self):
        for text, error, explanation in (("这不是决定", None, "解析不出来"),
                                         ("保留这句原话", "命令失败", "命令失败")):
            with self.subTest(error=error):
                parent = self.plan()
                child, = self.children(parent)
                self.s.tick()
                self.reply("codex", question="还差什么？")
                self.s.tick()
                self.reply("claude", text, error=error)
                self.assertEqual(child["status"], "等你定")
                for fragment in ("还差什么？", text, explanation):
                    self.assertIn(fragment, child["note"])

    def test_redo_through_recheck_and_limit(self):
        self.s.LEAD_MAX_REDO = 1
        parent = self.plan()
        child, = self.children(parent)
        self.until_accept(child)
        self.reply("claude", fenced({"action": "redo", "note": "补齐边界情况"}))
        self.assertEqual(child["redo"], 1)
        self.s.tick()
        call = self.s.RUNNING["codex"]["job"]
        self.assertEqual(call.session, "worker-session")
        self.assertIn("补齐边界情况", call.prompt)
        self.until_accept(child, work_reply="已重做")
        self.reply("claude", fenced({"action": "redo", "note": "再改一次"}))
        self.assertEqual(child["redo"], 1)
        self.assertEqual(child["status"], "等你定")
        self.assertIn("再改一次", child["note"])
        self.assertIn("已经打回 1 轮", child["note"])
        self.assertEqual([d["action"] for d in parent["lead_log"]], ["plan", "redo", "escalate"])

    def test_bad_accept_goes_to_owner_and_owner_can_approve(self):
        parent = self.plan(count=2)
        first, second = self.children(parent)
        self.until_accept(first)
        self.reply("claude", "我没有按格式回复")
        self.assertEqual(first["status"], "等你定")
        self.assertIn("解析不出来", first["note"])
        self.act(first, "approve")
        self.s.tick()
        self.assertEqual(second["status"], "进行中")

    def test_rejected_child_blocks_parent_until_user_skips(self):
        parent = self.plan(count=2)
        first, second = self.children(parent)
        self.until_accept(first)
        self.reply("claude", fenced({"action": "escalate", "reason": "请用户验收"}))
        self.act(first, "reject", note="没有达到要求")
        self.assertEqual(first["status"], "打回")
        self.assertEqual(parent["status"], "等你定")
        self.assertIn("任务单#%s" % first["id"], parent["note"])
        self.s.tick()
        self.assertEqual(second["status"], "排队")
        self.act(parent, "approve")
        self.s.tick()
        self.assertEqual(second["status"], "进行中")
        self.assertEqual(first["status"], "打回")

    def test_parent_rejection_stops_queued_children(self):
        parent = self.plan(count=3)
        first, second, third = self.children(parent)
        self.s.tick()
        self.reply("codex", error="做方出错了")
        self.assertEqual(first["status"], "出错")
        self.assertEqual(parent["status"], "等你定")
        self.act(parent, "reject")
        self.assertEqual(parent["status"], "打回")
        self.assertEqual([second["status"], third["status"]], ["已停止", "已停止"])

    def test_stopped_future_child_pauses_parent_but_active_child_can_finish(self):
        parent = self.plan(count=3)
        first, second, third = self.children(parent)
        self.s.tick()
        self.act(second, "stop")
        self.assertEqual(first["status"], "进行中")
        self.assertEqual(parent["status"], "等你定")
        self.assertIn("任务单#%s" % second["id"], parent["note"])
        self.until_accept(first)
        self.reply("claude", fenced({"action": "accept", "note": "通过"}))
        self.assertEqual(parent["status"], "等你定")
        self.assertIn("任务单#%s" % second["id"], parent["note"])
        self.assertEqual(third["status"], "排队")
        self.act(parent, "approve")
        self.s.tick()
        self.assertEqual(third["status"], "进行中")

    def test_supervisor_can_review_but_waits_when_busy(self):
        parent = self.plan(reviewer="claude")
        child, = self.children(parent)
        self.s.tick()
        self.reply("codex", "已完成")
        self.s.tick()
        job = self.s.RUNNING["claude"]["job"]
        self.assertEqual(job.ref[1], child["id"])
        self.assertIsNone(job.session)
        self.reply("claude", "无问题", session="review-session")
        self.start_job("claude", "readonly", "别的任务", str(self.project), "opus", None, ("disc", 1, "讨论"), lambda st, job: None)
        count = len(self.calls)
        self.s.tick()
        self.assertEqual(len(self.calls), count)
        self.assertEqual(self.s.task_view(parent["id"], 0)["child_rows"][0]["step"], "验收")
        self.reply("claude", "讨论完毕")
        self.s.tick()
        job = self.s.RUNNING["claude"]["job"]
        self.assertEqual((job.ref[1], job.session), (parent["id"], "lead-session"))

    def test_review_round_limit_and_no_reviewer_both_reach_acceptance(self):
        self.s.MAX_ROUNDS = 1
        parent = self.plan()
        self.s.tick()
        self.reply("codex", "第一版")
        self.s.tick()
        self.reply("agy", "- 修改一处")
        self.s.tick()
        self.reply("codex", "已按检查意见改")
        self.s.tick()
        self.assertIn("已来回 1 轮", self.s.RUNNING["claude"]["job"].prompt)
        self.act(parent, "stop")
        self.reply("claude")
        self.s.S["agents_on"]["agy"] = True
        self.s.S["agents_on"]["claude"] = True
        self.plan()
        self.s.tick()
        self.s.S["agents_on"].update(agy=False, claude=False)
        self.reply("codex", "没有别的开着")
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)
        self.s.S["agents_on"]["claude"] = True
        self.s.tick()
        self.assertIn("跳过检查", self.s.RUNNING["claude"]["job"].prompt)

    def test_stop_parent_cancels_supervisor_and_queue(self):
        parent = self.plan(count=2)
        first, second = self.children(parent)
        self.s.tick()
        self.reply("codex", question="第一个问题")
        self.s.tick()
        job = self.s.RUNNING["claude"]["job"]
        self.act(parent, "stop")
        self.assertTrue(job.stopped)
        self.assertEqual([parent["status"], first["status"], second["status"]], ["已停止"] * 3)
        self.reply("claude", fenced({"action": "answer", "text": "迟到的回复"}))
        self.s.tick()
        self.assertEqual(first["lead_answers"], 0)
        self.assertEqual(len(self.calls), 3)

    def test_stop_parent_cancels_running_worker_and_queue(self):
        parent = self.plan(count=2)
        self.s.tick()
        job = self.s.RUNNING["codex"]["job"]
        self.act(parent, "stop")
        self.assertTrue(job.stopped)
        self.reply("codex", "迟到的回复")
        self.s.tick()
        self.assertEqual([c["status"] for c in self.children(parent)], ["已停止", "已停止"])

    def test_stop_while_waiting_for_plan_confirmation(self):
        parent = self.plan(confirm=True)
        self.act(parent, "stop")
        self.assertEqual(parent["status"], "已停止")
        self.assertEqual(parent["children"], [])

    def test_restart_retries_acceptance_and_starts_next_child(self):
        parent = self.plan(count=2)
        first, _ = self.children(parent)
        old_job = self.until_accept(first)

        parent = self.restart(parent)
        first, second = self.children(parent)
        self.assertEqual(parent["status"], "进行中")
        self.assertEqual((first["status"], first["phase"], second["status"]), ("等检查", "accept", "排队"))
        self.s.tick()
        job = self.s.RUNNING["claude"]["job"]
        self.assertIsNot(job, old_job)
        self.assertEqual((job.mode, job.session, job.ref), ("readonly", "lead-session", old_job.ref))
        self.assertNotIn("codex", self.s.RUNNING)
        self.reply("claude", fenced({"action": "accept", "note": "通过"}))
        self.s.tick()
        self.assertEqual((first["status"], second["status"]), ("完成", "进行中"))

    def test_restart_preserves_child_waiting_for_owner(self):
        parent = self.plan(count=2)
        first, _ = self.children(parent)
        self.until_accept(first)
        self.reply("claude", fenced({"action": "escalate", "reason": "请你验收"}))

        parent = self.restart(parent)
        first, second = self.children(parent)
        self.s.tick()
        self.assertEqual((parent["status"], first["status"], second["status"]), ("进行中", "等你定", "排队"))
        self.assertIn("请你验收", first["note"])
        self.assertFalse(self.s.RUNNING)
        self.act(first, "approve")
        self.s.tick()
        self.assertEqual(second["status"], "进行中")

    def test_restart_retries_supervisor_answer(self):
        parent = self.plan()
        self.s.tick()
        self.reply("codex", question="重启后还会问吗？", session="worker-session")
        self.s.tick()
        old_job = self.s.RUNNING["claude"]["job"]

        parent = self.restart(parent)
        child, = self.children(parent)
        self.assertEqual((parent["status"], child["status"], child["phase"]), ("进行中", "进行中", "ask"))
        self.s.tick()
        job = self.s.RUNNING["claude"]["job"]
        self.assertIsNot(job, old_job)
        self.assertEqual(job.session, "lead-session")
        self.assertIn("重启后还会问吗？", job.prompt)
        self.reply("claude", fenced({"action": "answer", "text": "继续做"}))
        self.s.tick()
        job = self.s.RUNNING["codex"]["job"]
        self.assertEqual(job.session, "worker-session")
        self.assertIn("继续做", job.prompt)

    def test_restart_interrupts_active_worker_and_waits_for_owner(self):
        parent = self.plan(count=2)
        self.s.tick()
        self.assertIn("codex", self.s.RUNNING)

        parent = self.restart(parent)
        first, second = self.children(parent)
        self.s.tick()
        self.assertEqual((parent["status"], parent["lead_stage"]), ("等你定", "blocked"))
        self.assertEqual((first["status"], second["status"]), ("出错", "排队"))
        self.assertIn("中控关闭", first["note"])
        self.assertIn("任务单#%s" % first["id"], parent["note"])
        self.assertFalse(self.s.RUNNING)
        self.act(parent, "approve")
        self.s.tick()
        self.assertEqual(second["status"], "进行中")

    def test_restart_retries_plan_and_summary(self):
        parent = self.issue()
        parent = self.restart(parent)
        self.assertEqual((parent["status"], parent["lead_stage"]), ("进行中", "plan"))
        self.s.tick()
        self.assertEqual(self.s.RUNNING["claude"]["job"].ref[2], "出计划")
        self.reply("claude", fenced({"action": "plan", "text": "分工说明", "items": [self.item(1)]}),
                   session="lead-session")
        child, = self.children(parent)
        self.until_accept(child)
        self.reply("claude", fenced({"action": "accept", "note": "通过"}))
        self.s.tick()

        parent = self.restart(parent)
        self.assertEqual((parent["status"], parent["lead_stage"]), ("进行中", "summary"))
        self.s.tick()
        job = self.s.RUNNING["claude"]["job"]
        self.assertEqual((job.ref[2], job.session), ("写总结", "lead-session"))
        self.reply("claude", "总结已完成")
        self.assertEqual((parent["status"], parent["note"]), ("等你定", "总结已完成"))

    def test_stop_parent_closes_child_waiting_for_owner(self):
        parent = self.plan(count=2)
        first, second = self.children(parent)
        self.until_accept(first)
        self.reply("claude", fenced({"action": "escalate", "reason": "请你验收"}))
        self.assertEqual(first["status"], "等你定")
        self.act(parent, "stop")
        self.assertEqual([t["status"] for t in (parent, first, second)], ["已停止"] * 3)
        self.assertIn("大活已停止", first["note"])
        self.assertIn("error", self.s.api_task_action(first["id"], "approve", {}))

    def test_reject_parent_closes_child_waiting_for_owner(self):
        parent = self.plan(count=3)
        first, second, third = self.children(parent)
        self.until_accept(first)
        self.reply("claude", fenced({"action": "escalate", "reason": "请你验收"}))
        self.act(second, "stop")
        self.assertEqual((parent["status"], first["status"]), ("等你定", "等你定"))
        self.act(parent, "reject")
        self.assertEqual(parent["status"], "打回")
        self.assertEqual([c["status"] for c in (first, second, third)], ["已停止"] * 3)
        self.assertIn("大活打回", first["note"])

    def test_disabled_worker_notes_and_resumes_in_order(self):
        parent = self.issue()
        self.reply("claude", fenced({"action": "plan", "text": "分工说明",
                                     "items": [self.item(0, "claude"), self.item(1), self.item(2), self.item(3)]}))
        first, second, third = self.children(parent)
        plan_note = parent["note"]
        self.until_accept(first)
        self.reply("claude", fenced({"action": "accept", "note": "通过"}))

        self.assertTrue(self.s.api_toggle("codex", {"on": False})["ok"])
        self.s.tick()
        self.s.tick()
        self.assertEqual((first["status"], second["status"], third["status"]), ("完成", "排队", "排队"))
        self.assertFalse(self.s.RUNNING)
        note = self.s.task_summary(second)["note"]
        for fragment in ("任务单#%s" % second["id"], self.s.name("codex"), "关着", "打开后开始"):
            self.assertIn(fragment, note)
        self.assertEqual(self.s.task_summary(parent)["note"].splitlines(), [plan_note, note])
        self.assertEqual(self.s.task_view(second["id"], 0)["note"], note)
        self.assertFalse(third["note"])

        self.assertTrue(self.s.api_toggle("codex", {"on": True})["ok"])
        self.s.tick()
        self.assertEqual((second["status"], third["status"]), ("进行中", "排队"))
        self.assertEqual((parent["note"], second["note"]), (plan_note, ""))

    def test_disabled_supervisor_waits_before_planning(self):
        self.assertTrue(self.s.api_toggle("claude", {"on": False})["ok"])
        result = self.s.api_new_task({"agent": "lead", "lead": "claude", "prompt": "目标", "project": str(self.project)})
        self.assertTrue(result.get("ok"), result)
        parent = self.s.find_task(result["id"])
        self.s.tick()
        self.assertEqual(parent["status"], "排队")
        self.assertFalse(self.calls)
        self.assertIn("主管关着", self.s.task_summary(parent)["note"])

        self.assertTrue(self.s.api_toggle("claude", {"on": True})["ok"])
        self.s.tick()
        self.assertFalse(parent["note"])
        job = self.s.RUNNING["claude"]["job"]
        self.assertEqual((job.mode, job.ref[2]), ("readonly", "出计划"))

    def test_disabled_supervisor_defers_pending_answer(self):
        parent = self.plan()
        self.s.tick()
        self.assertTrue(self.s.api_toggle("claude", {"on": False, "handle": "finish"})["ok"])
        self.reply("codex", question="改哪一段？")
        self.s.tick()
        self.assertFalse(self.s.RUNNING)
        self.assertEqual(parent["lead_req"]["type"], "answer")
        self.assertIn("主管关着", self.s.task_summary(parent)["note"])

        self.assertTrue(self.s.api_toggle("claude", {"on": True})["ok"])
        self.s.tick()
        self.assertFalse(parent["note"])
        job = self.s.RUNNING["claude"]["job"]
        self.assertEqual((job.mode, job.session), ("readonly", "lead-session"))
        self.assertIn("改哪一段？", job.prompt)

    def test_accept_with_missing_or_blank_note_completes_child(self):
        decisions = ({"action": "accept"}, {"action": "accept", "note": ""}, {"action": "accept", "note": "  "})
        for decision in decisions:
            with self.subTest(decision=decision):
                parent = self.plan()
                child, = self.children(parent)
                try:
                    self.until_accept(child)
                    self.reply("claude", fenced(decision))
                    self.assertEqual((child["status"], child["note"]), ("完成", "主管验收通过"))
                    self.assertEqual((parent["lead_log"][-1]["action"], parent["lead_log"][-1]["text"]), ("accept", ""))
                finally:
                    self.act(parent, "stop")

    def test_legacy_split_is_readable_history(self):
        task = self.s.new_task("旧版任务", str(self.project), "claude", "opus", "auto")
        task.update(kind="split", status="等你定", split_items=[self.item(1)])
        self.s.save()
        self.s.S["tasks"] = []
        self.s.load()
        self.s.tick()
        view = self.s.task_view(task["id"], 0)
        self.assertEqual((view["kind"], view["split_items"]), ("split", [self.item(1)]))
        self.assertFalse(self.calls)
        self.assertIn("error", self.s.api_task_action(task["id"], "approve", {}))
