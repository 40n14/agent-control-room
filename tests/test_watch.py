import json
import unittest

import test_lead


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.board = test_lead.LeadTests()
        self.addCleanup(self.board.doCleanups)
        self.board.setUp()
        self.s = self.board.s
        self.clock = 1_000_000
        self.s.watch_now = lambda: self.clock

    def job(self, agent="claude"):
        return self.s.RUNNING[agent]["job"]

    def decision(self, action, **fields):
        return self.board.reply("claude", test_lead.fenced({"action": action, **fields}))

    def proposal(self, *items):
        self.decision("plan", text="初步方案", items=list(items))

    def start(self, *, watch=True, count=1):
        p = self.board.plan(watch=watch, count=count)
        self.s.tick()
        return p, self.board.children(p)

    def talk(self, p, text, *, tick=True):
        self.board.act(p, "talk", text=text)
        if tick:
            self.s.tick()

    def messages(self, p):
        return [m["text"] for m in self.s.CHAT["messages"] if m["task_id"] == p["id"]]

    def finish_child(self, child):
        self.board.until_accept(child, work_reply="已核对结果")
        self.decision("accept", note="通过")

    def finish_round(self, child):
        self.finish_child(child)
        self.s.tick()

    def advance(self, minutes=5):
        self.clock += minutes * 60

    def event(self, child, text="正在改文件"):
        self.s.add_event("task", child["id"], self.s.name(child["agent"]), self.s.runner.ev("改", text))

    def peek(self, child):
        self.event(child)
        self.advance()
        self.s.tick()
        job = self.job()
        self.assertIn("看一眼", job.ref[2])
        self.assertEqual((job.mode, job.session), ("readonly", "lead-session"))
        return job

    def test_ask_user_then_propose(self):
        p = self.board.issue(confirm=True)
        self.assertIn("能从项目文件里看出来的自己看，不问", self.job().prompt)
        self.decision("ask", text="目标文件在哪？")
        self.assertEqual((p["status"], p["lead_stage"], p["note"]), ("等你定", "discuss", "目标文件在哪？"))
        self.assertTrue(any("目标文件在哪？" in m for m in self.messages(p)))
        self.talk(p, "在 docs/ 下")
        self.assertIn("在 docs/ 下", self.job().prompt)
        self.proposal(self.board.item(1))
        self.assertEqual((p["lead_stage"], p["children"]), ("confirm", []))
        talk = self.s.task_view(p["id"], 0)["talk"]
        self.assertEqual([m["who"] for m in talk], ["lead", "user", "lead"])
        self.assertEqual([m["text"] for m in talk], ["目标文件在哪？", "在 docs/ 下", "初步方案"])
        self.assertTrue(all(m["time"] for m in talk))

    def test_feedback_replaces_unconfirmed_plan(self):
        p = self.board.plan(confirm=True)
        self.talk(p, "先做说明")
        self.assertIn("先做说明", self.job().prompt)
        stale = self.s.api_task_action(p["id"], "plan_confirm", {"items": p["plan_items"]})
        self.assertIn("error", stale)
        revised = self.board.item(2, "agy")
        self.decision("plan", text="先做说明，再继续", items=[revised])
        self.assertEqual((p["lead_stage"], p["plan_items"], p["children"]), ("confirm", [revised], []))
        self.board.act(p, "plan_confirm", items=p["plan_items"])
        self.assertEqual(self.board.children(p)[0]["title"], revised["title"])

    def test_failed_revision_preserves_confirmable_plan_and_explains_failure(self):
        p = self.board.plan(confirm=True)
        original = p["plan_items"][:]
        invalid_plan = json.dumps({"action": "plan", "text": 42, "items": [self.board.item(2)]})
        for reply, error, reason in [("", "主管超时", "主管超时"), (invalid_plan, None, "没解析出计划")]:
            with self.subTest(reason=reason):
                self.talk(p, "请改一下方案")
                self.board.reply("claude", reply, error=error)
                self.assertEqual((p["status"], p["lead_stage"], p["plan_items"]), ("等你定", "confirm", original))
                self.assertIn(reason, p["note"])
                self.assertIn("原方案已保留", p["talk"][-1]["text"])
                self.assertIn(reason, self.messages(p)[-1])
        self.board.act(p, "plan_confirm", items=original)
        self.assertEqual(self.board.children(p)[0]["title"], original[0]["title"])

    def test_plan_accepts_missing_text_and_legacy_arrays(self):
        p = self.board.issue(confirm=True)
        first, second, third = (self.board.item(n) for n in range(1, 4))
        self.decision("plan", items=[first])
        self.assertEqual((p["plan_items"], p["talk"][-1]["text"]), ([first], ""))
        for item, reply in [(second, json.dumps([second])), (third, "分工如下\n" + test_lead.fenced([third]))]:
            with self.subTest(item=item["title"]):
                self.talk(p, "请换个方案")
                self.board.reply("claude", reply)
                self.assertEqual((p["lead_stage"], p["plan_items"]), ("confirm", [item]))

    def test_discuss_summary_marks_a_pending_answer_until_supervisor_replies(self):
        p = self.board.issue(confirm=True)
        self.decision("ask", text="先做哪部分？")
        question = self.s.CHAT["messages"][-1]
        self.assertEqual((question["task_id"], question["is_decision"]), (p["id"], True))
        self.assertFalse(self.s.state_view()["tasks"][0]["talk_pending"])
        self.talk(p, "先做说明", tick=False)
        self.assertTrue(self.s.state_view()["tasks"][0]["talk_pending"])
        self.s.tick()
        self.assertTrue(self.s.task_view(p["id"], 0)["talk_pending"])
        self.decision("ask", text="说明放在哪？")
        summary = self.s.state_view()["tasks"][0]
        self.assertEqual((summary["lead_stage"], summary["note"], summary["talk_pending"]),
                         ("discuss", "说明放在哪？", False))

    def test_question_limit_requires_a_plan(self):
        self.s.LEAD_MAX_QUESTIONS = 1
        p = self.board.issue(confirm=True)
        self.decision("ask", text="第一问")
        self.talk(p, "回答")
        self.assertIn("这次必须给出方案，把还不确定的地方写进方案说明", self.job().prompt)
        self.decision("ask", text="再问一次")
        self.assertEqual((p["lead_questions"], p["lead_stage"], p["children"]), (1, "confirm", []))
        self.assertIn("提问已达上限", p["note"])
        self.talk(p, "请按现有信息给方案")
        self.proposal(self.board.item(1))
        self.assertEqual(len(p["plan_items"]), 1)

    def test_automatic_plan_still_waits_for_questions(self):
        p = self.board.issue(confirm=False)
        self.decision("ask", text="用哪一版？")
        self.assertEqual(p["lead_stage"], "discuss")
        self.talk(p, "用第二版")
        self.proposal(self.board.item(2))
        self.s.tick()
        child, = self.board.children(p)
        self.assertEqual((p["lead_stage"], child["status"]), ("run", "进行中"))

    def test_running_reply_leaves_assignments_intact(self):
        p, (child,) = self.start(watch=False)
        self.talk(p, "做到哪里了？")
        self.assertIn("做到哪里了？", self.job().prompt)
        self.assertIn("任务#%s" % child["id"], self.job().prompt)
        self.assertIn("进行中 / 干活", self.job().prompt)
        self.decision("reply", text="还在修改")
        self.assertEqual((p["children"], child["status"]), ([child["id"]], "进行中"))
        self.assertEqual(p["talk"][-1]["text"], "还在修改")

    def test_adjust_cancels_queued_child_without_blocking(self):
        p, (first, second) = self.start(watch=False, count=2)
        self.talk(p, "第二张取消")
        self.decision("adjust", text="取消第二张", cancel=[second["id"]])
        self.assertEqual((second["status"], second["note"]), ("已停止", "主管按用户的要求取消"))
        self.assertEqual(p["lead_stage"], "run")
        self.finish_round(first)
        self.assertEqual(self.job().ref[2], "写总结")

    def test_adjust_appends_child_and_reports_excess(self):
        p, (first,) = self.start(watch=False)
        self.s.LEAD_MAX_ITEMS = 2
        self.talk(p, "追加两张")
        self.decision("adjust", text="追加", add=[self.board.item(2), self.board.item(3)])
        self.assertEqual([c["title"] for c in self.board.children(p)], [first["title"], "任务单 2"])
        self.assertIn("丢掉后面 1 项", p["talk"][-1]["text"])

    def test_adjust_forwards_to_active_worker_after_its_reply(self):
        p, (child,) = self.start(watch=False)
        self.talk(p, "告诉做方只改说明")
        self.decision("adjust", text="已转达", say={"child": child["id"], "text": "只改说明"})
        self.assertFalse(self.job("codex").stopped)
        self.board.reply("codex", "第一步做完", session="worker-session")
        self.s.tick()
        resumed = self.job("codex")
        self.assertEqual(resumed.session, "worker-session")
        self.assertIn("主管转达：\n只改说明", resumed.prompt)

    def test_adjust_invalid_ids_and_states_are_reported(self):
        p, (first, second) = self.start(watch=False, count=2)
        self.talk(p, "调整任务")
        self.decision("adjust", text="处理情况", cancel=[999, first["id"]],
                      say={"child": second["id"], "text": "无效转话"})
        self.assertEqual((first["status"], second["status"], second["pending_say"]), ("进行中", "排队", []))
        note = p["talk"][-1]["text"]
        self.assertIn("未取消任务单#999", note)
        self.assertIn("未取消任务单#%s" % first["id"], note)
        self.assertIn("未转话给任务单#%s" % second["id"], note)

    def test_adjust_replaces_last_queued_child_without_starting_summary(self):
        p, (first, second) = self.start(watch=False, count=2)
        self.finish_child(first)
        self.talk(p, "换掉最后一张")
        self.assertEqual(second["status"], "排队")
        self.decision("adjust", text="换好了", cancel=[second["id"]], add=[self.board.item(3)])
        self.s.tick()
        self.assertEqual(p["lead_stage"], "run")
        self.assertEqual(self.board.children(p)[-1]["status"], "进行中")
        self.assertNotIn("claude", self.s.RUNNING)

    def test_final_followup_starts_without_confirmation(self):
        p, (child,) = self.start(watch=False)
        self.finish_round(child)
        self.board.reply("claude", "总结")
        self.assertEqual(p["lead_stage"], "final")
        self.s.LEAD_CONFIRM = True
        self.talk(p, "再查一次")
        self.decision("plan", text="好，再查一次", items=[self.board.item(2)])
        self.s.tick()
        added = self.board.children(p)[-1]
        self.assertEqual((p["lead_stage"], added["status"]), ("run", "进行中"))
        self.assertIn("好，再查一次", p["talk"][-1]["text"])

    def test_final_followup_gets_fresh_item_budget_in_both_modes(self):
        self.s.LEAD_MAX_ITEMS = self.s.WATCH_MAX_ITEMS = 1
        for watch in (False, True):
            with self.subTest(watch=watch):
                p, (child,) = self.start(watch=watch)
                self.finish_round(child)
                if watch:
                    self.decision("done", text="总结")
                else:
                    self.board.reply("claude", "总结")
                self.talk(p, "补一项")
                self.assertIn("最多 1 张", self.job().prompt)
                added = self.board.item(2)
                self.decision("plan", items=[added, self.board.item(3)])
                self.assertIn("丢掉后面 1 项", p["talk"][-1]["text"])
                self.s.tick()
                first, followup = self.board.children(p)
                self.assertEqual((first["status"], followup["title"], followup["status"], p["lead_stage"]),
                                 ("完成", added["title"], "进行中", "run"))
                self.board.act(p, "stop")
                self.board.reply(followup["agent"])

    def test_talk_adjust_and_reply_can_omit_text(self):
        p, (child,) = self.start(watch=False)
        self.talk(p, "再补一张")
        self.decision("adjust", add=[self.board.item(2)])
        self.assertEqual(len(p["children"]), 2)
        self.assertEqual(p["talk"][-1]["text"], "")
        self.talk(p, "收到吗？")
        self.decision("reply")
        self.assertEqual(p["talk"][-1]["text"], "")
        self.assertEqual(child["status"], "进行中")

    def test_talk_arriving_during_acceptance_and_during_talk_is_delivered(self):
        p, (child,) = self.start(watch=False)
        self.board.until_accept(child)
        accepting = self.job()
        self.talk(p, "先看第一点")
        self.talk(p, "也看第二点")
        self.assertIs(self.job(), accepting)
        self.decision("accept")
        self.s.tick()
        prompt = self.job().prompt.split("本次要处理的用户消息：", 1)[1]
        self.assertIn("先看第一点\n也看第二点", prompt)
        self.talk(p, "还有第三点", tick=False)
        self.decision("reply", text="前两点收到")
        self.s.tick()
        prompt = self.job().prompt.split("本次要处理的用户消息：", 1)[1]
        self.assertIn("还有第三点", prompt)
        self.assertNotIn("先看第一点", prompt)
        self.decision("reply", text="第三点也收到")
        self.s.tick()
        self.assertEqual(self.job().ref[2], "写总结")

    def test_terminal_lead_and_child_cannot_use_talk(self):
        p, (child,) = self.start(watch=False)
        self.assertIn("error", self.s.api_task_action(child["id"], "talk", {"text": "无效"}))
        self.assertIn("error", self.s.api_task_action(child["id"], "say", {"text": "请经主管转达"}))
        self.finish_round(child)
        self.board.reply("claude", "总结")
        self.board.act(p, "approve")
        self.assertEqual(p["status"], "完成")
        length = len(p["talk"])
        self.assertIn("error", self.s.api_task_action(p["id"], "talk", {"text": "已经结束"}))
        self.assertEqual(len(p["talk"]), length)

    def test_watch_more_dispatches_next_round_and_uses_watch_item_limit(self):
        self.s.LEAD_MAX_ITEMS = 1
        p, (child,) = self.start()
        self.finish_round(child)
        next_job = self.job()
        self.assertEqual(next_job.ref[2], "下一步")
        self.assertIn("已核对结果", next_job.prompt)
        self.assertIn("分工说明", next_job.prompt)
        self.decision("more", text="第一轮结束，还需复核", items=[self.board.item(2)])
        self.s.tick()
        added = self.board.children(p)[-1]
        self.assertEqual((p["watch_round"], p["lead_stage"], added["status"]), (2, "run", "进行中"))
        self.assertTrue(any("第一轮结束，还需复核" in m for m in self.messages(p)))

    def test_watch_done_reaches_final_acceptance(self):
        p, (child,) = self.start()
        self.finish_round(child)
        self.decision("done", text="目标做完了")
        self.assertEqual((p["status"], p["lead_stage"], p["summary"]), ("等你定", "final", "目标做完了"))
        self.assertEqual(p["talk"][-1]["text"], "目标做完了")
        self.board.act(p, "approve")
        self.assertEqual(p["status"], "完成")

    def test_watch_round_limit_and_renewal(self):
        self.s.WATCH_MAX_ROUNDS = 1
        p, (child,) = self.start()
        self.finish_round(child)
        self.assertEqual(self.job().ref[2], "下一步")
        planned = self.board.item(2)
        self.decision("more", items=[planned])
        self.assertEqual((p["status"], p["lead_stage"]), ("等你定", "limit"))
        self.assertIn("盯着最多轮数", p["note"])
        self.assertEqual(p["watch_plan"], [planned])
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)
        self.board.act(p, "approve")
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)
        self.assertEqual(self.board.children(p)[-1]["title"], planned["title"])
        self.assertEqual((p["watch_round"], p["lead_stage"]), (2, "run"))

    def test_watch_item_limit_lets_allocated_children_finish_and_refreshes(self):
        self.s.WATCH_MAX_ITEMS = 2
        p, (first,) = self.start()
        self.finish_round(first)
        self.decision("more", text="再做两项", items=[self.board.item(2), self.board.item(3)])
        self.assertEqual(len(p["children"]), 2)
        self.assertIn("丢掉后面 1 项", p["talk"][-1]["text"])
        second = self.board.children(p)[-1]
        self.finish_round(second)
        self.assertEqual(self.job().ref[2], "下一步")
        self.assertIn("最多 2 张", self.job().prompt)
        self.decision("more", text="续额后再做", items=[self.board.item(3)])
        self.assertEqual((second["status"], p["lead_stage"]), ("完成", "limit"))
        self.assertIn("盯着最多任务单数", p["note"])
        self.board.act(p, "approve")
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)
        self.assertEqual(len(p["children"]), 3)

    def test_watch_done_can_finish_at_each_limit(self):
        for rounds, items, minutes in [(1, 20, 120), (5, 1, 120), (5, 20, 1)]:
            with self.subTest(rounds=rounds, items=items, minutes=minutes):
                self.s.WATCH_MAX_ROUNDS = rounds
                self.s.WATCH_MAX_ITEMS = items
                self.s.WATCH_MAX_MINUTES = minutes
                p, (child,) = self.start()
                self.advance(1)
                self.finish_round(child)
                self.assertEqual((p["lead_stage"], self.job().ref[2]), ("next", "下一步"))
                self.decision("done")
                self.assertEqual((p["status"], p["lead_stage"], p["summary"]), ("等你定", "final", ""))
                self.board.act(p, "approve")

    def test_watch_time_limit_checks_before_starting_a_queued_child(self):
        self.s.WATCH_MAX_MINUTES = 1
        p, (first, second) = self.start(count=2)
        self.advance(1)
        self.finish_round(first)
        self.assertEqual((p["lead_stage"], second["status"]), ("limit", "排队"))
        self.assertIn("盯着最长分钟", p["note"])
        self.assertEqual(self.s.task_summary(p)["watch_minutes"], 1)
        self.advance(10)
        self.assertEqual(self.s.task_summary(p)["watch_minutes"], 1)
        self.board.act(p, "approve")
        self.s.tick()
        self.assertEqual((p["watch_round"], second["status"]), (1, "进行中"))
        self.assertEqual(self.s.watch_minutes(p, budget=True), 0)
        self.assertEqual(self.s.task_summary(p)["watch_minutes"], 1)

    def test_watch_checks_time_again_before_dispatching_next_round(self):
        self.s.WATCH_MAX_MINUTES = 1
        p, (child,) = self.start()
        self.finish_round(child)
        self.advance(1)
        self.decision("more", text="再做一轮", items=[self.board.item(2)])
        self.assertEqual((p["lead_stage"], p["children"]), ("limit", [child["id"]]))
        self.board.act(p, "approve")
        self.s.tick()
        self.assertEqual((p["watch_round"], self.board.children(p)[-1]["status"]), (2, "进行中"))

    def test_limit_accepts_talk_and_reject(self):
        self.s.WATCH_MAX_ROUNDS = 1
        p, (child,) = self.start()
        self.finish_round(child)
        self.decision("more", text="第二轮", items=[self.board.item(2)])
        self.talk(p, "先说明做了什么")
        self.decision("reply", text="第一轮已做完")
        self.assertEqual(p["lead_stage"], "limit")
        self.assertEqual(p["talk"][-1]["text"], "第一轮已做完")
        self.board.act(p, "reject", note="到这里")
        self.assertEqual(p["status"], "打回")

    def test_watch_clock_pauses_while_blocked_across_restart(self):
        self.s.WATCH_MAX_MINUTES = 3
        p, (first, second) = self.start(count=2)
        self.advance(1)
        self.board.reply(first["agent"], error="做方出错")
        self.assertEqual(p["lead_stage"], "blocked")
        self.advance(60)
        p = self.board.restart(p)
        self.advance(60)
        self.assertEqual(self.s.task_summary(p)["watch_minutes"], 1)
        self.board.act(p, "approve")
        self.s.tick()
        self.assertEqual(self.s.find_task(second["id"])["status"], "进行中")
        self.advance(1)
        self.assertEqual(self.s.watch_minutes(p, budget=True), 2)

    def test_watch_clock_pauses_during_final_acceptance(self):
        self.s.WATCH_MAX_MINUTES = 3
        p, (child,) = self.start()
        self.advance(1)
        self.finish_round(child)
        self.decision("done", text="总结")
        self.advance(60)
        self.assertEqual(self.s.task_view(p["id"], 0)["watch_minutes"], 1)
        self.talk(p, "再查一次")
        self.advance(10)
        self.decision("plan", items=[self.board.item(2)])
        self.s.tick()
        self.assertEqual((p["lead_stage"], self.board.children(p)[-1]["status"]), ("run", "进行中"))
        self.advance(1)
        self.assertEqual(self.s.watch_minutes(p, budget=True), 2)

    def test_peek_ok_only_logs_and_needs_new_events(self):
        p, (child,) = self.start()
        self.advance()
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)
        self.event(child)
        self.s.tick()
        messages = self.messages(p)
        self.decision("ok")
        self.assertEqual(p["lead_log"][-1]["action"], "peek_ok")
        self.assertEqual(self.messages(p), messages)
        self.advance()
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)

    def test_peek_prompt_bounds_events_and_checks_interval(self):
        p, (child,) = self.start()
        for i in range(41):
            self.event(child, "事件%02d:" % i + "长" * 200 + "超出部分")
        self.advance(4)
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)
        self.advance(1)
        self.s.tick()
        prompt = self.job().prompt
        self.assertIn(child["prompt"], prompt)
        self.assertNotIn("事件00:", prompt)
        self.assertIn("改 事件01:" + "长" * 193 + "\n", prompt)
        self.assertEqual(prompt.count("事件"), 41)  # 40 条和段落标题
        self.assertNotIn("超出部分", prompt)

    def test_peek_say_waits_and_forwards(self):
        p, (child,) = self.start()
        self.peek(child)
        self.decision("say", text="注意文件范围")
        self.assertFalse(self.job("codex").stopped)
        self.assertEqual(p["lead_log"][-1]["action"], "peek_say")
        self.assertTrue(any("注意文件范围" in m for m in self.messages(p)))
        self.board.reply("codex", "结束", session="worker-session")
        self.s.tick()
        self.assertIn("主管转达：\n注意文件范围", self.job("codex").prompt)

    def test_peek_interrupt_resumes_same_session(self):
        p, (child,) = self.start()
        peek = self.peek(child)
        self.assertIn("只在做方改了不该碰的地方", peek.prompt)
        worker = self.job("codex")
        self.decision("interrupt", text="请回到指定目录")
        self.assertTrue(worker.stopped)
        self.assertEqual(p["lead_log"][-1]["action"], "peek_interrupt")
        self.board.reply("codex", session="worker-session")
        self.s.tick()
        resumed = self.job("codex")
        self.assertIsNot(resumed, worker)
        self.assertEqual(resumed.session, "worker-session")
        self.assertIn("请回到指定目录", resumed.prompt)

    def test_peek_escalate_stops_worker_and_waits_for_user(self):
        p, (child,) = self.start()
        self.peek(child)
        self.decision("escalate", reason="需要选文件范围")
        self.assertTrue(self.job("codex").stopped)
        self.assertEqual(child["status"], "等你定")
        self.assertIn("需要选文件范围", child["note"])
        self.assertEqual(p["lead_log"][-1]["action"], "peek_escalate")
        self.assertIn("需要选文件范围", p["talk"][-1]["text"])
        self.assertTrue(any(m["task_id"] == child["id"] and m["is_decision"] for m in self.s.CHAT["messages"]))

    def test_watch_clock_pauses_when_peek_escalates_a_child(self):
        self.s.WATCH_MAX_MINUTES = 10
        p, (first, second) = self.start(count=2)
        self.peek(first)
        self.decision("escalate", reason="请你确认")
        self.board.reply(first["agent"])
        self.assertEqual((p["lead_stage"], first["status"]), ("run", "等你定"))
        self.advance(60)
        self.assertEqual(self.s.task_summary(p)["watch_minutes"], 5)
        self.board.act(first, "approve")
        self.s.tick()
        self.assertEqual(second["status"], "进行中")
        self.advance(1)
        self.assertEqual(self.s.watch_minutes(p, budget=True), 6)

    def test_peek_correction_limit_counts_say_and_interrupt_together(self):
        self.s.WATCH_MAX_CORRECTIONS = 2
        p, (child,) = self.start()
        self.peek(child)
        self.decision("say", text="第一次纠正")
        self.peek(child)
        self.decision("interrupt", text="第二次纠正")
        self.board.reply("codex", session="worker-session")
        self.s.tick()
        self.peek(child)
        self.decision("say", text="第三次纠正")
        self.assertEqual((child["watch_corrections"], child["status"]), (2, "等你定"))
        self.assertEqual(p["lead_log"][-1]["action"], "peek_escalate")
        self.assertIn("2 次纠正上限", child["note"])

    def test_peek_invalid_and_failed_answers_are_quiet(self):
        p, (child,) = self.start()
        for text, error in (("无法解析", None), ("", "启动失败")):
            with self.subTest(error=error):
                self.peek(child)
                messages = self.messages(p)
                self.board.reply("claude", text, error=error)
                self.assertEqual((p["lead_log"][-1]["action"], child["status"]), ("peek_ok", "进行中"))
                self.assertEqual(self.messages(p), messages)

    def test_peek_comes_after_talk(self):
        p, (child,) = self.start()
        self.event(child)
        self.advance()
        self.talk(p, "先回我的要求", tick=False)
        self.s.tick()
        self.assertIn("先回我的要求", self.job().prompt)
        self.assertNotIn("看一眼", self.job().ref[2])
        self.decision("reply", text="收到")
        self.s.tick()
        self.assertIn("看一眼", self.job().ref[2])

    def test_worker_question_queued_during_peek_is_preserved(self):
        p, (child,) = self.start()
        self.peek(child)
        self.board.reply("codex", question="需要哪一版？", session="worker-session")
        self.decision("interrupt", text="这条查看指令已经过时")
        self.assertEqual(p["lead_log"][-1]["action"], "peek_ok")
        self.s.tick()
        self.assertIn("需要哪一版？", self.job().prompt)
        self.assertIn("的问题", self.job().ref[2])
        self.assertEqual(child["phase"], "ask")

    def test_unwatched_parent_never_peeks_and_summarizes_normally(self):
        p, (child,) = self.start(watch=False)
        self.event(child)
        self.advance(10)
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)
        self.assertFalse(self.s.task_summary(p)["watch"])
        self.finish_round(child)
        self.assertEqual(self.job().ref[2], "写总结")

    def test_restart_preserves_discuss(self):
        p = self.board.issue(confirm=True)
        self.decision("ask", text="请选目录")
        p = self.board.restart(p)
        self.assertEqual((p["lead_stage"], p["note"]), ("discuss", "请选目录"))
        self.talk(p, "选第二个")
        self.assertIn("请选目录", self.job().prompt)
        self.proposal(self.board.item(1))
        self.assertEqual(p["lead_stage"], "confirm")

    def test_restart_preserves_limit_and_renews(self):
        self.s.WATCH_MAX_ROUNDS = 1
        p, (child,) = self.start()
        self.finish_round(child)
        planned = self.board.item(2)
        self.decision("more", text="计划补做", items=[planned])
        before = p["note"]
        p = self.board.restart(p)
        self.assertEqual((p["lead_stage"], p["note"], p["watch_round"]), ("limit", before, 1))
        self.board.act(p, "approve")
        self.s.tick()
        self.assertNotIn("claude", self.s.RUNNING)
        self.assertEqual(self.board.children(p)[-1]["title"], planned["title"])

    def test_restart_resumes_unanswered_and_late_user_messages(self):
        p = self.board.plan(confirm=True)
        self.talk(p, "消息一")
        self.talk(p, "消息二", tick=False)
        p = self.board.restart(p)
        self.assertTrue(self.s.task_view(p["id"], 0)["talk_pending"])
        self.s.tick()
        self.assertIn("消息一\n消息二", self.job().prompt)
        self.proposal(self.board.item(2))
        self.assertFalse(self.s.task_view(p["id"], 0)["talk_pending"])
        self.assertEqual(p["plan_items"], [self.board.item(2)])

    def test_defaults_with_and_without_example_values(self):
        expected = {
            "开工前最多问几轮": ("LEAD_MAX_QUESTIONS", 3),
            "盯着最多轮数": ("WATCH_MAX_ROUNDS", 5),
            "盯着最多任务单数": ("WATCH_MAX_ITEMS", 20),
            "盯着最长分钟": ("WATCH_MAX_MINUTES", 120),
            "盯着查看间隔分钟": ("WATCH_PEEK_MINUTES", 5),
            "盯着每张单最多纠正次数": ("WATCH_MAX_CORRECTIONS", 3),
        }
        cfg = json.loads(self.board.cfg.read_text(encoding="utf-8"))
        for key, (attr, value) in expected.items():
            self.assertEqual((cfg.pop(key), getattr(self.s, attr)), (value, value))
        self.board.cfg.write_text(json.dumps(cfg), encoding="utf-8")
        fallback = self.board.import_server()
        for attr, value in expected.values():
            self.assertEqual(getattr(fallback, attr), value)


class DecisionPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = (test_lead.ROOT / "index.html").read_text(encoding="utf-8")

    def function_source(self, name):
        return self.page.split("function " + name + "(", 1)[1].split("\n}\n", 1)[0]

    def test_wait_bar_and_chat_share_stage_buttons(self):
        for name in ("renderHome", "renderChat"):
            with self.subTest(renderer=name):
                source = self.function_source(name)
                self.assertIn("decisionButtons(t)", source)
                self.assertIn("decisionActions(t,", source)
                self.assertNotIn("data-act=", source)
        stages = self.function_source("decisionButtons")
        self.assertIn("t.lead_stage === 'discuss') return {open: '去回答', discuss: true}", stages)
        self.assertIn("t.lead_stage === 'confirm') return {open: '看计划'}", stages)
        self.assertIn("t.lead_stage === 'limit') return {approve: '再给一份额度'}", stages)
        actions = self.function_source("decisionActions")
        self.assertRegex(actions, r"buttons\?\.approve \? `<button[^\n]+\n\s*<button[^\n]+data-act=\"reject\"")
        self.assertIn('data-open="${t.id}"', actions)

    def test_pending_discuss_moves_to_running_and_hides_stage_buttons(self):
        pending = self.function_source("awaitingLeadReply")
        self.assertIn("t.lead_stage === 'discuss' && t.talk_pending", pending)
        self.assertIn("awaitingLeadReply(t)) return null", self.function_source("decisionButtons"))
        cards = self.function_source("buildCards")
        self.assertIn("awaiting ? '进行中' : t.status", cards)
        self.assertIn("status === '等你定' || !!t.asked", cards)
        self.assertIn("else if (awaiting) meta = words('等主管')", cards)
        self.assertIn("awaitingLeadReply(t)", self.function_source("renderTaskHead"))
