import sys as _sys
from pathlib import Path as _Path
_SCRIPTS_DIR = str(_Path(__file__).resolve().parent.parent / 'scripts')
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from workflow import Debate, Review, WorkflowError, main


class DebateTests(unittest.TestCase):
    def setUp(self):
        self.debate = Debate("示例售前", ("knowledge", "data"), {
            "knowledge": {"worker": "qoder", "answer": "型号冲突时必须拒答；同型号不同批次分别验证。"},
            "data": {"worker": "deepseek", "answer": "样本应在脱敏后逐条核验授权。"},
        })

    def ask(self, question):
        return self.debate.accept("codex",
            "QUESTION knowledge\nQUOTE: 型号冲突时必须拒答\nASK: " + question, "m-question")

    def test_pass_does_not_generate_a_question(self):
        self.assertEqual(self.debate.accept("codex", "PASS\n条件充分。", None)[0], "PASS")
        self.assertEqual(self.debate.turns, [])

    def test_original_author_and_reviewer_stay_fixed(self):
        self.assertIsNone(self.ask("同型号不同批次，应如何确定兼容性？"))
        with self.assertRaisesRegex(WorkflowError, "不是原作者"):
            self.debate.accept("deepseek", "从新版资料推断。", None)
        with self.assertRaisesRegex(WorkflowError, "未给出明确立场"):
            self.debate.accept("qoder", "收到。", None)
        self.debate.accept("qoder", "REVISE\n缺本批次证据就转人工。", "m-reply")
        self.assertIn("缺本批次证据", self.debate.prompt())
        with self.assertRaisesRegex(WorkflowError, "中途发生变化"):
            self.debate.accept("deepseek", "PASS\n采纳。", None)
        self.assertEqual(self.debate.accept("codex", "PASS\n采纳。", None)[0], "PASS")
        self.assertEqual(self.debate.turns[0]["response_message"], "m-reply")

    def test_repeated_question_does_not_create_another_turn(self):
        question = "同型号不同批次，应如何确定兼容性？"
        self.ask(question)
        self.debate.accept("qoder", "UNKNOWN\n暂缺本批次的证据。", None)
        self.assertEqual(self.ask(question + "！")[0], "BLOCK")
        self.assertFalse(self.debate.awaiting)
        self.assertEqual(len(self.debate.turns), 1)

    def test_new_questions_can_continue_until_limit(self):
        for question in ("批次编号在哪里读取？", "兼容性表由谁签核？", "退回人工后是否有回执？"):
            if self.debate.turns:
                self.assertIn("待补证", self.debate.prompt())
            self.assertIsNone(self.ask(question))
            if len(self.debate.turns) > 1:
                self.assertIn("待补证", self.debate.prompt())
            self.debate.accept("qoder", "UNKNOWN\n待补证。", None)
        self.assertEqual(self.ask("样本是否会遗漏老版本？")[0], "BLOCK")
        self.assertEqual(len(self.debate.turns), self.debate.limit)

    def test_generic_role_can_only_route_by_unique_quote(self):
        self.assertIsNone(self.debate.accept("codex",
            "QUESTION 原评审\nQUOTE: 型号冲突时必须拒答\nASK: 证据缺失怎么办？", None))
        self.assertEqual(self.debate.turns[0]["author"], "qoder")

    def test_question_must_cite_the_named_author(self):
        with self.assertRaisesRegex(WorkflowError, "未引用"):
            self.debate.accept("codex",
                "QUESTION knowledge\nQUOTE: 逐条核验授权\nASK: 如何审计？", None)
        self.assertEqual(self.debate.turns, [])


class WorkflowDebateTests(unittest.TestCase):
    def test_misbound_claude_address_is_excluded(self):
        class NoDebateReview(Review):
            def perform(self, job, worker, prompt):
                self_test.assertNotEqual(worker, "claude")
                return ("PASS\n可以复核。" if job.startswith(("safety-", "evidence-")) else "初审完成。"), None

            def codex(self, prompt, name):
                return "已汇总。"

        self_test = self
        sessions = [{"id": "ds", "client": "deepseek", "reachable": True},
                    {"id": "ag", "client": "antigravity", "reachable": True}]
        with TemporaryDirectory() as directory, patch("workflow.hud", return_value={"sessions": sessions}):
            review = NoDebateReview(Path(directory), dict(topic="离线", timeout=15, path=os.environ["PATH"],
                                    deepseek="ds", antigravity="ag", claude="ds"))
            review.execute()
            self.assertTrue(any(event.startswith("claude:") for event in review.events))

    def test_orchestrator_routes_responses_and_blocks_unresolved_repeat(self):
        question = ("QUESTION knowledge\nQUOTE: 型号冲突时必须拒答\n"
                    "ASK: 只有新版资料时旧款是否兼容？")

        calls = []

        class FakeReview(Review):
            def perform(self, job, worker, prompt):
                calls.append((job, worker))
                if job == "knowledge-1":
                    return "型号冲突时必须拒答，缺证据转人工。", None
                if job in {"evidence-1", "evidence-3"}:
                    return question, None
                if job == "evidence-2":
                    self_test.assertEqual(worker, "qoder")
                    return "UNKNOWN\n缺旧款兼容证据。", None
                if job == "safety-1":
                    return "PASS\n人工发送。", None
                return "完成所分配的初审。", None

            def codex(self, prompt, name):
                self_test.assertIn("阻断离线", prompt)
                return "测试汇总。"

        self_test = self
        with TemporaryDirectory() as directory, patch("workflow.hud", return_value={
            "sessions": [
                {"id": "ds", "client": "deepseek", "reachable": True},
                {"id": "ag", "client": "antigravity", "reachable": True},
                {"id": "claude:test", "client": "claude", "reachable": True},
                {"id": "workbuddy:test", "client": "workbuddy", "reachable": True},
            ],
        }):
            review = FakeReview(Path(directory), dict(topic="示例", timeout=15, path=os.environ["PATH"],
                deepseek="ds", antigravity="ag", claude="claude:test", workbuddy="workbuddy:test"))
            review.execute()
            evidence = review.results["evidence"]
            self.assertEqual(review.phase, "done")
            self.assertNotIn("workbuddy", [worker for _, worker in calls])
            self.assertEqual(evidence["verdict"], "BLOCK")
            self.assertEqual(len(evidence["turns"]), 1)
            trail = [(job, worker) for job, worker in calls if job.startswith("evidence-")]
            self.assertEqual([job for job, _ in trail], ["evidence-1", "evidence-2", "evidence-3"])
            self.assertEqual(trail[0][1], trail[2][1])
            self.assertEqual([worker for _, worker in trail], ["claude", "qoder", "claude"])
            self.assertIn("缺旧款兼容证据", (Path(directory) / "report.md").read_text())


