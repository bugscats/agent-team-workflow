import sys as _sys
from pathlib import Path as _Path
_SCRIPTS_DIR = str(_Path(__file__).resolve().parent.parent / 'scripts')
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)

import hashlib
import json
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import unittest
from pathlib import Path
from unittest.mock import patch

import team_engine as engine


class TeamRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.config = dict(topic="采购培训读本", input="样本共十二条。",
                           members=["codex", "qoder", "writer", "verifier"],
                           reviewer="verifier", initiator_session="original")
        self.calls = []
        self.plan = [{"id": "A", "role": "核实数字", "deliverable": "说明样本",
                      "depends_on": []},
                     {"id": "B", "role": "整理表达", "deliverable": "说明措辞",
                      "depends_on": []},
                     {"id": "C", "role": "比较结论", "deliverable": "汇总两份答复",
                      "depends_on": ["A", "B"]}]
        self.verdicts = ["pass"]

    def client(self, member, prompt, *, directory, timeout, session, member_config):
        payload = json.loads(prompt.splitlines()[-1])
        stage = payload["stage"]
        self.calls.append((member, stage, payload, session, directory))
        if stage == "baseline":
            self.assertNotIn("candidate", payload)
            self.assertNotIn("discussions", payload)
            answer = {"assessment":"只知道样本数量。", "checks":["数量与推断须有所区分。"]}
        elif stage == "resolve":
            answer = {"verdict":"resolved","reason":"原作者收紧到样本数量，明确了覆盖未知。"}
        elif stage == "plan":
            answer = {"tasks": self.plan}
        elif stage == "revise_plan":
            answer = {"action": "keep", "reason": "现有任务拆分已覆盖输入材料。"}
        elif stage == "adjudicate":
            answer = {"verdict": "block", "reason": f"核心争议未解决：{payload['trigger_reason']}"}
        elif stage == "roundtable_nom":
            answer = {"missing_points": [], "conflicts": []}
        elif stage == "roundtable_debate":
            answer = {"position": "revise", "quote": payload["peer_draft"][:6], "patch": "补充对方边界条件。"}
        elif stage == "claim":
            wanted = dict(codex="A", qoder="B", writer="C")[member]
            ids = [t["id"] for t in payload["tasks"]]
            answer = {"choices": [wanted if wanted in ids else ids[0]],
                      "reason": "我可从样本核对该项。"}
        elif stage == "draft":
            answer = "样本共十二条，外推程度未知。" + member
        elif stage == "question":
            answer = {"quote": "样本共十二条", "question": "这十二条覆盖哪些情形？",
                      "impact": "缺少覆盖信息会限制外推。"}
        elif stage == "reply":
            answer = {"position": "revise", "basis": "输入只提供数量。",
                      "text": "样本共十二条，覆盖情况未知。"}
        elif stage == "synthesize":
            answer = "仅验证了十二条样本。第" + str(payload["round"]) + "轮。"
        elif stage == "seal":
            answer = {"publish": True, "sha256": payload["sha256"]}
        else:
            self.assertEqual(stage, "review")
            self.assertNotIn("discussions", payload)
            self.assertIn("assessment", payload["baseline"])
            self.assertEqual(hashlib.sha256(payload["candidate"].encode()).hexdigest(),
                             payload["sha256"])
            answer = {"verdict": self.verdicts.pop(0), "sha256": payload["sha256"],
                      "reason": "原始材料支持十二条样本。"}
            if answer["verdict"] != "pass":
                answer["finding"] = {"issue": "终稿没有说明样本统计日期。",
                                     "quote": "十二条样本", "change": "需要注明日期未知，限制引用范围。",
                                     "resolution_ticket": None}
        return {"text": answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False),
                "session": session or (member + directory.name), "transport": "test"}

    def run_it(self, client=None):
        (self.directory / "request.json").write_text(json.dumps(self.config))
        with patch.object(engine, "call", client or self.client):
            return engine.run_team(self.directory)

    def test_dependency_direct_challenge_review_repair_and_idempotency(self):
        self.verdicts = ["revise", "pass"]
        state = self.run_it()
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        calls = self.calls
        for i, (member, stage, data, session, directory) in enumerate(calls):
            if stage == "draft" and data["task"]["id"] == "C":
                self.assertEqual(len([c for c in calls[:i] if c[1] == "reply"]), 2)
            if stage == "question":
                self.assertNotEqual(member, data["to"])
            if stage == "reply":
                self.assertEqual(member, data["to"])
                self.assertNotEqual(member, data["from"])
                self.assertIn("?", data["question"].replace("？", "?"))
            if stage in ("plan", "synthesize", "seal"):
                self.assertEqual(session, "original")
            if member == "verifier":
                self.assertIn(stage, ("baseline", "review"))
        reviews = [c for c in calls if c[1] == "review"]
        self.assertEqual(len(reviews), 2)
        for _, _, payload, _, _ in reviews:
            for row in payload["review_dialogue"]:
                self.assertEqual([v["stage"] for v in row["dialogue"]], ["question", "reply", "resolve"])
                self.assertEqual(row["dialogue"][-1]["text"]["verdict"], "resolved")
                for item in row["dialogue"]:
                    self.assertIn(item["ticket"], {e["token"] for e in state["events"] if e["type"] == "accepted"})
            self.assertEqual({row["task"] for row in payload["review_dialogue"]}, {"A", "B", "C"})
        self.assertNotIn("review_dialogue", next(c[2] for c in calls if c[1] == "baseline"))
        self.assertEqual((self.directory / "report.md").read_text(), reviews[-1][2]["candidate"])
        before = list(calls)
        self.run_it()
        self.assertEqual(before, calls)

    def test_closed_question_cannot_restart_synthesis_without_new_evidence(self):
        self.plan = self.plan[:1]
        self.verdicts = ["revise", "pass"]
        def reviewer(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            answer = self.client(member, prompt, **kwargs)
            if payload["stage"] == "review":
                result = json.loads(answer["text"])
                if result["verdict"] == "revise":
                    result["finding"]["issue"] = "这十二条覆盖哪些情形？"
                    answer["text"] = json.dumps(result)
            return answer
        s = self.run_it(reviewer)
        self.assertEqual(s["phase"], "completed")
        self.assertEqual(s["review"]["round"], 1)
        self.assertNotIn("synthesize/2", s["jobs"])
        self.assertEqual(len(s["jobs"]["question/A"]["attempts"]), 1)

    def test_reopen_requires_real_receipt_and_both_sides_of_new_discrepancy(self):
        data = dict(topic="试点", input="最多十份", candidate="所有样本都达标", sha256="sig",
                    review_dialogue=[dict(task="A", dialogue=[
                        dict(stage="question", text={"question":"覆盖所有样本吗？"}),
                        dict(stage="resolve", ticket="resolved-A", text={"verdict":"resolved","reason":"只覆盖十份"})])])
        finding = dict(issue="覆盖所有样本吗？", quote="所有样本都达标", change="终稿把样本外推到全体",
                       prior_quote="只覆盖十份", resolution_ticket="resolved-A")
        def assess(f):
            return engine.accept("review", json.dumps(dict(verdict="revise", sha256="sig", reason="范围扩大", finding=f)), data)
        self.assertEqual(assess(finding)["finding"]["resolution_ticket"], "resolved-A")
        for f in (dict(finding, prior_quote="凭空的原答复"), dict(finding, resolution_ticket="other"),
                  dict(finding, quote="没有这句依据"), dict(finding, resolution_ticket=None)):
            with self.assertRaises(ValueError):
                assess(f)
        data["candidate"] = "只覆盖十份，未扩大适用范围"
        with self.assertRaises(ValueError):
            assess(dict(finding, quote="覆盖十份", change="请再找原作者确认"))
        with self.assertRaises(ValueError):
            engine.accept("review", '{"blocked":"请再问一次覆盖所有样本吗？"}', data)

    def test_parallel_drafts_and_late_drill_reassignment(self):
        self.plan = self.plan[:2]
        self.config["timeout_drill"] = {"task": "first", "timeout_seconds": .06,
                                        "delay_seconds": .12}
        overlap = threading.Barrier(2)
        def slow(member, prompt, **kwargs):
            data = json.loads(prompt.splitlines()[-1])
            if data["stage"] == "draft" and data["attempt"] == 1:
                overlap.wait(timeout=2)
            return self.client(member, prompt, **kwargs)

        state = self.run_it(slow)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        drafts = [c[0] for c in self.calls if c[1] == "draft" and c[2]["task"]["id"] == "A"]
        self.assertEqual(len(set(drafts)), 2)
        events = [json.loads(line) for line in (self.directory / "events.jsonl").read_text().splitlines()]
        for kind in ("delivery_held", "timeout", "reassigned", "stale_rejected"):
            self.assertIn(kind, [e["type"] for e in events])

    def test_reviewer_rejects_input_or_changed_session_blocks(self):
        self.verdicts = ["block"]
        state = self.run_it()
        self.assertEqual(state["phase"], "blocked")
        self.assertIn("阻塞", (self.directory / "report.md").read_text())

    def test_plan_cannot_switch_existing_initiator_session(self):
        def switched(member, prompt, **kwargs):
            return {**self.client(member, prompt, **kwargs), "session": "wrong"}
        state = self.run_it(switched)
        self.assertEqual(state["phase"], "blocked")
        self.assertTrue(all(c[1] in ("baseline", "plan") for c in self.calls))


    def test_late_hud_uncertain_receipt_preserves_id_and_never_resends(self):
        self.config.update(timeout_seconds=.08, member_config={"codex": {"transport": "hud"}})
        calls = []
        class DeliveryUncertain(RuntimeError):
            message_id = "m-123456789abc"

        def delayed(member, prompt, **kwargs):
            if member == "verifier":
                return self.client(member, prompt, **kwargs)
            calls.append(member)
            time.sleep(.083)
            raise DeliveryUncertain("实际投递，待确认")

        state = self.run_it(delayed)
        self.assertEqual(state["phase"], "blocked")
        self.assertEqual(calls, ["codex"])
        attempt, = state["jobs"]["plan"]["attempts"]
        self.assertEqual((attempt["state"], attempt["message_id"]), ("uncertain", DeliveryUncertain.message_id))

    def test_hud_submission_id_survives_missing_reply(self):
        self.config.update(timeout_seconds=.02, member_config={"codex": {"transport": "hud"}})
        finished = threading.Event()
        def waiting(member, prompt, **kwargs):
            if member == "verifier":
                return self.client(member, prompt, **kwargs)
            kwargs["member_config"]["_record_delivery"]("m-123456789abc")
            finished.wait(2)
            return {"text": "过期", "transport": "hud", "session": "original"}
        try:
            state = self.run_it(waiting)
            attempt, = state["jobs"]["plan"]["attempts"]
            self.assertEqual((attempt["state"], attempt["message_id"]), ("uncertain", "m-123456789abc"))
        finally:
            finished.set()
            time.sleep(.03)

    def test_start_placeholder_offline_member_and_irrelevant_questions(self):
        (self.directory / "status.json").write_text('{"phase":"submitted"}')
        def partial(member, prompt, **kwargs):
            stage = json.loads(prompt.splitlines()[-1])["stage"]
            if stage == "claim" and member == "writer":
                raise RuntimeError("offline")
            answer = self.client(member, prompt, **kwargs)
            if stage == "question":
                answer["text"] = json.dumps(dict(verdict="clear", quote="样本共十二条",
                                                  reason="原材料只给出十二条，原稿也已说明样本边界。"))
            return answer
        state = self.run_it(partial)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertTrue(state["jobs"]["claim/writer"]["skipped"])
        self.assertFalse(any(c[1] == "reply" for c in self.calls))
        self.assertEqual(self.calls[-1][1:2], ("seal",))

    def test_untrusted_extra_challenge_fields_and_attribution(self):
        def spoof(member, prompt, **kwargs):
            answer = self.client(member, prompt, **kwargs)
            if json.loads(prompt.splitlines()[-1])["stage"] == "question":
                obj = json.loads(answer["text"])
                obj.update(stage="seal", to="intruder", task=False, member="fake",
                           **{"from":"intruder", "from_session":"fake", "to_session":"fake"})
                answer["text"] = json.dumps(obj)
            elif json.loads(prompt.splitlines()[-1])["stage"] == "review":
                obj = json.loads(answer["text"])
                obj.update(member="rogue", round=15)
                answer["text"] = json.dumps(obj)
            return answer
        state = self.run_it(spoof)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        for m, stage, data, session, _ in self.calls:
            if stage == "reply":
                tid = data["task"]["id"]
                sender = state["jobs"]["question/" + tid]["result"]
                recipient = state["jobs"]["draft/" + tid]["result"]
                event = next(e for e in state["events"] if e["type"] == "accepted" and e["job"] == "reply/" + tid)
                self.assertEqual((event["sender"], event["session"], event["to"], event["to_session"]),
                                 (recipient["member"], recipient["session"], sender["member"], sender["session"]))
                self.assertEqual((data["from"], data["from_session"]), (sender["member"], sender["session"]))
                self.assertEqual((data["to"], session), (m, recipient["session"]))

    def test_receipt_recovery_and_single_worker_lock(self):
        gate, started = threading.Event(), threading.Event()
        def wait_on_plan(member, prompt, **kwargs):
            if json.loads(prompt.splitlines()[-1])["stage"] == "plan":
                started.set()
                gate.wait(3)
            return self.client(member, prompt, **kwargs)

        self.plan = self.plan[:2]
        (self.directory / "request.json").write_text(json.dumps(self.config))
        with patch.object(engine, "call", wait_on_plan), ThreadPoolExecutor(1) as pool:
            active = pool.submit(engine.run_team, self.directory)
            self.assertTrue(started.wait(2))
            snapshot = engine.run_team(self.directory)
            self.assertEqual(snapshot["phase"], "running")
            gate.set()
            self.assertEqual(active.result(timeout=6)["phase"], "completed")
        self.assertEqual(len([c for c in self.calls if c[1] == "plan"]), 1)
        # Replay the durable snapshot taken while the plan was running, with its receipt already
        # on disk. Interrupted work must adopt that receipt without duplicating the native call.
        for path in (self.directory / "receipts").glob("*.json"):
            if path.stem not in {snapshot["jobs"][key]["attempts"][0]["token"] for key in ("baseline", "plan")}:
                path.unlink()
        (self.directory / "status.json").write_text(json.dumps(snapshot))
        self.verdicts = ["pass"]
        restored = self.run_it()
        self.assertEqual(restored["phase"], "completed", restored.get("reason"))
        self.assertEqual(len([c for c in self.calls if c[1] == "plan"]), 1)

    def test_reviewer_wrong_hash_or_wrong_final_signature_blocks(self):
        self.plan = self.plan[:1]
        def wrong(member, prompt, **kwargs):
            data = json.loads(prompt.splitlines()[-1])
            answer = self.client(member, prompt, **kwargs)
            if data["stage"] == "seal":
                answer["text"] = '{"publish":true,"sha256":"unreviewed"}'
            return answer
        state = self.run_it(wrong)
        self.assertEqual(state["phase"], "blocked")
        self.assertNotIn("seal", state)
        self.assertTrue((self.directory / "report.md").read_text().startswith("# 任务阻塞"))


    def test_two_members_reviewer_questions_without_authoring(self):
        self.config["members"] = ["codex", "verifier"]
        self.plan = self.plan[:1]
        result = self.run_it()
        self.assertEqual(result["phase"], "completed", result.get("reason"))
        verifier_stages = [c[1] for c in self.calls if c[0] == "verifier"]
        self.assertEqual(verifier_stages, ["baseline", "question", "resolve", "review"])
        self.assertEqual(result["jobs"]["reply/A"]["result"]["member"], "codex")
        self.assertEqual(result["jobs"]["seal"]["result"]["session"], "original")

    def test_two_member_drill_cannot_reassign_to_reviewer(self):
        self.config.update(members=["codex", "verifier"],
                           timeout_drill={"task":"first", "timeout_seconds":.02, "delay_seconds":.1})
        self.plan = self.plan[:1]
        result = self.run_it()
        self.assertEqual(result["phase"], "blocked")
        attempt, = result["jobs"]["draft/A"]["attempts"]
        self.assertEqual((attempt["state"], attempt["member"]), ("timeout", "codex"))
        self.assertFalse(any(c[0] == "verifier" and c[1] != "baseline" for c in self.calls))


    def test_original_challenger_can_follow_up_and_then_close(self):
        self.plan = self.plan[:1]
        def followup(member, prompt, **kwargs):
            result = self.client(member, prompt, **kwargs)
            data = json.loads(prompt.splitlines()[-1])
            if data["stage"] == "resolve" and data["turn"] == 1:
                result["text"] = json.dumps(dict(verdict="followup", quote="覆盖情况未知",
                                                  question="应排除哪项数值比较？", impact="决定是否删除比值。"))
            return result
        state = self.run_it(followup)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        jobs = state["jobs"]
        asker = jobs["question/A"]["result"]
        author = jobs["draft/A"]["result"]
        for turn in (1, 2):
            resolution = jobs[f"resolve/A/{turn}"]["result"]
            self.assertEqual((resolution["member"], resolution["session"]), (asker["member"], asker["session"]))
        self.assertEqual(jobs["reply/A/2"]["result"]["session"], author["session"])
        self.assertEqual(jobs["review/1"]["result"]["session"], jobs["baseline"]["result"]["session"])

    def test_repeated_followup_blocks_instead_of_looping(self):
        self.plan = self.plan[:1]
        def repeat(member, prompt, **kwargs):
            result = self.client(member, prompt, **kwargs)
            data = json.loads(prompt.splitlines()[-1])
            if data["stage"] == "resolve":
                result["text"] = json.dumps(dict(verdict="followup", quote="覆盖情况未知",
                                                  question=data["asked"][0], impact="再问一次。"))
            return result
        state = self.run_it(repeat)
        self.assertEqual(state["phase"], "blocked")
        self.assertIn("重复追问", state["reason"])
        self.assertNotIn("reply/A/2", state["jobs"])


    def test_request_can_require_an_original_author_answer(self):
        self.plan = self.plan[:1]
        self.config.update(members=["codex", "verifier"], ask_authors="请说明为何不能外推。")
        def initially_skips(member, prompt, **kwargs):
            result = self.client(member, prompt, **kwargs)
            data = json.loads(prompt.splitlines()[-1])
            if data["stage"] == "question":
                self.assertEqual(data["ask_authors"], "请说明为何不能外推。")
                if data["attempt"] == 1:
                    result["text"] = json.dumps(dict(verdict="clear", quote="样本共十二条", reason="符合样本。"))
            elif data["stage"] == "reply":
                self.assertEqual(data["ask_authors"], self.config["ask_authors"])
                self.assertNotEqual(data["question"], data["ask_authors"])
                if data["attempt"] == 2:
                    obj = json.loads(result["text"])
                    obj["answer_to_user"] = "仅有样本数，缺少抽样说明。"
                    result["text"] = json.dumps(obj)
            return result
        state = self.run_it(initially_skips)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual([a["state"] for a in state["jobs"]["question/A"]["attempts"]], ["invalid", "accepted"])
        reply = state["jobs"]["reply/A"]
        self.assertEqual([a["state"] for a in reply["attempts"]], ["invalid", "accepted"])
        self.assertEqual(reply["result"]["member"], "codex")
        self.assertEqual(reply["result"]["value"]["answer_to_user"], "仅有样本数，缺少抽样说明。")


    def test_invalid_first_plan_keeps_new_native_initiator_session(self):
        del self.config["initiator_session"]
        self.plan = self.plan[:1]
        def invalid_once(member, prompt, **kwargs):
            result = self.client(member, prompt, **kwargs)
            data = json.loads(prompt.splitlines()[-1])
            if data["stage"] == "plan" and data["attempt"] == 1:
                result["text"] = '{"tasks":[]}'
            return result
        state = self.run_it(invalid_once)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        plans = [c for c in self.calls if c[1] == "plan"]
        self.assertIsNone(plans[0][3])
        self.assertEqual(plans[1][3], state["seal"]["session"])


    def test_uncertain_hud_packet_quarantines_same_target_for_other_jobs_after_restart(self):
        target = "remote:dedicated"
        self.config["member_config"] = {m: {"transport":"hud", "target":target} for m in ("qoder", "writer")}
        engine.validate(self.config)
        state = dict(phase="running", events=[], jobs={})
        team = engine.Team(self.directory, self.config, state)
        class DeliveryUncertain(RuntimeError):
            message_id = "m-001122334455"
        def ambiguous(*args, **kwargs):
            raise DeliveryUncertain("已送出，状态仍未知")
        with patch.object(engine, "call", ambiguous):
            team.submit("old", "claim", ["qoder"], {"tasks":self.plan}, fixed=True)
            receipt = team.receipts / (team.jobs["old"]["attempts"][0]["token"] + ".json")
            for _ in range(200):
                if receipt.is_file():
                    break
                time.sleep(.005)
            self.assertTrue(receipt.is_file())
            team.process()
        restored = engine.Team(self.directory, self.config,
                               json.loads((self.directory / "status.json").read_text()))
        restored.process()
        self.assertTrue(receipt.exists())
        with self.assertRaisesRegex(engine.Blocked, "空闲|隔离"):
            restored.submit("cannot", "draft", ["writer"], {"task":self.plan[0]})
        self.assertFalse(restored.jobs["cannot"]["attempts"])
        done = threading.Event()
        def safe_fallback(member, prompt, **kwargs):
            done.set()
            return {"text":"替代席提交的正文", "session":member, "transport":"test"}
        with patch.object(engine, "call", safe_fallback):
            restored.submit("free", "draft", ["qoder", "writer", "codex"], {"task":self.plan[0]})
            self.assertTrue(done.wait(1))
            attempt = restored.jobs["free"]["attempts"][0]
            self.assertEqual(attempt["member"], "codex")
            for _ in range(200):
                if (restored.receipts / (attempt["token"] + ".json")).exists():
                    break
                time.sleep(.005)


    def test_restart_observes_original_hud_message_and_never_sends_again(self):
        self.config["member_config"] = {"qoder":{"transport":"hud", "target":"qoder:reader"}}
        engine.validate(self.config)
        state = dict(phase="running", events=[], jobs={})
        original = engine.Team(self.directory, self.config, state)
        # Capture the real dispatch checkpoint before the opaque native client returns.
        with patch.object(original, "start_call"):
            original.submit("draft/B", "draft", ["qoder"], {"task":self.plan[1]})
        attempt = original.jobs["draft/B"]["attempts"][0]
        ticket, mid = attempt["token"], "m-013579abcdef"
        (original.receipts / (ticket + ".sent.json")).write_text(json.dumps({"message_id":mid}))
        restored = engine.Team(self.directory, self.config,
                               json.loads((self.directory / "status.json").read_text()))
        with patch.object(engine, "call") as resend, patch.object(engine, "recover_hud",
                return_value=dict(text="从同一消息取回的有效原稿。", transport="hud",
                                  session="qoder:reader", message_id=mid)) as observer:
            for _ in range(100):
                restored.process()
                if restored.result("draft/B"):
                    break
                time.sleep(.005)
            resend.assert_not_called()
            self.assertEqual(observer.call_count, 1)
            self.assertEqual(observer.call_args.kwargs["target"], "qoder:reader")
            self.assertEqual(observer.call_args.kwargs["message_id"], mid)
            self.assertEqual(restored.result("draft/B")["token"], ticket)
            self.assertEqual(restored.result("draft/B")["message_id"], mid)
            self.assertEqual(len(restored.jobs["draft/B"]["attempts"]), 1)

    def test_failed_recovered_hud_observation_keeps_original_ticket_quarantined(self):
        self.config["member_config"] = {"qoder":{"transport":"hud", "target":"qoder:reader"}}
        engine.validate(self.config)
        state = dict(phase="running", events=[], jobs={})
        original = engine.Team(self.directory, self.config, state)
        with patch.object(original, "start_call"):
            original.submit("old", "draft", ["qoder"], {"task":self.plan[1]}, fixed=True)
        attempt = original.jobs["old"]["attempts"][0]
        token = attempt["token"]
        (original.receipts / (token + ".sent.json")).write_text('{"message_id":"m-001122334455"}')
        restored = engine.Team(self.directory, self.config,
                               json.loads((self.directory / "status.json").read_text()))
        with patch.object(engine, "call") as resend, patch.object(engine, "recover_hud", side_effect=TimeoutError):
            for _ in range(100):
                restored.process()
                if restored.jobs["old"]["attempts"][0]["state"] == "uncertain":
                    break
                time.sleep(.005)
            with self.assertRaises(engine.Blocked):
                restored.submit("old", "draft", ["qoder"], {"task": self.plan[1]}, fixed=True)
            resend.assert_not_called()
            before, = restored.jobs["old"]["attempts"]
            self.assertEqual((before["state"], before["message_id"]), ("uncertain", "m-001122334455"))

    def test_foreground_host_full_lifecycle_with_revise_and_seal(self):
        self.config.update(
            members=["antigravity", "codex", "qoder", "writer", "verifier"],
            initiator="antigravity",
            reviewer="verifier",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
        )
        self.config.pop("initiator_session", None)
        self.verdicts = ["revise", "pass"]

        # 1. Start pauses cleanly at plan without spawning background calls.
        state = self.run_it()
        self.assertEqual(state["phase"], "awaiting_host")
        self.assertEqual(state["awaiting"]["job"], "plan")
        self.assertEqual(state["awaiting"]["stage"], "plan")
        self.assertEqual(self.calls, [])
        turn = json.loads((self.directory / "host-turn.json").read_text(encoding="utf-8"))
        self.assertEqual(turn["stage"], "plan")
        self.assertEqual(turn["data"]["authors"], ["codex", "qoder", "writer"])

        # Idempotent while awaiting_host.
        events_before = len(state["events"])
        again = self.run_it()
        self.assertEqual(again["phase"], "awaiting_host")
        self.assertEqual(len(again["events"]), events_before)

        # 2. Submit plan -> background runs baseline + claim + draft + debate -> pauses at synthesize/1.
        after_plan = engine.submit_host_turn(self.directory, json.dumps({"tasks": self.plan}, ensure_ascii=False))
        self.assertEqual(after_plan["phase"], "running")
        self.assertFalse((self.directory / "host-turn.json").exists())
        self.assertEqual(after_plan["jobs"]["plan"]["result"]["transport"], "host")
        self.assertEqual(after_plan["jobs"]["plan"]["result"]["session"], "host:antigravity")

        state = self.run_it()
        self.assertEqual(state["phase"], "awaiting_host")
        self.assertEqual(state["awaiting"]["job"], "synthesize/1")
        self.assertEqual(state["awaiting"]["round"], 1)
        self.assertFalse(any(c[0] == "antigravity" for c in self.calls))
        turn = json.loads((self.directory / "host-turn.json").read_text(encoding="utf-8"))
        self.assertEqual(turn["stage"], "synthesize")
        self.assertEqual(turn["round"], 1)
        self.assertIsNone(turn["data"]["revision"])
        self.assertEqual({row["task"] for row in turn["data"]["discussions"]}, {"A", "B", "C"})

        # 3. Submit synthesize/1 -> reviewer returns revise -> pauses at synthesize/2.
        engine.submit_host_turn(self.directory, "仅验证了十二条样本。第1轮。")
        state = self.run_it()
        self.assertEqual(state["phase"], "awaiting_host")
        self.assertEqual(state["awaiting"]["job"], "synthesize/2")
        self.assertEqual(state["awaiting"]["round"], 2)
        turn = json.loads((self.directory / "host-turn.json").read_text(encoding="utf-8"))
        self.assertEqual(turn["data"]["revision"]["verdict"], "revise")
        self.assertIn("finding", turn["data"]["revision"])

        # 4. Submit synthesize/2 -> reviewer returns pass -> pauses at seal.
        final_body = "仅验证了十二条样本（统计日期未知）。第2轮。"
        engine.submit_host_turn(self.directory, final_body)
        state = self.run_it()
        self.assertEqual(state["phase"], "awaiting_host")
        self.assertEqual(state["awaiting"]["job"], "seal")
        expected_sha = engine.digest(final_body + "\n")
        self.assertEqual(state["awaiting"]["sha256"], expected_sha)
        turn = json.loads((self.directory / "host-turn.json").read_text(encoding="utf-8"))
        self.assertEqual(turn["data"]["sha256"], expected_sha)
        self.assertEqual(turn["data"]["review"]["verdict"], "pass")

        # 5. Submit seal -> completes directly with verified SHA-256 and report.md.
        done = engine.submit_host_turn(self.directory, json.dumps({"publish": True, "sha256": expected_sha}))
        self.assertEqual(done["phase"], "completed")
        self.assertEqual(done["seal"]["sha256"], expected_sha)
        self.assertEqual(done["review"]["sha256"], expected_sha)
        self.assertEqual(done["report_sha256"], expected_sha)
        self.assertEqual((self.directory / "report.md").read_text(encoding="utf-8"), final_body + "\n")

        # 6. Idempotent after completion.
        calls_before = list(self.calls)
        self.assertEqual(self.run_it()["phase"], "completed")
        self.assertEqual(self.calls, calls_before)

    def test_foreground_host_rejects_invalid_plan_wrong_seal_hash_and_wrong_phase(self):
        self.config.update(
            members=["antigravity", "codex", "qoder", "verifier"],
            initiator="antigravity",
            reviewer="verifier",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
        )
        self.config.pop("initiator_session", None)
        self.plan = self.plan[:1]

        # Paused at plan.
        state = self.run_it()
        self.assertEqual(state["phase"], "awaiting_host")
        with self.assertRaises(ValueError):
            engine.submit_host_turn(self.directory, "not-valid-json")
        with self.assertRaises(ValueError):
            engine.submit_host_turn(self.directory, '{"tasks":[]}')
        # Still cleanly awaiting_host(plan).
        still = json.loads((self.directory / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(still["phase"], "awaiting_host")
        self.assertTrue((self.directory / "host-turn.json").is_file())

        # Valid plan -> now phase is running, submitting again must fail.
        engine.submit_host_turn(self.directory, json.dumps({"tasks": self.plan}, ensure_ascii=False))
        with self.assertRaisesRegex(ValueError, "awaiting_host"):
            engine.submit_host_turn(self.directory, '{"tasks":[]}')

        # Advance to synthesize/1 -> submit -> advance to seal.
        self.assertEqual(self.run_it()["awaiting"]["job"], "synthesize/1")
        engine.submit_host_turn(self.directory, "仅验证了十二条样本。")
        seal_state = self.run_it()
        self.assertEqual(seal_state["awaiting"]["job"], "seal")

        # Wrong SHA-256 on seal must be rejected without corrupting state.
        with self.assertRaisesRegex(ValueError, "散列"):
            engine.submit_host_turn(self.directory, '{"publish":true,"sha256":"0000bad"}')
        still_seal = json.loads((self.directory / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(still_seal["phase"], "awaiting_host")

        # Mismatched review.sha256 on disk must fail before mutating state or deleting host-turn.json.
        saved_review_sha = still_seal["review"]["sha256"]
        still_seal["review"]["sha256"] = "tampered"
        (self.directory / "status.json").write_text(json.dumps(still_seal, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "复核通过的终稿不一致"):
            engine.submit_host_turn(
                self.directory,
                json.dumps({"publish": True, "sha256": seal_state["awaiting"]["sha256"]}),
            )
        after_mismatch = json.loads((self.directory / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(after_mismatch["phase"], "awaiting_host")
        self.assertNotIn("result", after_mismatch["jobs"]["seal"])
        self.assertTrue((self.directory / "host-turn.json").is_file())
        after_mismatch["review"]["sha256"] = saved_review_sha
        (self.directory / "status.json").write_text(json.dumps(after_mismatch, ensure_ascii=False), encoding="utf-8")

        # Correct SHA-256 completes cleanly.
        done = engine.submit_host_turn(
            self.directory,
            json.dumps({"publish": True, "sha256": seal_state["awaiting"]["sha256"]}),
        )
        self.assertEqual(done["phase"], "completed")

    def test_foreground_host_seed_plan_skips_initial_pause(self):
        self.config.update(
            members=["antigravity", "codex", "qoder", "verifier"],
            initiator="antigravity",
            reviewer="verifier",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
        )
        self.config.pop("initiator_session", None)
        self.plan = self.plan[:1]
        (self.directory / "request.json").write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        seeded = engine.seed_host_plan(self.directory, self.config, json.dumps({"tasks": self.plan}, ensure_ascii=False))
        self.assertEqual(seeded["phase"], "running")
        self.assertEqual(seeded["jobs"]["plan"]["result"]["transport"], "host")
        with patch.object(engine, "call", self.client):
            state = engine.run_team(self.directory)
        self.assertEqual(state["phase"], "awaiting_host")
        self.assertEqual(state["awaiting"]["job"], "synthesize/1")

    def test_p0_claim_plan_feedback_normalization_and_validation(self):
        data = {"tasks": self.plan[:2]}
        for noop in (None, "", "   ", "无实质异议", "无异议。", "无", "none", [], {"issue": "无实质异议"}):
            val = engine.accept("claim", json.dumps({"choices": ["A"], "reason": "擅长核实", "plan_feedback": noop}), data)
            self.assertNotIn("plan_feedback", val)
        val_str = engine.accept("claim", json.dumps({"choices": ["A"], "reason": "擅长核实",
                                                     "plan_feedback": "T2缺少样本时间范围"}), data)
        self.assertEqual(val_str["plan_feedback"], "T2缺少样本时间范围")
        val_dict = engine.accept("claim", json.dumps({"choices": ["A"], "reason": "擅长核实",
                                                      "plan_feedback": {"task": "B", "issue": "缺边界", "basis": "输入第1句"}}), data)
        self.assertEqual(val_dict["plan_feedback"]["task"], "B")
        with self.assertRaises(ValueError):
            engine.accept("claim", json.dumps({"choices": ["A"], "reason": "擅长核实",
                                               "plan_feedback": ["问题1", "问题2"]}), data)

    def test_p0_question_clear_checked_items_and_synthesize_prompt(self):
        data = {"draft": "样本共十二条，外推程度未知。"}
        val = engine.accept("question", json.dumps({
            "verdict": "clear",
            "quote": "样本共十二条",
            "reason": "已核对样本数量与边界限制，均与输入一致。",
            "checked": ["样本数量为12条", "未做无依据外推"],
        }), data)
        self.assertEqual(val["verdict"], "clear")
        self.assertEqual(val["checked"], ["样本数量为12条", "未做无依据外推"])
        with self.assertRaises(ValueError):
            engine.accept("question", json.dumps({
                "verdict": "clear", "quote": "样本共十二条", "reason": "ok", "checked": [""]
            }), data)
        self.assertIn("open_disagreements", engine.GUIDE["synthesize"])
        self.assertIn("适用条件", engine.GUIDE["synthesize"])

    def test_p1_revise_plan_zero_extra_calls_when_noop_feedback(self):
        self.plan = self.plan[:2]
        def noop_claim(member, prompt, **kwargs):
            res = self.client(member, prompt, **kwargs)
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "claim":
                obj = json.loads(res["text"])
                obj["plan_feedback"] = "无实质异议" if member == "codex" else None
                res["text"] = json.dumps(obj, ensure_ascii=False)
            return res
        state = self.run_it(noop_claim)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertNotIn("revise_plan", state["jobs"])
        self.assertFalse(any(c[1] == "revise_plan" for c in self.calls))

    def test_p1_revise_plan_single_revision_cli_mode(self):
        self.plan = self.plan[:2]
        revised_tasks = [
            {"id": "A", "role": "核实数字", "deliverable": "说明样本与口径", "depends_on": []},
            {"id": "B", "role": "整理表达", "deliverable": "说明措辞", "depends_on": []},
            {"id": "D", "role": "补充风险", "deliverable": "列出限制条件", "depends_on": ["A"]},
        ]
        def with_feedback(member, prompt, **kwargs):
            res = self.client(member, prompt, **kwargs)
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "revise_plan":
                res["text"] = json.dumps({"action": "revise", "reason": "采纳样本口径与风险补充反馈",
                                          "tasks": revised_tasks}, ensure_ascii=False)
            elif payload["stage"] == "claim" and member == "qoder":
                obj = json.loads(res["text"])
                obj["plan_feedback"] = "A任务缺少风险与口径边界，依据输入仅12条样本"
                res["text"] = json.dumps(obj, ensure_ascii=False)
            return res
        state = self.run_it(with_feedback)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual(len([c for c in self.calls if c[1] == "revise_plan"]), 1)
        self.assertIn("draft/D", state["jobs"])
        self.assertEqual(state["jobs"]["revise_plan"]["result"]["value"]["action"], "revise")
        synth_payload = next(c[2] for c in self.calls if c[1] == "synthesize")
        self.assertEqual(synth_payload["plan_revision"]["action"], "revise")

    def test_p1_revise_plan_and_adjudicate_in_host_initiator_mode(self):
        self.config.update(
            members=["antigravity", "codex", "qoder", "verifier"],
            initiator="antigravity",
            reviewer="verifier",
            host_initiator=True,
            enable_roundtable=False,
            member_config={"antigravity": {"transport": "host"}},
        )
        self.config.pop("initiator_session", None)
        self.plan = self.plan[:1]

        def host_peers(member, prompt, **kwargs):
            res = self.client(member, prompt, **kwargs)
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "claim" and member == "codex":
                obj = json.loads(res["text"])
                obj["plan_feedback"] = "建议在A任务明确样本适用前提"
                res["text"] = json.dumps(obj, ensure_ascii=False)
            elif payload["stage"] == "resolve":
                res["text"] = json.dumps({"verdict": "block", "reason": "前提条件尚未写明"}, ensure_ascii=False)
            return res

        # 1. Pause at plan
        s1 = self.run_it(host_peers)
        self.assertEqual(s1["awaiting"]["job"], "plan")
        engine.submit_host_turn(self.directory, json.dumps({"tasks": self.plan}, ensure_ascii=False))

        # 2. Pause at revise_plan (host_initiator)
        s2 = self.run_it(host_peers)
        self.assertEqual(s2["phase"], "awaiting_host")
        self.assertEqual(s2["awaiting"]["job"], "revise_plan")
        turn = json.loads((self.directory / "host-turn.json").read_text(encoding="utf-8"))
        self.assertEqual(turn["expected_format"], "json")
        self.assertEqual(len(turn["data"]["feedback"]), 1)
        engine.submit_host_turn(self.directory, json.dumps({"action": "keep", "reason": "原任务范围已足够"}, ensure_ascii=False))

        # 3. Draft -> question -> reply -> resolve(block) -> pause at adjudicate/A
        s3 = self.run_it(host_peers)
        self.assertEqual(s3["phase"], "awaiting_host")
        self.assertEqual(s3["awaiting"]["job"], "adjudicate/A")
        self.assertEqual(s3["awaiting"]["stage"], "adjudicate")
        adj_turn = json.loads((self.directory / "host-turn.json").read_text(encoding="utf-8"))
        self.assertEqual(adj_turn["data"]["trigger"], "resolve_block")
        # conditional_pass without conditions must fail validation
        with self.assertRaises(ValueError):
            engine.submit_host_turn(self.directory, json.dumps({"verdict": "conditional_pass", "reason": "限定前提"}))
        engine.submit_host_turn(self.directory, json.dumps({
            "verdict": "conditional_pass",
            "reason": "可写成带前提的条件结论，不推翻首选方案。",
            "conditions": "仅适用于已知12条样本范围，不外推。",
        }, ensure_ascii=False))

        # 4. Advances to synthesize/1 with adjudications attached
        s4 = self.run_it(host_peers)
        self.assertEqual(s4["awaiting"]["job"], "synthesize/1")
        synth_turn = json.loads((self.directory / "host-turn.json").read_text(encoding="utf-8"))
        self.assertEqual(synth_turn["data"]["adjudications"][0]["verdict"], "conditional_pass")
        self.assertIn("12条样本", synth_turn["data"]["adjudications"][0]["conditions"])

    def test_p1_adjudicate_noncore_pass_vs_core_block_and_block_categories(self):
        # Case A: 3-turn unresolved dispute -> adjudicate noncore_pass -> completes
        self.plan = self.plan[:1]
        distinct_questions = {
            1: "标题里的专业术语是否需要加注英文原词？",
            2: "示例段落的先后顺序可否按时间倒排？",
            3: "结尾提示是否改用列表而非短句呈现？",
        }
        def three_turns_noncore(member, prompt, **kwargs):
            res = self.client(member, prompt, **kwargs)
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "resolve":
                turn = payload["turn"]
                res["text"] = json.dumps({"verdict": "followup", "quote": "覆盖情况未知",
                                          "question": distinct_questions[turn], "impact": "局部表述微调"},
                                         ensure_ascii=False)
            elif payload["stage"] == "adjudicate":
                self.assertEqual(payload["trigger"], "max_turns")
                res["text"] = json.dumps({"verdict": "noncore_pass", "reason": "仅局部措辞分歧，不影响首选方案与验收标准。"},
                                         ensure_ascii=False)
            return res
        done = self.run_it(three_turns_noncore)
        self.assertEqual(done["phase"], "completed", done.get("reason"))
        self.assertEqual(done["jobs"]["adjudicate/A"]["result"]["value"]["verdict"], "noncore_pass")

        # Case B: dispute block category on adjudicate block
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        self.directory = Path(tmp2.name)
        self.calls = []
        self.verdicts = ["pass"]
        def core_block(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "resolve":
                return {"text": json.dumps({"verdict": "block", "reason": "关键前提不成立"}, ensure_ascii=False),
                        "session": kwargs["session"], "transport": "test"}
            return self.client(member, prompt, **kwargs)
        blocked_dispute = self.run_it(core_block)
        self.assertEqual(blocked_dispute["phase"], "blocked")
        self.assertEqual(blocked_dispute["block_category"], "dispute")
        self.assertEqual(blocked_dispute["events"][-1]["block_category"], "dispute")

        # Case C: technical block category on fixed-seat error exhaustion
        tmp3 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp3.cleanup)
        self.directory = Path(tmp3.name)
        self.calls = []
        def tech_fail(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "baseline":
                raise RuntimeError("cli crashed")
            return self.client(member, prompt, **kwargs)
        blocked_tech = self.run_it(tech_fail)
        self.assertEqual(blocked_tech["phase"], "blocked")
        self.assertEqual(blocked_tech["block_category"], "technical")
        self.assertEqual(blocked_tech["events"][-1]["block_category"], "technical")

    def test_p1_roundtable_two_stage_blackboard_cap_and_open_disagreements(self):
        # 3 tasks (A, B, C) owned by 3 distinct authors (codex, qoder, writer)
        self.plan = [
            {"id": "A", "role": "方案甲", "deliverable": "提出方案A", "depends_on": []},
            {"id": "B", "role": "方案乙", "deliverable": "提出方案B", "depends_on": []},
            {"id": "C", "role": "方案丙", "deliverable": "提出方案C", "depends_on": []},
        ]
        def rt_client(member, prompt, **kwargs):
            res = self.client(member, prompt, **kwargs)
            payload = json.loads(prompt.splitlines()[-1])
            stage = payload["stage"]
            if stage == "draft":
                # Blind drafting: no other drafts in payload
                self.assertNotIn("blackboard", payload)
                tid = payload["task"]["id"]
                res["text"] = f"任务{tid}核心结论：建议采用路线{tid}，依据样本十二条。"
            elif stage == "question":
                res["text"] = json.dumps({"verdict": "clear", "quote": "依据样本十二条",
                                          "reason": "已核对样本数与本稿一致。", "checked": ["样本数一致"]},
                                         ensure_ascii=False)
            elif stage == "roundtable_nom":
                self.assertEqual(len(payload["blackboard"]), 3)
                # Nominate 3 distinct pairs + 1 duplicate reverse pair to test dedup & 2-pair cap
                if member == "codex":
                    nom = {
                        "missing_points": ["缺少迁移回滚说明"],
                        "conflicts": [
                            {"id": "X1", "task_a": "A", "task_b": "B", "summary": "路线A与路线B实施前提互斥"},
                            {"id": "X2", "task_a": "A", "task_b": "C", "summary": "路线A与路线C成本口径不同"},
                            {"id": "X3", "task_a": "B", "task_b": "C", "summary": "路线B与路线C周期冲突"},
                        ],
                    }
                elif member == "qoder":
                    nom = {
                        "missing_points": ["缺少迁移回滚说明"],
                        "conflicts": [
                            {"id": "Y1", "task_a": "B", "task_b": "A", "summary": "重复的B/A冲突"},
                        ],
                    }
                else:
                    nom = {"missing_points": [], "conflicts": []}
                res["text"] = json.dumps(nom, ensure_ascii=False)
            elif stage == "roundtable_debate":
                cid = payload["conflict_id"]
                # C1: both rebut -> unconverged open_disagreement (must NOT block)
                # C2: one revises -> converged with append-only patch
                if cid == "C1":
                    ans = {"position": "rebut", "quote": payload["peer_draft"][:8], "patch": "坚持己方前提"}
                else:
                    pos = "revise" if payload["own_task"] == "A" else "rebut"
                    ans = {"position": pos, "quote": payload["peer_draft"][:8], "patch": "补充成本口径对照"}
                res["text"] = json.dumps(ans, ensure_ascii=False)
            return res

        state = self.run_it(rt_client)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        debate_calls = [c for c in self.calls if c[1] == "roundtable_debate"]
        # Capped at 2 pairs => exactly 4 calls
        self.assertEqual(len(debate_calls), 4)
        self.assertEqual({c[2]["conflict_id"] for c in debate_calls}, {"C1", "C2"})
        # C1 unconverged + X3 overflow => 2 open_disagreements passed to synthesize
        self.assertEqual(len(state["roundtable"]["open_disagreements"]), 2)
        self.assertEqual(state["roundtable"]["missing_points"], ["缺少迁移回滚说明"])
        synth_payload = next(c[2] for c in self.calls if c[1] == "synthesize")
        self.assertEqual(len(synth_payload["open_disagreements"]), 2)
        # Completed DAG drafts remain untouched (append-only)
        self.assertIn("路线A", state["jobs"]["draft/A"]["result"]["value"])

    def test_r2_6fc351efa623_review_findings_and_claim_plan_feedback_schema(self):
        # GUIDE updates explicitly show finding/findings, revise_plan/roundtable, and flat plan_feedback rules.
        self.assertIn('"finding"', engine.GUIDE["review"])
        self.assertIn("findings", engine.GUIDE["review"])
        self.assertIn("revise_plan", engine.GUIDE["review"])
        self.assertIn("roundtable", engine.GUIDE["review"])
        self.assertIn("纯文本字符串", engine.GUIDE["claim"])

        # 6fc351efa623 review/1 payload with "findings" array (omitting singular "finding") is normalized & accepted.
        review_data = {
            "topic": "样本审查",
            "input": "样本共十二条。",
            "candidate": "终稿指出样本共十二条，但未写明时间跨度。",
            "sha256": "sig-1",
            "review_dialogue": [],
            "earlier_findings": [],
        }
        accepted_plural = engine.accept("review", json.dumps({
            "verdict": "revise",
            "sha256": "sig-1",
            "reason": "缺少时间跨度与边界",
            "findings": [
                {"issue": "未写明时间跨度", "quote": "未写明时间跨度", "change": "需限定样本时段", "resolution_ticket": None},
                {"issue": "样本数量引用", "quote": "样本共十二条", "change": "需保留十二条边界", "resolution_ticket": None},
            ],
        }, ensure_ascii=False), review_data)
        self.assertEqual(accepted_plural["finding"]["issue"], "未写明时间跨度")
        self.assertEqual(len(accepted_plural["findings"]), 2)

        # Every element in findings is validated; invalid second item raises SchemaError.
        with self.assertRaises(engine.SchemaError) as bad_item:
            engine.accept("review", json.dumps({
                "verdict": "revise",
                "sha256": "sig-1",
                "reason": "第二条引用不存在",
                "findings": [
                    {"issue": "未写明时间跨度", "quote": "未写明时间跨度", "change": "需限定样本时段", "resolution_ticket": None},
                    {"issue": "不存在的引用", "quote": "完全编造的原文", "change": "无效", "resolution_ticket": None},
                ],
            }, ensure_ascii=False), review_data)
        self.assertEqual(bad_item.exception.stage, "review")
        self.assertIn("findings[1].quote", bad_item.exception.invalid_fields)

        # Missing both finding and findings raises SchemaError with missing_keys=["finding"].
        with self.assertRaises(engine.SchemaError) as missing_f:
            engine.accept("review", json.dumps({
                "verdict": "revise",
                "sha256": "sig-1",
                "reason": "缺少 finding",
            }, ensure_ascii=False), review_data)
        self.assertEqual(missing_f.exception.stage, "review")
        self.assertEqual(missing_f.exception.missing_keys, ["finding"])
        self.assertIn("finding", missing_f.exception.expected_schema)

        # 6fc351efa623 claim/deepseek: list inside plan_feedback object raises SchemaError.
        with self.assertRaises(engine.SchemaError) as bad_claim:
            engine.accept("claim", json.dumps({
                "choices": ["A"],
                "reason": "胜任",
                "plan_feedback": {"affected_tasks": ["A", "B"], "issue": "缺少边界"},
            }, ensure_ascii=False), {"tasks": self.plan[:2]})
        self.assertEqual(bad_claim.exception.stage, "claim")
        self.assertIn("plan_feedback.affected_tasks", bad_claim.exception.invalid_fields)
        self.assertIn("choices", bad_claim.exception.expected_schema)

        # Valid extra keys on passing payloads must NOT be rejected.
        ok_extra = engine.accept("review", json.dumps({
            "verdict": "pass",
            "sha256": "sig-1",
            "reason": "核验通过",
            "extra_note": "保留字段",
        }, ensure_ascii=False), review_data)
        self.assertEqual(ok_extra["verdict"], "pass")

    def test_r2_targeted_json_format_repair_recovers_and_preserves_max_attempts(self):
        # Case A: max_attempts=1; review/1 missing finding triggers 1 same-seat repair and succeeds.
        self.plan = self.plan[:1]
        self.config["max_attempts"] = 1
        self.config["enable_roundtable"] = False
        repair_prompts = []

        def repair_review_once(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "review" and payload.get("round", 1) == 1:
                sess = kwargs.get("session") or "rev-sess-1"
                if not payload.get("format_repair"):
                    return {"text": json.dumps({"verdict": "revise", "sha256": payload["sha256"], "reason": "缺少日期"}),
                            "session": sess, "transport": "test"}
                repair_prompts.append((prompt, payload, kwargs.get("session")))
                return {"text": json.dumps({
                    "verdict": "pass",
                    "sha256": payload["sha256"],
                    "reason": "经核对后确认通过。",
                }, ensure_ascii=False), "session": sess, "transport": "test"}
            return self.client(member, prompt, **kwargs)

        state = self.run_it(repair_review_once)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual(len(repair_prompts), 1)
        _, rp_payload, rp_session = repair_prompts[0]
        self.assertTrue(rp_payload["format_repair"])
        self.assertEqual(rp_payload["missing_keys"], ["finding"])
        self.assertIn("expected_schema", rp_payload)
        self.assertIn("previous_output", rp_payload)
        self.assertEqual(rp_session, state["jobs"]["baseline"]["result"]["session"])
        for bulky in ("input", "candidate", "baseline", "review_dialogue", "earlier_findings", "roundtable", "revise_plan"):
            self.assertNotIn(bulky, rp_payload)
        rev_attempts = state["jobs"]["review/1"]["attempts"]
        self.assertEqual([a["state"] for a in rev_attempts], ["invalid", "accepted"])
        self.assertTrue(rev_attempts[1].get("is_format_repair"))
        self.assertTrue(state["jobs"]["review/1"].get("format_repair_used"))
        self.assertTrue(any(e["type"] == "dispatched" and e.get("format_repair") for e in state["events"]))

        # Case B: max_attempts=2; if repair attempt ALSO fails SchemaError, normal attempt #2 still runs!
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        self.directory = Path(tmp2.name)
        self.calls = []
        self.config["max_attempts"] = 2
        baseline_calls = {"n": 0}

        def fail_repair_then_normal_succeeds(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "baseline":
                baseline_calls["n"] += 1
                if baseline_calls["n"] == 1:
                    return {"text": "{bad-json", "session": "base-s1", "transport": "test"}
                if baseline_calls["n"] == 2:
                    self.assertTrue(payload.get("format_repair"))
                    self.assertEqual(kwargs.get("session"), "base-s1")
                    return {"text": json.dumps({"assessment": "missing checks"}), "session": "base-s1", "transport": "test"}
                self.assertFalse(payload.get("format_repair", False))
                return {"text": json.dumps({"assessment": "只知道样本数量。", "checks": ["区分数量与推断"]}),
                        "session": "base-s1", "transport": "test"}
            return self.client(member, prompt, **kwargs)

        state2 = self.run_it(fail_repair_then_normal_succeeds)
        self.assertEqual(state2["phase"], "completed", state2.get("reason"))
        base_attempts = state2["jobs"]["baseline"]["attempts"]
        self.assertEqual([a["state"] for a in base_attempts], ["invalid", "invalid", "accepted"])
        self.assertFalse(base_attempts[0].get("is_format_repair", False))
        self.assertTrue(base_attempts[1].get("is_format_repair"))
        self.assertFalse(base_attempts[2].get("is_format_repair", False))

    def test_r2_format_repair_exhaustion_and_non_schema_fallback(self):
        self.plan = self.plan[:1]
        self.config["max_attempts"] = 1
        self.config["enable_roundtable"] = False

        # A: SchemaError on attempt 1 + SchemaError on repair -> blocks technical (no 2nd repair).
        def always_bad_baseline(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "baseline":
                return {"text": json.dumps({"assessment": "only"}), "session": "b1", "transport": "test"}
            return self.client(member, prompt, **kwargs)

        s_block = self.run_it(always_bad_baseline)
        self.assertEqual(s_block["phase"], "blocked")
        self.assertEqual(s_block["block_category"], "technical")
        self.assertEqual(len(s_block["jobs"]["baseline"]["attempts"]), 2)

        # B: RuntimeError on attempt 1 (non-SchemaError) does NOT trigger format repair.
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        self.directory = Path(tmp2.name)
        self.calls = []
        self.config["max_attempts"] = 2

        def runtime_err_once(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "baseline" and payload["attempt"] == 1:
                raise RuntimeError("transport down")
            return self.client(member, prompt, **kwargs)

        s_err = self.run_it(runtime_err_once)
        self.assertEqual(s_err["phase"], "completed", s_err.get("reason"))
        b_attempts = s_err["jobs"]["baseline"]["attempts"]
        self.assertEqual([a["state"] for a in b_attempts], ["error", "accepted"])
        self.assertNotIn("schema_error", b_attempts[0])
        self.assertFalse(b_attempts[1].get("is_format_repair", False))

        # C: Repair hitting DeliveryUncertain immediately blocks without resending.
        tmp3 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp3.cleanup)
        self.directory = Path(tmp3.name)
        self.calls = []

        class DeliveryUncertain(RuntimeError):
            message_id = "m-uncertain-1"

        def repair_uncertain(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "baseline":
                if not payload.get("format_repair"):
                    return {"text": "{bad", "session": "b1", "transport": "test"}
                raise DeliveryUncertain("投递状态未知")
            return self.client(member, prompt, **kwargs)

        s_unc = self.run_it(repair_uncertain)
        self.assertEqual(s_unc["phase"], "blocked")
        self.assertEqual([a["state"] for a in s_unc["jobs"]["baseline"]["attempts"]], ["invalid", "uncertain"])

        # D: claim failure after repair with max_attempts=1 falls back to claim_skipped.
        tmp4 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp4.cleanup)
        self.directory = Path(tmp4.name)
        self.calls = []
        self.verdicts = ["pass"]
        self.config["max_attempts"] = 1

        def claim_bad_writer(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "claim" and member == "writer":
                return {"text": json.dumps({"choices": ["A"], "reason": "ok", "plan_feedback": {"k": [1]}}),
                        "session": "w1", "transport": "test"}
            return self.client(member, prompt, **kwargs)

        s_claim = self.run_it(claim_bad_writer)
        self.assertEqual(s_claim["phase"], "completed", s_claim.get("reason"))
        self.assertTrue(s_claim["jobs"]["claim/writer"].get("skipped"))
        self.assertEqual(len(s_claim["jobs"]["claim/writer"]["attempts"]), 2)

    def test_review_visibility_revise_plan_roundtable_and_ticket_citation(self):
        self.plan = self.plan[:2]
        self.verdicts = ["pass"]
        review_payloads = []

        def full_visibility_client(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            st = payload["stage"]
            if st == "claim" and member == "codex":
                ans = {"choices": ["A"], "reason": "擅长核对", "plan_feedback": "建议保留A与B并行"}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session_id(member, kwargs), "transport": "test"}
            if st == "revise_plan":
                ans = {"action": "keep", "reason": "经复核原并行计划已覆盖输入边界。"}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session_id(member, kwargs), "transport": "test"}
            if st == "draft":
                tid = payload["task"]["id"]
                return {"text": f"任务{tid}正文：样本共十二条。", "session": session_id(member, kwargs), "transport": "test"}
            if st == "question":
                ans = {"verdict": "clear", "quote": "样本共十二条", "reason": "与材料一致"}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session_id(member, kwargs), "transport": "test"}
            if st == "roundtable_nom":
                if member == "codex":
                    ans = {"missing_points": ["缺边界汇总"], "conflicts": [
                        {"id": "C1", "task_a": "A", "task_b": "B", "summary": "口径存在微小差异"}
                    ]}
                else:
                    ans = {"missing_points": [], "conflicts": []}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session_id(member, kwargs), "transport": "test"}
            if st == "roundtable_debate":
                ans = {"position": "revise", "quote": payload["peer_draft"][:6], "patch": "统一采用样本共十二条口径补丁。"}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session_id(member, kwargs), "transport": "test"}
            if st == "review":
                review_payloads.append(payload)
                if payload["round"] == 1:
                    rp_ticket = payload["revise_plan"]["ticket"]
                    rt_ticket = payload["roundtable"]["roundtable_debate"][0]["ticket"]
                    ans = {
                        "verdict": "revise",
                        "sha256": payload["sha256"],
                        "reason": "引用计划修订与圆桌补丁指出终稿仍未落地",
                        "findings": [
                            {
                                "issue": "计划修订理由未写入终稿",
                                "quote": "仅验证了十二条样本",
                                "change": "需补充并行假设范围",
                                "resolution_ticket": rp_ticket,
                                "prior_quote": "经复核原并行计划已覆盖输入边界。",
                            },
                            {
                                "issue": "圆桌补丁未在终稿体现",
                                "quote": "第1轮",
                                "change": "需显式写入口径统一补丁",
                                "resolution_ticket": rt_ticket,
                                "prior_quote": "统一采用样本共十二条口径补丁。",
                            },
                        ],
                    }
                    return {"text": json.dumps(ans, ensure_ascii=False), "session": session_id(member, kwargs), "transport": "test"}
                # Round 2 sees both earlier_findings from round 1's findings list!
                self.assertEqual(len(payload["earlier_findings"]), 2)
            return self.client(member, prompt, **kwargs)

        def session_id(member, kwargs):
            return kwargs.get("session") or f"{member}-vis"

        state = self.run_it(full_visibility_client)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual(len(review_payloads), 2)
        rp = review_payloads[0]
        self.assertNotIn("discussions", rp)
        self.assertIn("revise_plan", rp)
        self.assertEqual(rp["revise_plan"]["action"], "keep")
        self.assertIn("roundtable", rp)
        self.assertEqual(len(rp["roundtable"]["roundtable_nom"]), 3)
        self.assertEqual(len(rp["roundtable"]["roundtable_debate"]), 2)
        self.assertEqual(rp["roundtable"]["missing_points"], ["缺边界汇总"])
        # review_dialogue remains strictly task-level question/reply/resolve
        self.assertEqual({row["task"] for row in rp["review_dialogue"]}, {"A", "B"})

    def test_validate_mode_gate_budget_weights_and_split_compatibility(self):
        # 1. Existing minimal split config stays backward compatible & uncapped.
        split_cfg = {"topic": "兼容测试", "members": ["codex", "claude"]}
        ret = engine.validate(split_cfg)
        self.assertIs(ret, split_cfg)
        self.assertEqual(split_cfg["mode"], "split")
        self.assertNotIn("gate", split_cfg)
        self.assertNotIn("budget_calls", split_cfg)
        self.assertNotIn("wall_clock_seconds", split_cfg)
        self.assertNotIn("scoring_dims", split_cfg)
        self.assertNotIn("weights", split_cfg)

        # 2. deliberate & hybrid defaults
        for mode in ("deliberate", "hybrid"):
            cfg = {"topic": "架构决策", "members": ["codex", "deepseek", "qoder", "claude"], "mode": mode}
            out = engine.validate(cfg)
            self.assertEqual(out["mode"], mode)
            self.assertEqual(out["gate"], "one_way")
            self.assertEqual(out["budget_calls"], 14)
            self.assertEqual(out["wall_clock_seconds"], 720)
            self.assertIs(out["allow_unreviewed_two_way_pilot"], True)
            self.assertEqual(out["hard_constraints"], [])
            self.assertEqual(out["revisit_triggers"], [])
            self.assertEqual(len(out["scoring_dims"]), 4)
            self.assertAlmostEqual(sum(out["weights"].values()), 1.0)

        # 3. deliberate/hybrid require >= 2 authors
        with self.assertRaises(ValueError):
            engine.validate({"topic": "人数不足", "members": ["codex", "claude"], "mode": "deliberate"})

        # 4. scoring_dims (list[str] & list[dict]) + weights normalization
        w_cfg = {
            "topic": "权重归一化",
            "members": ["codex", "deepseek", "claude"],
            "mode": "deliberate",
            "gate": "two_way",
            "scoring_dims": ["成本", {"name": "风险", "description": "故障面"}],
            "weights": {"成本": 3, "风险": 1},
            "hard_constraints": ["不中断线上"],
            "revisit_triggers": ["错误率>1%"],
            "allow_unreviewed_two_way_pilot": False,
        }
        engine.validate(w_cfg)
        self.assertEqual(w_cfg["scoring_dims"], [
            {"name": "成本", "description": ""},
            {"name": "风险", "description": "故障面"},
        ])
        self.assertAlmostEqual(w_cfg["weights"]["成本"], 0.75)
        self.assertAlmostEqual(w_cfg["weights"]["风险"], 0.25)

        # Inline scoring_dims weights normalization
        inline_cfg = {
            "topic": "内联权重归一化",
            "members": ["codex", "deepseek", "claude"],
            "mode": "deliberate",
            "scoring_dims": [{"name": "成本", "weight": 3}, {"name": "风险", "weight": 1}],
        }
        engine.validate(inline_cfg)
        self.assertAlmostEqual(inline_cfg["weights"]["成本"], 0.75)
        self.assertAlmostEqual(inline_cfg["weights"]["风险"], 0.25)

        # 5. Reject invalid mode, gate, budget_calls, wall_clock_seconds, weights, hybrid_subtopics
        bad_cases = [
            {"mode": "invalid"},
            {"mode": "deliberate", "gate": "three_way"},
            {"budget_calls": 0},
            {"budget_calls": 101},
            {"budget_calls": True},
            {"budget_calls": 1.5},
            {"wall_clock_seconds": 0},
            {"wall_clock_seconds": True},
            {"wall_clock_seconds": 7201},
            {"allow_unreviewed_two_way_pilot": "yes"},
            {"mode": "split", "hybrid_subtopics": ["T1"]},
            {"mode": "deliberate", "scoring_dims": ["A", "A"]},
            {"mode": "deliberate", "scoring_dims": ["A", "B"], "weights": {"A": 1}},
            {"mode": "deliberate", "scoring_dims": ["A", "B"], "weights": {"A": True, "B": 1}},
            {"mode": "deliberate", "scoring_dims": ["A", "B"], "weights": {"A": 0, "B": 1}},
            {"mode": "deliberate", "scoring_dims": ["A", "B"], "weights": {"A": float("nan"), "B": 1}},
            {"mode": "deliberate", "scoring_dims": ["A", "B"], "weights": {"A": 1e308, "B": 1e308}},
            {"mode": "deliberate", "scoring_dims": [{"name": "A", "weight": 1e308}, {"name": "B", "weight": 1e308}]},
            {"timeout_seconds": int("9" * 310)},
            {"mode": "deliberate", "wall_clock_seconds": int("9" * 310)},
            {"mode": "deliberate", "scoring_dims": [{"name": "A", "weight": int("9" * 310)}, {"name": "B", "weight": 1}]},
            {"mode": "deliberate", "scoring_dims": ["A", "B"], "weights": {"A": int("9" * 310), "B": 1}},
        ]
        for patch_cfg in bad_cases:
            base = {"topic": "t", "members": ["codex", "deepseek", "claude"]}
            base.update(patch_cfg)
            with self.subTest(patch_cfg=patch_cfg), self.assertRaises(ValueError):
                engine.validate(base)

        # Huge JSON integers in request.json must cause run_team() to block cleanly rather than raise OverflowError.
        huge = int("9" * 310)
        for huge_patch in (
            {"timeout_seconds": huge},
            {"mode": "deliberate", "wall_clock_seconds": huge},
            {"mode": "deliberate", "scoring_dims": [{"name": "A", "weight": huge}, {"name": "B", "weight": 1}]},
            {"mode": "deliberate", "scoring_dims": ["A", "B"], "weights": {"A": huge, "B": 1}},
        ):
            tmp_h = tempfile.TemporaryDirectory()
            self.addCleanup(tmp_h.cleanup)
            d_h = Path(tmp_h.name)
            req = {"topic": "huge-int", "members": ["codex", "deepseek", "claude"]}
            req.update(huge_patch)
            (d_h / "request.json").write_text(json.dumps(req), encoding="utf-8")
            with self.subTest(huge_patch=huge_patch):
                blocked = engine.run_team(d_h)
                self.assertEqual(blocked["phase"], "blocked")
                self.assertEqual(blocked["block_category"], "technical")

    def test_global_budget_calls_counts_repairs_and_excludes_host_and_observer(self):
        # 1. budget_calls=3 counts baseline + plan + invalid/repair and raises BudgetExhausted on 4th dispatch.
        self.plan = self.plan[:1]
        self.config["budget_calls"] = 3
        self.config["enable_roundtable"] = False

        def baseline_repair_then_exhaust(member, prompt, **kwargs):
            payload = json.loads(prompt.splitlines()[-1])
            if payload["stage"] == "baseline" and payload["attempt"] == 1:
                return {"text": "{bad-json", "session": "b1", "transport": "test"}
            return self.client(member, prompt, **kwargs)

        state = self.run_it(baseline_repair_then_exhaust)
        self.assertEqual(state["phase"], "blocked")
        self.assertEqual(state["block_category"], "technical")
        self.assertEqual(state["budget"]["total_calls"], 3)
        self.assertEqual(state["budget"]["repair_calls"], 1)
        self.assertIn("全局调用预算上限", state["reason"])

        # 2. Host turns and recover_observer do NOT increment total_calls.
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        dir2 = Path(tmp2.name)
        host_cfg = {
            "topic": "宿主不计入调用",
            "members": ["antigravity", "codex", "qoder", "verifier"],
            "initiator": "antigravity",
            "reviewer": "verifier",
            "host_initiator": True,
            "budget_calls": 10,
            "member_config": {"antigravity": {"transport": "host"}},
        }
        (dir2 / "request.json").write_text(json.dumps(host_cfg, ensure_ascii=False), encoding="utf-8")
        seeded = engine.seed_host_plan(dir2, host_cfg, json.dumps({"tasks": self.plan}))
        self.assertEqual(seeded["budget"]["total_calls"], 0)
        t_host = engine.Team(dir2, host_cfg, seeded)
        self.assertEqual(t_host.remaining_call_budget(), 10)

        # recover_observer on HUD attempt does not increment total_calls.
        hud_cfg = {
            "topic": "observer",
            "members": ["codex", "qoder", "verifier"],
            "initiator": "codex",
            "reviewer": "verifier",
            "budget_calls": 5,
            "member_config": {"qoder": {"transport": "hud", "target": "qoder:1"}},
        }
        engine.validate(hud_cfg)
        t_obs = engine.Team(dir2, hud_cfg, {"phase": "running", "events": [], "jobs": {}})
        with patch.object(t_obs, "start_call"):
            t_obs.submit("draft/A", "draft", ["qoder"], {"task": self.plan[0]})
        self.assertEqual(t_obs.s["budget"]["total_calls"], 1)
        att = t_obs.jobs["draft/A"]["attempts"][0]
        att["message_id"] = "m-obs-1"
        with patch.object(t_obs, "start_call"):
            t_obs.recover_observer("draft/A", att, time.time())
        self.assertEqual(t_obs.s["budget"]["total_calls"], 1)

    def test_wall_clock_deadline_clamps_timeout_and_excludes_host_pauses(self):
        fake_now = [1000.0]
        self.plan = self.plan[:1]
        self.config.update(
            members=["antigravity", "codex", "qoder", "verifier"],
            initiator="antigravity",
            reviewer="verifier",
            host_initiator=True,
            enable_roundtable=False,
            wall_clock_seconds=20,
            timeout_seconds=120,
            member_config={"antigravity": {"transport": "host"}},
        )
        self.config.pop("initiator_session", None)
        observed_timeouts = []

        def fake_client(member, prompt, **kwargs):
            observed_timeouts.append(kwargs["timeout"])
            fake_now[0] += 2.0
            return self.client(member, prompt, **kwargs)

        with patch.object(engine.time, "time", side_effect=lambda: fake_now[0]):
            # 1. Start pauses at plan -> 0 active time.
            s1 = self.run_it(fake_client)
            self.assertEqual(s1["phase"], "awaiting_host")

            # Advance 500s while awaiting_host (must be excluded from wall_clock_seconds=20!).
            fake_now[0] += 500.0
            engine.submit_host_turn(self.directory, json.dumps({"tasks": self.plan}, ensure_ascii=False))

            # 2. Background calls advance active time and pause at synthesize/1.
            s2 = self.run_it(fake_client)
            self.assertEqual(s2["phase"], "awaiting_host")
            self.assertEqual(s2["awaiting"]["job"], "synthesize/1")
            self.assertGreaterEqual(s2["budget"]["paused_seconds"], 500.0)
            self.assertTrue(all(t <= 20.0 for t in observed_timeouts))

            # Advance another 500s during synthesize/1 host pause.
            fake_now[0] += 500.0
            engine.submit_host_turn(self.directory, "仅验证了十二条样本。")
            s3 = self.run_it(fake_client)
            self.assertEqual(s3["awaiting"]["job"], "seal")
            sha = s3["awaiting"]["sha256"]
            done = engine.submit_host_turn(self.directory, json.dumps({"publish": True, "sha256": sha}))
            self.assertEqual(done["phase"], "completed")
            self.assertGreaterEqual(done["budget"]["paused_seconds"], 1000.0)
            self.assertLess(done["budget"]["accumulated_active_seconds"], 20.0)

        # 3. When active time reaches wall_clock_seconds, next submit raises BudgetExhausted.
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        dir2 = Path(tmp2.name)
        cfg2 = {"topic": "超时", "members": ["codex", "qoder", "verifier"], "reviewer": "verifier",
                "wall_clock_seconds": 10, "timeout_seconds": 60}
        engine.validate(cfg2)
        t2 = [2000.0]
        with patch.object(engine.time, "time", side_effect=lambda: t2[0]):
            team = engine.Team(dir2, cfg2, {"phase": "running", "events": [], "jobs": {}})
            self.assertEqual(team.remaining_wall_clock(), 10.0)
            t2[0] = 2010.0
            self.assertEqual(team.remaining_wall_clock(), 0.0)
            with self.assertRaises(engine.BudgetExhausted):
                team.submit("baseline", "baseline", ["verifier"], {}, fixed=True)

    def test_m2_hooks_exposed_and_missing_deliberate_module_blocks_cleanly(self):
        cfg = {"topic": "M2钩子", "members": ["codex", "deepseek", "claude"], "mode": "deliberate"}
        engine.validate(cfg)
        team = engine.Team(self.directory, cfg, {"phase": "running", "events": [], "jobs": {}})
        self.assertEqual(team.leader, "codex")
        self.assertEqual(team.reviewer, "claude")
        self.assertFalse(team.host_mode)
        self.assertEqual(team.mode, "deliberate")
        self.assertEqual(team.gate, "one_way")
        self.assertEqual(team.remaining_call_budget(), 14)
        self.assertIsInstance(team.remaining_wall_clock(), float)
        team.emit("custom_probe", ok=True)
        self.assertEqual(team.s["events"][-1]["type"], "custom_probe")
        self.assertEqual(team.stage_guide("plan"), engine.GUIDE["plan"])
        self.assertEqual(team.accept_stage("baseline", '{"assessment":"ok","checks":["c"]}', {})["assessment"], "ok")

        class StubMod3:
            @staticmethod
            def accept_deliberate(stage, raw, data):
                return {"stage": stage, "has_cfg": False}

        class StubMod4:
            @staticmethod
            def accept_deliberate(stage, raw, data, cfg=None):
                return {"stage": stage, "has_cfg": cfg is not None}

        class StubMod4PosOnly:
            @staticmethod
            def accept_deliberate(stage, raw, data, cfg, /):
                return {"stage": stage, "has_cfg": cfg is not None, "pos_only": True}

        with patch.object(engine, "_deliberate_module", return_value=StubMod3):
            self.assertEqual(team.accept_stage("d_stage", "raw", {}), {"stage": "d_stage", "has_cfg": False})
        with patch.object(engine, "_deliberate_module", return_value=StubMod4):
            self.assertEqual(team.accept_stage("d_stage", "raw", {}), {"stage": "d_stage", "has_cfg": True})
        with patch.object(engine, "_deliberate_module", return_value=StubMod4PosOnly):
            self.assertEqual(
                team.accept_stage("d_stage", "raw", {}),
                {"stage": "d_stage", "has_cfg": True, "pos_only": True},
            )
        paused = team.pause_for_host("custom", "plan", {"authors": ["codex"]},
                                     instructions="自定义提示", expected_format="json")
        self.assertEqual(paused["phase"], "awaiting_host")
        turn = json.loads((self.directory / "host-turn.json").read_text(encoding="utf-8"))
        self.assertEqual(turn["instructions"], "自定义提示")
        self.assertEqual(turn["expected_format"], "json")

        # When team_deliberate is absent, deliberate and hybrid block cleanly with technical category.
        for mode in ("deliberate", "hybrid"):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            d = Path(tmp.name)
            run_cfg = {"topic": f"{mode}-missing", "members": ["codex", "deepseek", "claude"], "mode": mode}
            (d / "request.json").write_text(json.dumps(run_cfg, ensure_ascii=False), encoding="utf-8")
            with patch.object(engine, "_deliberate_module", return_value=None):
                state = engine.run_team(d)
            self.assertEqual(state["phase"], "blocked")
            self.assertEqual(state["block_category"], "technical")

    def test_team_clients_hud_fallback_clamps_remaining_timeout(self):
        import team_clients

        mono = [100.0]

        def slow_hud_fail(*args, **kwargs):
            mono[0] += 4.0
            raise team_clients.WorkflowError("HUD 不可达")

        with patch.object(team_clients.time, "monotonic", side_effect=lambda: mono[0]), \
                patch.object(team_clients, "_hud_call", side_effect=slow_hud_fail), \
                patch.object(team_clients, "_cli", return_value={"text": "ok", "session": None, "transport": "cli"}) as cli:
            res = team_clients.call(
                "claude", "请核对", directory=self.directory, timeout=10.0,
                member_config={"transport": "hud", "target": "c1", "fallback_cli": True},
            )
            self.assertEqual(res["text"], "ok")
            self.assertAlmostEqual(cli.call_args.args[3], 6.0)

        # If _hud_call consumed >= timeout, _cli is NOT called and timeout WorkflowError is raised.
        def exhausted_hud_fail(*args, **kwargs):
            mono[0] += 10.5
            raise team_clients.WorkflowError("HUD 超时")

        with patch.object(team_clients.time, "monotonic", side_effect=lambda: mono[0]), \
                patch.object(team_clients, "_hud_call", side_effect=exhausted_hud_fail), \
                patch.object(team_clients, "_cli") as cli:
            with self.assertRaisesRegex(team_clients.WorkflowError, "超时"):
                team_clients.call(
                    "claude", "请核对", directory=self.directory, timeout=10.0,
                    member_config={"transport": "hud", "target": "c1", "fallback_cli": True},
                )
            cli.assert_not_called()

    def test_deliberate_mode_routing_format_repair_and_seed_freeze_issue(self):
        import team_deliberate as delib

        host_cfg = {
            "topic": "V2 路由与修复测试",
            "input": "背景信息",
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
            "host_initiator": True,
            "mode": "deliberate",
            "gate": "one_way",
            "member_config": {"antigravity": {"transport": "host"}},
        }
        (self.directory / "request.json").write_text(json.dumps(host_cfg, ensure_ascii=False), encoding="utf-8")

        # 1. seed_host_plan rejects split plan JSON and accepts valid freeze_issue JSON.
        with self.assertRaises(engine.SchemaError):
            engine.seed_host_plan(self.directory, host_cfg, '{"tasks":[{"id":"T1","role":"r","deliverable":"d","depends_on":[]}]}')

        freeze_payload = {
            "decision_question": "V2 路由与修复测试",
            "hard_constraints": ["C1"],
            "scoring_dims": ["可行性与落地性"],
            "weights": {"可行性与落地性": 1.0},
            "gate": "one_way",
            "revisit_triggers": ["R1"],
        }
        seeded = engine.seed_host_plan(self.directory, host_cfg, json.dumps(freeze_payload, ensure_ascii=False))
        self.assertIn("freeze_issue", seeded["jobs"])
        self.assertEqual(seeded["jobs"]["freeze_issue"]["stage"], "freeze_issue")

        # 2. expected_schema_for delegates deliberate review/seal/synthesize; R2 repair works on deliberate synthesize.
        rev_schema = engine.expected_schema_for("review", {"mode": "deliberate", "sha256": "abc"})
        self.assertIn("gate_b", rev_schema)
        synth_schema = engine.expected_schema_for("synthesize", {"mode": "deliberate"})
        self.assertIn("adr_markdown", synth_schema)

        cli_cfg = {
            "topic": "CLI 合成修复",
            "members": ["codex", "deepseek", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "mode": "deliberate",
        }
        engine.validate(cli_cfg)
        repair_prompts = []

        def repair_synth_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            if not p.get("format_repair"):
                return {"text": '{"chosen_route":"P1"}', "session": "s1", "transport": "test"}
            repair_prompts.append(p)
            return {"text": json.dumps({
                "chosen_route": "P1",
                "seal_intent": "seal",
                "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                "open_disagreements": [],
                "rollback_plan": "切回",
                "revisit_triggers": ["R1"],
                "adr_markdown": "# ADR\n\n已修复。\n",
            }, ensure_ascii=False), "session": "s1", "transport": "test"}

        t = engine.Team(self.directory, cli_cfg, {"phase": "running", "events": [], "jobs": {}})
        with patch.object(engine, "call", repair_synth_client):
            t.submit("synthesize/1", "synthesize", ["codex"], {"proposals": {"P1": {}, "P2": {}}, "gate": "one_way"}, fixed=True)
            for _ in range(100):
                t.process()
                if t.result("synthesize/1") or len(t.jobs["synthesize/1"]["attempts"]) >= 2:
                    break
                if t.jobs["synthesize/1"]["attempts"][-1]["state"] == "invalid" and not t.active:
                    t.submit("synthesize/1", "synthesize", ["codex"], {"proposals": {"P1": {}, "P2": {}}, "gate": "one_way"}, fixed=True)
                time.sleep(0.01)
        self.assertEqual(len(repair_prompts), 1)
        self.assertIsNotNone(t.result("synthesize/1"))
        self.assertEqual(engine.candidate_text(t.result("synthesize/1")["value"]), "# ADR\n\n已修复。\n")

    def test_hybrid_escalated_state_propagates_to_synthesize_and_review(self):
        # Test default hybrid (budget_calls=14, enable_roundtable=True) directly with 2 tasks.
        cfg = {
            "topic": "Hybrid 上下文透传",
            "input": "样本共十条。",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "mode": "hybrid",
            "gate": "two_way",
            "hybrid_subtopics": ["子议题A"],
        }
        seen_synth = []
        seen_review = []

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "plan":
                ans = {"tasks": [
                    {"id": "T1", "role": "R1", "deliverable": "D1", "depends_on": []},
                    {"id": "T2", "role": "R2", "deliverable": "D2", "depends_on": []},
                ]}
            elif st == "claim":
                ans = {"choices": ["T1" if member == "codex" else "T2"], "reason": "ok"}
            elif st == "baseline":
                ans = {"assessment": "十条", "checks": ["c1"]}
            elif st == "draft":
                return {"text": f"{member} 初稿内容", "session": member, "transport": "test"}
            elif st == "question":
                ans = {"verdict": "clear", "quote": "初稿内容", "reason": "ok"}
            elif st == "proposal":
                ans = {
                    "title": f"{member} 方案", "core_mechanism": f"{member} 机制", "summary": "s",
                    "implementation_plan": ["s1"], "alternatives_considered": [{"name": "X", "rejection_reason": "r"}],
                    "key_assumptions": ["a"], "cost_estimate": "c", "failure_modes": ["f"],
                    "exit_path": "e", "evidence_anchors": ["anchor"],
                }
            elif st == "blind_review":
                dims = [d["name"] for d in p["frozen"]["scoring_dims"]]
                ans = {"reviews": [{
                    "proposal_id": pid,
                    "steelman": f"从最强逻辑看，{pid} 具有良好的可扩展性与可靠性。",
                    "dim_scores": {dn: {"score": 8, "evidence_anchor": "方案第1步"} for dn in dims},
                    "counterexamples_or_gaps": [],
                    "flip_condition": "若实测延迟超标则改判",
                    "verdict_note": "整体逻辑成立且代价可控。",
                } for pid in p["expected_proposal_ids"]]}
            elif st == "synthesize":
                seen_synth.append(p)
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                ans = {
                    "chosen_route": top1, "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": "# Hybrid ADR\n\n完成。\n",
                }
            elif st == "review":
                seen_review.append(p)
                ans = {
                    "verdict": "pass", "sha256": p["sha256"], "reason": "V1–V5 全部通过",
                    "gate_b": {f"V{i}": {"status": "pass", "evidence": "ok"} for i in range(1, 6)},
                }
            elif st == "seal":
                ans = {"publish": True, "sha256": p["sha256"], "seal_type": "seal"}
            else:
                raise AssertionError(st)
            return {"text": json.dumps(ans, ensure_ascii=False), "session": member, "transport": "test"}

        (self.directory / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", client):
            state = engine.run_team(self.directory)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertLessEqual(state["budget"]["total_calls"], 14)
        self.assertEqual(len(seen_synth), 1)
        self.assertEqual(len(seen_review), 1)
        self.assertTrue(seen_synth[0]["deliberate"]["escalated"])
        self.assertIn("stage4_analysis", seen_synth[0])
        self.assertTrue(seen_review[0]["deliberate"]["escalated"])
        self.assertEqual(state["deliberate"]["seal_status"], "seal")

    def test_hybrid_preserves_executable_baseline_and_routes_stage4_through_deliberate(self):
        # 1. accept("baseline") keeps split clean while preserving has_executable_route in hybrid.
        base_payload = {
            "assessment": "独立基线支持可执行路线",
            "checks": ["c1"],
            "has_executable_route": True,
            "title": "基线方案",
            "core_mechanism": "claude 独立基线机制",
            "summary": "s",
            "implementation_plan": ["step1"],
            "alternatives_considered": [{"name": "A", "rejection_reason": "r"}],
            "key_assumptions": ["k1"],
            "cost_estimate": "低",
            "failure_modes": ["f1"],
            "exit_path": "回滚",
            "evidence_anchors": ["anchor1"],
        }
        split_base = engine.accept("baseline", json.dumps(base_payload, ensure_ascii=False), {})
        self.assertEqual(set(split_base.keys()), {"assessment", "checks"})
        hyb_base = engine.accept("baseline", json.dumps(base_payload, ensure_ascii=False), {"mode": "hybrid"})
        self.assertTrue(hyb_base["has_executable_route"])
        self.assertEqual(hyb_base["core_mechanism"], "claude 独立基线机制")

        # 2. Escalated hybrid Stage 4 routes through _evaluate_stage4_round (review_substitute + conditional_seal).
        cfg = {
            "topic": "Hybrid Stage 4 Gate B 与替补复核",
            "input": "样本共十条。",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "mode": "hybrid",
            "gate": "one_way",
            "hybrid_subtopics": ["缓存路由选型"],
            "budget_calls": 25,
        }
        sub_calls = []

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "plan":
                ans = {"tasks": [
                    {"id": "T1", "role": "R1", "deliverable": "D1", "depends_on": []},
                    {"id": "T2", "role": "R2", "deliverable": "D2", "depends_on": []},
                ]}
            elif st == "claim":
                ans = {"choices": ["T1" if member == "codex" else "T2"], "reason": "ok"}
            elif st == "baseline":
                ans = base_payload
            elif st == "draft":
                return {"text": f"{member} 初稿", "session": member, "transport": "test"}
            elif st == "question":
                ans = {"verdict": "clear", "quote": p["draft"][:6], "reason": "ok"}
            elif st == "proposal":
                ans = {
                    "title": f"{member} 方案", "core_mechanism": f"{member} 独特机制", "summary": "s",
                    "implementation_plan": ["s1"], "alternatives_considered": [{"name": "X", "rejection_reason": "r"}],
                    "key_assumptions": ["a"], "cost_estimate": "c", "failure_modes": ["f"],
                    "exit_path": "e", "evidence_anchors": ["anchor"],
                }
            elif st == "blind_review":
                dims = [d["name"] for d in p["frozen"]["scoring_dims"]]
                revs = []
                for pid in p["expected_proposal_ids"]:
                    is_base = "基线" in p["proposals"][pid]["title"]
                    revs.append({
                        "proposal_id": pid,
                        "steelman": f"从最强逻辑看，{pid} 具有良好的可扩展性与可靠性。",
                        "dim_scores": {dn: {"score": 9.5 if is_base else 7.0, "evidence_anchor": "锚点"} for dn in dims},
                        "counterexamples_or_gaps": [],
                        "flip_condition": "若实测延迟超标则改判",
                        "verdict_note": "整体逻辑成立且代价可控。",
                    })
                ans = {"reviews": revs}
            elif st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                ans = {"target_proposal_id": p["target_id"], "failure_chains": chains}
            elif st == "synthesize":
                chosen = [k for k, lin in p["lineage"].items() if lin["derived_from_baseline"]][0]
                other = [k for k in p["proposals"] if k != chosen][0]
                if p["round"] == 1:
                    ans = {
                        "chosen_route": chosen, "seal_intent": "seal",
                        "rejected_alternatives": [{"route": other, "rejection_reason": "不如基线"}],
                        "open_disagreements": p["open_disagreements"],
                        "rollback_plan": "一键切回", "revisit_triggers": ["错误率 > 1%"],
                        "adr_markdown": "# Hybrid ADR v1\n\n选择基线。\n",
                    }
                else:
                    ans = {
                        "chosen_route": chosen, "seal_intent": "conditional_seal",
                        "rejected_alternatives": [{"route": other, "rejection_reason": "不如基线"}],
                        "open_disagreements": p["open_disagreements"],
                        "rollback_plan": "一键切回", "revisit_triggers": ["错误率 > 1%"],
                        "override_v_codes": ["V1"],
                        "residual_risk": "压测样本有限",
                        "owner": "codex",
                        "reopen_trigger": "上线 7 天复测",
                        "adr_markdown": "# Hybrid ADR v2\n\n条件豁免签收。\n",
                    }
            elif st == "review":
                ans = {
                    "verdict": "pass", "sha256": p["sha256"], "reason": "基线路线本席局部回避",
                    "gate_b": {f"V{i}": {"status": "pass", "evidence": "ok"} for i in range(1, 6)},
                }
            elif st == "review_substitute":
                sub_calls.append((member, p["round"]))
                gb = {f"V{i}": {"status": "pass", "evidence": "ok"} for i in range(1, 6)}
                gb["V1"] = {"status": "fail", "evidence": "V1 缺少压测锚点"}
                ans = {
                    "verdict": "revise", "sha256": p["sha256"], "reason": "V1 缺压测证据",
                    "gate_b": gb,
                    "finding": {"issue": "V1 缺压测证据", "change": "补测延迟曲线"},
                }
            elif st == "seal":
                ans = {"publish": True, "sha256": p["sha256"], "seal_type": p["seal_type"]}
            else:
                raise AssertionError(st)
            return {"text": json.dumps(ans, ensure_ascii=False), "session": member, "transport": "test"}

        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        d2 = Path(tmp2.name)
        (d2 / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", client):
            s2 = engine.run_team(d2)
        self.assertEqual(s2["phase"], "completed", s2.get("reason"))
        self.assertEqual(len(sub_calls), 2)
        self.assertEqual(s2["deliberate"]["seal_status"], "conditional_seal")
        self.assertEqual(s2["deliberate"]["overridden_v_codes"], ["V1"])
        self.assertEqual(s2["seal"]["seal_type"], "conditional_seal")

    def test_hybrid_host_default_budget_14_with_two_roundtable_conflicts(self):
        # Challenger 2 Bug 5: Default hybrid host_initiator=True (budget_calls=14, enable_roundtable=True)
        # with 3 tasks and 2 nominated roundtable conflicts must reserve Stage 4 without BudgetExhausted!
        cfg = {
            "topic": "Hybrid 宿主默认预算与两对圆桌冲突",
            "input": "输入材料共十条。",
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
            "host_initiator": True,
            "member_config": {"antigravity": {"transport": "host"}},
            "mode": "hybrid",
            "gate": "two_way",
        }

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "claim":
                idx = {"codex": "T1", "deepseek": "T2", "qoder": "T3"}[member]
                ans = {"choices": [idx], "reason": "匹配"}
            elif st == "baseline":
                ans = {"assessment": "十条材料", "checks": ["c1"], "has_executable_route": False}
            elif st == "draft":
                return {"text": f"{member} 初稿内容", "session": member, "transport": "test"}
            elif st == "question":
                ans = {"verdict": "clear", "quote": "初稿内容", "reason": "清楚"}
            elif st == "roundtable_nom":
                ans = {
                    "missing_points": [],
                    "conflicts": [
                        {"id": "X1", "task_a": "T1", "task_b": "T2", "summary": "T1 与 T2 路线冲突"},
                        {"id": "X2", "task_a": "T2", "task_b": "T3", "summary": "T2 与 T3 预算口径冲突"},
                    ],
                }
            elif st == "roundtable_debate":
                raise AssertionError("roundtable_debate must be skipped when rem_calls <= stage4_reserve")
            elif st == "review":
                ans = {
                    "verdict": "pass", "sha256": p["sha256"], "reason": "V1–V5 通过",
                    "gate_b": {f"V{i}": {"status": "pass", "evidence": "ok"} for i in range(1, 6)},
                }
            else:
                raise AssertionError(st)
            return {"text": json.dumps(ans, ensure_ascii=False), "session": member, "transport": "test"}

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", client):
            s_init = engine.run_team(d)
            self.assertEqual(s_init["awaiting"]["job"], "plan")
            engine.submit_host_turn(d, json.dumps({
                "tasks": [
                    {"id": "T1", "role": "R1", "deliverable": "D1", "depends_on": []},
                    {"id": "T2", "role": "R2", "deliverable": "D2", "depends_on": []},
                    {"id": "T3", "role": "R3", "deliverable": "D3", "depends_on": []},
                ]
            }, ensure_ascii=False))
            s_wait = engine.run_team(d)
            self.assertEqual(s_wait["phase"], "awaiting_host", s_wait.get("reason"))
            self.assertEqual(s_wait["awaiting"]["job"], "synthesize/1")
            self.assertTrue(s_wait["deliberate"]["escalated"])
            self.assertEqual(len(s_wait["roundtable"]["skipped_for_budget"]), 2)
            self.assertEqual(len(s_wait["roundtable"]["open_disagreements"]), 2)
            top1 = s_wait["deliberate"]["stage4_analysis"]["top1"]
            other = [k for k in s_wait["deliberate"]["proposals"] if k != top1][0]
            engine.submit_host_turn(d, json.dumps({
                "chosen_route": top1, "seal_intent": "seal",
                "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                "open_disagreements": s_wait["deliberate"]["open_disagreements"],
                "rollback_plan": "一键切回", "revisit_triggers": ["R1"],
                "adr_markdown": "# Hybrid Host ADR\n\n采用首选方案。\n",
            }, ensure_ascii=False))
            s_seal = engine.run_team(d)
            self.assertEqual(s_seal["phase"], "awaiting_host", s_seal.get("reason"))
            self.assertEqual(s_seal["awaiting"]["job"], "seal")
            engine.submit_host_turn(d, json.dumps({
                "publish": True, "sha256": s_seal["awaiting"]["sha256"], "seal_type": "seal",
            }, ensure_ascii=False))
            s_done = engine.run_team(d)
        self.assertEqual(s_done["phase"], "completed", s_done.get("reason"))
        self.assertLessEqual(s_done["budget"]["total_calls"], 14)
        self.assertEqual(s_done["deliberate"]["seal_status"], "seal")


if __name__ == "__main__":
    unittest.main()