class TimeoutRecoveryTests(unittest.TestCase):
    def test_worker_ignores_legacy_workbuddy_after_review(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "input.json").write_text(json.dumps(dict(
                topic="示例", workbuddy="workbuddy:test", timeout=15, path=os.environ["PATH"])))
            (folder / "summary.txt").write_text("已完成")
            with patch("sys.argv", ["workflow", "worker", directory]), \
                 patch.object(Review, "execute", lambda review: review.save("done")), \
                 patch("workflow.hud") as hud:
                main()
            hud.assert_not_called()
            self.assertFalse(list(folder.glob("workbuddy*")))
            self.assertNotIn("workbuddy_appendix", json.loads((folder / "status.json").read_text()))

    def test_local_generation_retries_with_larger_budget(self):
        review = Review.__new__(Review)
        review.timeout = 15
        review.events = []
        with patch.object(review, "qoder", side_effect=[
            subprocess.TimeoutExpired("qoder", 15), "REVISE\n提出可检验的修正。",
        ]) as qoder:
            self.assertEqual(review.perform("axis-2", "qoder", "待决问题")[0],
                             "REVISE\n提出可检验的修正。")
        self.assertEqual([call.args[1] for call in qoder.call_args_list], [15, 30])
        self.assertIn("待决问题", qoder.call_args_list[1].args[0])

    def test_hud_waits_longer_on_same_message_after_started(self):
        with TemporaryDirectory() as directory:
            review = Review.__new__(Review)
            review.directory = Path(directory)
            review.timeout = 10
            ticks = iter((0, 10))
            with patch.object(review, "codex", return_value="m-123456789abc") as sender, \
                 patch("workflow.time.monotonic", side_effect=lambda: next(ticks)), \
                 patch("workflow.time.sleep"), patch("workflow.hud", side_effect=[
                     {"state": "started", "to": {"sessionId": "ds"}},
                     {"state": "done", "to": {"sessionId": "ds"}, "answer": "PASS\n已复核。"},
                 ]) as observer:
                self.assertEqual(review.message("ds", "safety-3", "待验证"),
                                 ("PASS\n已复核。", "m-123456789abc"))
            sender.assert_called_once()
            self.assertEqual([call.args[1]["id"] for call in observer.call_args_list],
                             ["m-123456789abc"] * 2)

    def test_timeout_routes_to_substitute_and_keeps_provenance(self):
        class RecoveryReview(Review):
            def perform(self, job, worker, prompt):
                if job == "knowledge-1":
                    return "同型号不同批次分别验证。", None
                if job == "evidence-1":
                    return "QUESTION knowledge\nQUOTE: 同型号不同批次分别验证\nASK: 未知批次能否推荐控制器？", None
                if job == "evidence-2":
                    raise subprocess.TimeoutExpired("qoder", 15)
                if job == "evidence-3":
                    assert "独立补证者" in prompt
                    return "REVISE\n未知批次时转人工核实，通用问题仍可答。", None
                if job == "evidence-4":
                    assert "未知批次时转人工" in prompt
                    return "PASS\n采纳补证，保留批次限制。", None
                if job == "safety-1":
                    return "PASS\n只由人工发送。", None
                return "完成相应初审。", None

            def codex(self, prompt, name):
                return "汇总。"

        sessions = [{"id": "ds", "client": "deepseek", "reachable": True},
                    {"id": "ag", "client": "antigravity", "reachable": True}]
        with TemporaryDirectory() as directory, patch("workflow.hud", return_value={"sessions": sessions}):
            review = RecoveryReview(Path(directory), dict(topic="示例", timeout=15, path=os.environ["PATH"],
                                    deepseek="ds", antigravity="ag"))
            review.execute()
            outcome = review.results["evidence"]
            self.assertEqual(outcome["verdict"], "PASS")
            self.assertEqual(outcome["turns"][0]["author"], "qoder")
            self.assertNotEqual(outcome["turns"][0]["response_worker"], "qoder")
            self.assertIn("独立补证", (Path(directory) / "report.md").read_text())


if __name__ == "__main__":
    unittest.main()
