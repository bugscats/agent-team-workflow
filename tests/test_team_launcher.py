import sys as _sys
from pathlib import Path as _Path
_SCRIPTS_DIR = str(_Path(__file__).resolve().parent.parent / 'scripts')
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)

import hashlib
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

import team
import team_archive
import team_desktop


class DetachedSubmissionTests(unittest.TestCase):
    def test_borrowed_origin_restored_after_restart_and_open_origin_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            uid = "11111111-1111-4111-8111-111111111111"
            request = dict(initiator="codex", initiator_session=uid, manage_initiator_archive=True)
            archived = False
            calls = []

            def change(executable, session, action, fd):
                nonlocal archived
                self.assertEqual(session, uid)
                calls.append(action)
                archived = action == "archive"

            with patch.object(team_archive, "is_archived", side_effect=lambda *a: archived), \
                    patch.object(team_archive, "change", side_effect=change):
                team_archive.prepare(run, request)
                self.assertFalse(team_archive.pending(run))
                archived = True
                team_archive.prepare(run, request)
                self.assertTrue(team_archive.pending(run))
                self.assertFalse(archived)
                team_archive.prepare(run, request)
                team_archive.restore(run, request)
                team_archive.restore(run, request)
                self.assertTrue(archived)
                self.assertFalse(team_archive.pending(run))
                self.assertEqual(calls, ["unarchive", "archive"])

    def test_registered_job_uses_private_snapshot_and_hidden_input_is_not_in_plist(self):
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / "source"
            source.mkdir()
            for name in team.RUNTIME_FILES:
                (source / name).write_text("# test\n")
            with patch.object(team, "RUNS", Path(work) / "runs"), patch.object(team, "SOURCE", source), patch.object(team, "register") as registered:
                directory = team.submit({"topic": "示例", "input": "private material"})
                registered.assert_called_once_with(directory)
                request = json.loads((directory / "request.json").read_text())
                job = plistlib.loads((directory / "job.plist").read_bytes())
                self.assertEqual(request["input"], "private material")
                self.assertEqual((directory.stat().st_mode & 0o777), 0o700)
                self.assertEqual(Path(job["ProgramArguments"][1]).parent, directory / "runtime")
                self.assertNotIn("private material", str(job))
                self.assertEqual(job["KeepAlive"], {"SuccessfulExit": False})

    def test_invalid_members_and_run_ids_rejected(self):
        with self.assertRaises(ValueError):
            team.validate_members(["codex", "workbuddy", "qoder"], "codex", "qoder")
        with self.assertRaises(ValueError):
            team.run_dir("../outside")
        with self.assertRaises(ValueError):
            team.validate_routes({"antigravity": {"target": "desk-one"}}, ["codex", "antigravity"])
        with self.assertRaises(ValueError):
            team.validate_routes({"claude": {"transport": "hud"}}, ["codex", "claude"])

    def test_archive_cleanup_retries_only_original_session_and_preserves_signed_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "abcdef123456"
            run.mkdir()
            other = run.parent / "abcdef123457"
            other.mkdir()
            native = "11111111-1111-4111-8111-111111111111"
            req = dict(initiator="codex", initiator_session=native, manage_initiator_archive=True,
                       member_config={"deepseek": {"transport":"hud", "target":"shared-side-room"}})
            team.write_json(run / "request.json", req)
            team.write_json(run / "submission.json", {})
            team.write_json(run / team_archive.RECEIPT, dict(state="return_due", session=native))
            body = "独立签收的原文"
            sha = hashlib.sha256(body.encode()).hexdigest()
            state = dict(phase="finalizing_archive", team_phase="completed", report_sha256=sha, events=[],
                         jobs={"synthesize/1": {"result": {"value":body}}},
                         review=dict(round=1, member="qoder", sha256=sha), seal=dict(member="codex", sha256=sha))
            team.write_json(run / "status.json", state)
            other_req = dict(member_config=req["member_config"])
            with team.bound_sessions(other, other_req), patch.object(team, "execute_worker") as agents:
                with patch.object(team_archive, "is_archived", side_effect=RuntimeError("读取失败")):
                    for _ in range(2):
                        with self.assertRaises(RuntimeError):
                            team.worker(run)
                    team.worker(run)
                failed = team.read(run / "status.json")
                self.assertEqual((failed["phase"], failed["team_phase"]), ("archive_failed", "completed"))
                self.assertEqual(team_archive.receipt(run)["failures"], 3)
                with patch.object(team_archive, "is_archived", return_value=True):
                    team.worker(run)
                agents.assert_not_called()
            self.assertEqual(team.read(run / "status.json")["phase"], "completed")
            self.assertEqual((run / "report.md").read_text(), body)

    def test_resume_recovers_exact_approved_report_without_running_members(self):
        text = "已复核的正文\n"
        signature = hashlib.sha256(text.encode()).hexdigest()
        state = {"phase": "completed", "jobs": {"synthesize/1": {"result": {"value": text}}},
                 "review": {"round": 1, "member": "qoder", "sha256": signature},
                 "seal": {"member": "codex", "sha256": signature}, "report_sha256": signature}
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            (directory / "status.json").write_text(json.dumps(state))
            (directory / "report.md").write_text("意外损坏")
            team.resume(directory)
            self.assertEqual((directory / "report.md").read_bytes(), text.encode())
            self.assertTrue((directory / "discussion.md").is_file())
            state["seal"]["sha256"] = "wrong"
            (directory / "status.json").write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, "校验失败"):
                team.resume(directory)

    def test_two_runs_cannot_advance_the_same_explicit_session(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            first, second = root / "first", root / "second"
            for directory in (first, second):
                directory.mkdir()
                (directory / "status.json").write_text('{"phase":"submitted"}')
            request = {"initiator": "codex", "initiator_session": "same"}
            with team.bound_sessions(first, request) as leader:
                with team.bound_sessions(second, request) as other:
                    self.assertTrue(leader)
                    self.assertFalse(other)
                self.assertEqual(json.loads((second / "status.json").read_text())["phase"], "blocked")

    def test_unconfirmed_desktop_queue_reserves_its_source_until_exact_cancellation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "abcdef000001", root / "abcdef000002"
            first.mkdir()
            second.mkdir()
            (first / "receipts").mkdir()
            marker = first / "receipts/test.desktop.json"
            req = dict(initiator="codex", initiator_session="same")
            team.write_json(second / "status.json", {"phase":"submitted"})
            with team.bound_sessions(first, req):
                team.write_json(marker, dict(session="same", client_id="mine", queue_id="q1",
                                             sha256=team_desktop.signature("payload"), created=0))
            with team.bound_sessions(second, req) as acquired:
                self.assertFalse(acquired)
            queued = dict(clientUserMessageId="mine", id="q1", input=[dict(text="payload")])
            def reply(method, deleted):
                return {"data":[queued]} if method.endswith("/list") else {"deleted":deleted}
            with patch.object(team_desktop, "find_reply", return_value=None):
                with patch.object(team_desktop, "rpc", side_effect=lambda _, m, p: reply(m, False)):
                    with self.assertRaises(RuntimeError):
                        team_desktop.settle(first, "same", "codex")
                self.assertTrue(team_desktop.outstanding(first, "same"))
                with patch.object(team_desktop, "rpc", side_effect=lambda _, m, p: reply(m, True)):
                    team_desktop.settle(first, "same", "codex")
            with team.bound_sessions(second, req) as acquired:
                self.assertTrue(acquired)

    def test_default_antigravity_target_prefers_idle_non_self_session(self):
        sessions = {
            "sessions": [
                {"client": "antigravity", "id": "antigravity:self-running", "state": "running", "self": True, "reachable": None},
                {"client": "antigravity", "id": "antigravity:idle-other", "state": "idle", "self": False, "reachable": None},
                {"client": "antigravity", "id": "antigravity:unreachable", "state": "idle", "self": False, "reachable": False},
                {"client": "claude", "id": "claude-ok", "state": "idle", "self": False, "reachable": True},
                {"client": "qoder", "id": "qoder-no-hook", "state": "idle", "self": False, "reachable": None},
            ]
        }
        with patch.object(team, "hud", return_value=sessions):
            self.assertEqual(team.default_antigravity_target(), "antigravity:idle-other")
            self.assertEqual(team.default_hud_target("claude"), "claude-ok")
            self.assertIsNone(team.default_hud_target("qoder"))

    def test_detect_initiator_and_default_reviewer(self):
        self.assertEqual(team.detect_initiator({"ANTIGRAVITY_AGENT": "1"}), "antigravity")
        self.assertEqual(team.detect_initiator({"CLAUDECODE": "1"}), "claude")
        self.assertEqual(team.detect_initiator({"CODEX_THREAD_ID": "abc"}), "codex")
        self.assertEqual(team.detect_initiator({"QODER_SESSION": "1"}), "qoder")
        self.assertEqual(team.detect_initiator({"DEEPSEEK_SESSION": "1"}), "deepseek")
        self.assertEqual(team.detect_initiator({}), "codex")
        self.assertEqual(team.default_reviewer(team.DEFAULT_MEMBERS, "codex"), "claude")
        self.assertEqual(team.default_reviewer(team.DEFAULT_MEMBERS, "claude"), "codex")
        self.assertEqual(team.default_reviewer(team.DEFAULT_MEMBERS, "qoder"), "claude")

    def test_discussion_includes_plan_baseline_drafts_debate_and_multi_round_reviews(self):
        req = {
            "members": ["codex", "claude", "deepseek", "qoder", "antigravity"],
            "initiator": "codex",
            "reviewer": "qoder",
            "member_config": {"antigravity": {"transport": "hud", "target": "antigravity:1"}},
        }
        state = {
            "phase": "completed",
            "jobs": {
                "plan": {"stage": "plan", "result": {"member": "codex", "value": {"tasks": [
                    {"id": "T1", "role": "方案分析", "deliverable": "对比两种方案", "depends_on": []}
                ]}}},
                "claim/claude": {"stage": "claim", "result": {"member": "claude", "value": {"choices": ["T1"], "reason": "擅长结构对比"}}},
                "baseline": {"stage": "baseline", "result": {"member": "qoder", "value": {"assessment": "先核查成本边界", "checks": ["核对价格"]}}},
                "draft/T1": {"stage": "draft", "attempts": [{"member": "claude", "number": 1, "state": "accepted", "transport": "claude-cli"}],
                             "result": {"member": "claude", "value": "初稿核心主张：方案 A 更稳妥。"}},
                "question/T1": {"stage": "question", "pending": {"to": "claude"},
                                "result": {"member": "deepseek", "value": {"quote": "方案 A 更稳妥", "question": "缺少成本依据", "impact": "会改变首选方案"}}},
                "reply/T1": {"stage": "reply", "pending": {"from": "deepseek"},
                             "result": {"member": "claude", "value": {"position": "revise", "basis": "补充了单价测算", "text": "修订版"}}},
                "resolve/T1/1": {"stage": "resolve", "pending": {"to": "claude"},
                                 "result": {"member": "deepseek", "value": {"verdict": "resolved", "reason": "测算充分"}}},
                "review/1": {"stage": "review", "result": {"member": "qoder", "value": {
                    "verdict": "revise", "finding": {"issue": "缺少回滚条件", "change": "补充回滚阈值"}, "reason": "需补齐风险边界"}}},
                "review/2": {"stage": "review", "result": {"member": "qoder", "value": {"verdict": "pass", "reason": "已补齐并通过"}}},
            },
            "seal": {"member": "codex", "sha256": "abc123"},
        }
        text = team.discussion(state, req)
        for expected in ("参会成员与角色", "antigravity", "一、任务拆解与认领", "二、独立复核人的盲算基线",
                         "三、各席初稿要点", "提出反对/质询", "接受意见并修订（revise）", "争议已解决（resolved）",
                         "第 1 轮独立复核", "缺少回滚条件", "第 2 轮独立复核", "复核通过（pass）", "abc123"):
            self.assertIn(expected, text)

    def test_antigravity_defaults_to_foreground_host_and_explicit_initiator_stays_cli(self):
        captured = []

        def fake_submit(request, *, wait_pid=None, initial_plan=None):
            captured.append((request, initial_plan))
            return Path("/tmp/fake-run-0001")

        with patch.object(team, "detect_initiator", return_value="antigravity"), \
                patch.object(team, "submit", side_effect=fake_submit), \
                patch.object(team, "hud", side_effect=AssertionError("HUD should not be probed")), \
                patch.object(team, "desktop_deepseek_model", return_value=None):
            # 1. Default start in Antigravity -> foreground host mode, zero HUD.
            team.main(["start", "--topic", "架构评审"])
            req, plan = captured.pop()
            self.assertTrue(req.get("host_initiator"))
            self.assertEqual(req["initiator"], "antigravity")
            self.assertEqual(req["reviewer"], "claude")
            self.assertEqual(req["members"], ["antigravity", "codex", "claude", "deepseek", "qoder"])
            self.assertEqual(req["member_config"]["antigravity"], {"transport": "host"})
            self.assertIsNone(plan)

            # 2. Explicit --initiator codex -> pure background CLI mode.
            team.main(["start", "--topic", "架构评审", "--initiator", "codex"])
            req, _ = captured.pop()
            self.assertNotIn("host_initiator", req)
            self.assertEqual(req["initiator"], "codex")
            self.assertEqual(req["reviewer"], "claude")
            self.assertNotIn("antigravity", req["members"])

            # 3. Explicit --members without antigravity -> pure background CLI mode.
            team.main(["start", "--topic", "架构评审", "--members", "codex,claude,deepseek"])
            req, _ = captured.pop()
            self.assertNotIn("host_initiator", req)
            self.assertEqual(req["initiator"], "codex")
            self.assertEqual(req["members"], ["codex", "claude", "deepseek"])

        # 4. Explicit --host-initiator from codex -> foreground host mode with codex as host.
        with patch.object(team, "detect_initiator", return_value="codex"), \
                patch.object(team, "submit", side_effect=fake_submit), \
                patch.object(team, "desktop_deepseek_model", return_value=None):
            team.main(["start", "--topic", "架构评审", "--host-initiator"])
            req, _ = captured.pop()
            self.assertTrue(req.get("host_initiator"))
            self.assertEqual(req["initiator"], "codex")
            self.assertEqual(req["reviewer"], "claude")
            self.assertEqual(req["member_config"]["codex"], {"transport": "host"})

    def test_start_plan_file_wait_host_turn_and_submit_host_cli(self):
        import io
        from contextlib import redirect_stdout
        import team_engine

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "source"
            source.mkdir()
            for name in team.RUNTIME_FILES:
                (source / name).write_text("# test\n", encoding="utf-8")
            runs = root / "runs"
            plan_file = root / "plan.json"
            plan_file.write_text(json.dumps({"tasks": [
                {"id": "T1", "role": "方案分析", "deliverable": "对比优劣", "depends_on": []}
            ]}, ensure_ascii=False), encoding="utf-8")
            bad_plan = root / "bad-plan.json"
            bad_plan.write_text('{"tasks":[]}', encoding="utf-8")
            blocked_plan = root / "blocked-plan.json"
            blocked_plan.write_text('{"blocked":"缺少输入材料"}', encoding="utf-8")

            with patch.object(team, "RUNS", runs), \
                    patch.object(team, "SOURCE", source), \
                    patch.object(team, "register"), \
                    patch.object(team, "detect_initiator", return_value="antigravity"), \
                    patch.object(team, "desktop_deepseek_model", return_value=None):
                # Invalid or blocked --plan-file fails fast with clean exit code 1.
                with self.assertRaises(SystemExit) as bad_exit:
                    team.main(["start", "--topic", "测试", "--plan-file", str(bad_plan)])
                self.assertEqual(bad_exit.exception.code, 1)
                with self.assertRaises(SystemExit) as blocked_exit:
                    team.main(["start", "--topic", "测试", "--plan-file", str(blocked_plan)])
                self.assertEqual(blocked_exit.exception.code, 1)

                # Valid --plan-file seeds plan immediately.
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["start", "--topic", "测试", "--plan-file", str(plan_file)])
                run_path = Path(buf.getvalue().strip())
                run_id = run_path.name
                status = team.read(run_path / "status.json")
                self.assertEqual(status["phase"], "running")
                self.assertEqual(status["jobs"]["plan"]["result"]["transport"], "host")

                # Simulate awaiting_host at synthesize/1.
                req = team.read(run_path / "request.json")
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("synthesize/1", "synthesize", {
                    "round": 1, "plan": status["jobs"]["plan"]["result"]["value"]["tasks"],
                    "discussions": [], "revision": None,
                })

                # wait stops immediately on awaiting_host.
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["wait", run_id, "--poll", "1"])
                waited = json.loads(buf.getvalue())
                self.assertEqual(waited["phase"], "awaiting_host")
                self.assertEqual(waited["awaiting"]["job"], "synthesize/1")
                self.assertTrue(Path(waited["awaiting"]["host_turn"]).is_file())

                # host-turn returns structured turn payload.
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["host-turn", run_id])
                turn = json.loads(buf.getvalue())
                self.assertEqual(turn["stage"], "synthesize")
                self.assertEqual(turn["round"], 1)

                # submit-host accepts synthesize/1 and calls resume().
                synth_file = root / "synth.md"
                synth_file.write_text("# 终稿\n\n核对完毕。", encoding="utf-8")
                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--file", str(synth_file)])
                kicked.assert_called_once_with(run_path)
                sub_res = json.loads(buf.getvalue())
                self.assertEqual(sub_res["phase"], "running")
                self.assertEqual(sub_res["job"], "synthesize/1")

                # Simulate reviewer pass + awaiting_host(seal), then submit-host completes directly.
                status = team.read(run_path / "status.json")
                candidate = status["jobs"]["synthesize/1"]["result"]["value"]
                sha = team_engine.digest(candidate)
                status["review"] = {"member": "claude", "round": 1, "verdict": "pass", "sha256": sha, "reason": "通过"}
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("seal", "seal", {
                    "candidate": candidate, "sha256": sha, "reviewer": "claude", "review": status["review"],
                })

                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--text", json.dumps({"publish": True, "sha256": sha})])
                kicked.assert_not_called()
                done = json.loads(buf.getvalue())
                self.assertEqual(done["phase"], "completed")
                self.assertEqual((run_path / "report.md").read_text(encoding="utf-8"), candidate)
                disc = (run_path / "discussion.md").read_text(encoding="utf-8")
                self.assertIn("foreground-host", disc)
                self.assertIn("前台宿主", disc)

    def test_discussion_renders_p0_p1_stages_and_block_category(self):
        req = {
            "members": ["antigravity", "codex", "claude", "deepseek"],
            "initiator": "antigravity",
            "reviewer": "claude",
            "host_initiator": True,
            "member_config": {"antigravity": {"transport": "host"}},
        }
        state = {
            "phase": "completed",
            "jobs": {
                "plan": {"stage": "plan", "result": {"member": "antigravity", "transport": "host", "value": {"tasks": [
                    {"id": "T1", "role": "架构评估", "deliverable": "评估改造边界", "depends_on": []},
                    {"id": "T2", "role": "成本测算", "deliverable": "对比改动开销", "depends_on": []},
                ]}}},
                "claim/codex": {"stage": "claim", "result": {"member": "codex", "value": {
                    "choices": ["T1"], "reason": "熟悉状态机",
                    "plan_feedback": "T2 需覆盖前台宿主轮次开销",
                }}},
                "claim/deepseek": {"stage": "claim", "result": {"member": "deepseek", "value": {
                    "choices": ["T2"], "reason": "擅长量化估算",
                }}},
                "revise_plan": {"stage": "revise_plan", "result": {"member": "antigravity", "transport": "host", "value": {
                    "action": "revise",
                    "reason": "采纳 codex 意见，补充前台宿主轮次评估",
                    "tasks": [
                        {"id": "T1", "role": "架构评估", "deliverable": "评估改造边界", "depends_on": []},
                        {"id": "T2", "role": "成本与宿主轮次测算", "deliverable": "对比改动与前台宿主开销", "depends_on": []},
                    ],
                }}},
                "draft/T1": {"stage": "draft", "attempts": [{"member": "codex", "number": 1, "state": "accepted", "transport": "codex-cli"}],
                             "result": {"member": "codex", "value": "T1 初稿：建议按两阶段上线。"}},
                "draft/T2": {"stage": "draft", "attempts": [{"member": "deepseek", "number": 1, "state": "accepted", "transport": "deepseek-cli"}],
                             "result": {"member": "deepseek", "value": "T2 初稿：建议一次性上线以降低切换成本。"}},
                "question/T1": {"stage": "question", "pending": {"to": "codex"},
                                "result": {"member": "deepseek", "value": {
                                    "verdict": "clear",
                                    "quote": "建议按两阶段上线",
                                    "checked": ["检查了 DAG 依赖无环", "核对了兼容旧测试"],
                                    "reason": "已核查上述两项，未发现实质性漏洞",
                                }}},
                "adjudicate/T2": {"stage": "adjudicate",
                                  "pending": {"task": "T2", "trigger": "max_turns", "trigger_reason": "3 轮追问未收敛"},
                                  "result": {"member": "antigravity", "transport": "host", "value": {
                                      "verdict": "conditional_pass",
                                      "reason": "分歧不影响主推荐，可附前提放行",
                                      "conditions": "仅在单次发布窗口大于 2 小时时适用一次性上线",
                                  }}},
                "roundtable_nom/codex": {"stage": "roundtable_nom", "result": {"member": "codex", "value": {
                    "missing_points": ["缺少回滚演练步骤"],
                    "conflicts": [{"id": "C1", "task_a": "T1", "task_b": "T2", "summary": "上线节奏存在冲突"}],
                }}},
                "roundtable_nom/deepseek": {"stage": "roundtable_nom", "result": {"member": "deepseek", "value": {
                    "missing_points": [],
                    "conflicts": [],
                }}},
                "roundtable_debate/C1/codex": {"stage": "roundtable_debate",
                                               "pending": {"conflict_id": "C1", "own_task": "T1", "peer_task": "T2"},
                                               "result": {"member": "codex", "value": {
                                                   "position": "rebut",
                                                   "quote": "建议一次性上线以降低切换成本",
                                                   "patch": "高风险模块仍应灰度分阶段上线",
                                               }}},
                "roundtable_debate/C1/deepseek": {"stage": "roundtable_debate",
                                                  "pending": {"conflict_id": "C1", "own_task": "T2", "peer_task": "T1"},
                                                  "result": {"member": "deepseek", "value": {
                                                      "position": "revise",
                                                      "quote": "建议按两阶段上线",
                                                      "patch": "同意核心状态机分阶段发布，文档同步一次交付",
                                                  }}},
            },
            "roundtable": {
                "missing_points": ["缺少回滚演练步骤"],
                "conflicts": [{"id": "C1", "task_a": "T1", "task_b": "T2", "summary": "上线节奏存在冲突"}],
                "open_disagreements": [{"id": "C1", "task_a": "T1", "task_b": "T2", "summary": "窗口期阈值仍待用户确认"}],
            },
            "seal": {"member": "antigravity", "sha256": "deadbeef"},
        }
        text = team.discussion(state, req)
        for expected in (
            "方案反馈：T2 需覆盖前台宿主轮次开销",
            "方案微调裁决",
            "修订任务方案（revise）",
            "采纳 codex 意见",
            "成本与宿主轮次测算",
            "已核查项",
            "检查了 DAG 依赖无环",
            "核查说明 / 负结果",
            "争议影响裁决 · T2 · antigravity（前台宿主）",
            "达到最大交锋轮次仍未收敛（max_turns）",
            "附条件放行（conditional_pass）",
            "仅在单次发布窗口大于 2 小时时适用一次性上线",
            "五、跨稿圆桌核对与双边交锋",
            "缺少回滚演练步骤",
            "提名冲突：`C1`（T1 ↔ T2）：上线节奏存在冲突",
            "无新增遗漏或跨稿冲突",
            "维持立场并反驳（rebut）",
            "接受冲突并提交补充修订（revise）",
            "未收敛分歧（open_disagreements）",
            "窗口期阈值仍待用户确认",
            "六、独立复核与签收",
        ):
            self.assertIn(expected, text)

        # Verify revise_plan keep + blocked state with block_category rendering.
        blocked_state = {
            "phase": "blocked",
            "block_category": "dispute",
            "reason": "核心争议裁决阻断",
            "jobs": {
                "revise_plan": {"stage": "revise_plan", "result": {"member": "codex", "value": {
                    "action": "keep", "reason": "现有拆解已覆盖关键边界",
                }}},
            },
        }
        blocked_text = team.discussion(blocked_state, req)
        self.assertIn("维持原方案（keep）", blocked_text)
        self.assertIn("争议阻断（dispute）", blocked_text)
        self.assertIn("核心争议裁决阻断", blocked_text)

    def test_host_turn_and_submit_host_for_revise_plan_and_adjudicate(self):
        import io
        from contextlib import redirect_stdout
        import team_engine

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "source"
            source.mkdir()
            for name in team.RUNTIME_FILES:
                (source / name).write_text("# test\n", encoding="utf-8")
            runs = root / "runs"
            plan_file = root / "plan.json"
            plan_file.write_text(json.dumps({"tasks": [
                {"id": "T1", "role": "方案分析", "deliverable": "对比优劣", "depends_on": []}
            ]}, ensure_ascii=False), encoding="utf-8")

            with patch.object(team, "RUNS", runs), \
                    patch.object(team, "SOURCE", source), \
                    patch.object(team, "register"), \
                    patch.object(team, "detect_initiator", return_value="antigravity"), \
                    patch.object(team, "desktop_deepseek_model", return_value=None):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["start", "--topic", "测试 P1 前台宿主", "--plan-file", str(plan_file)])
                run_path = Path(buf.getvalue().strip())
                run_id = run_path.name
                req = team.read(run_path / "request.json")
                status = team.read(run_path / "status.json")

                # 1. Pause at revise_plan -> host-turn reports expected_format=json -> submit-host resumes.
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("revise_plan", "revise_plan", {
                    "tasks": status["jobs"]["plan"]["result"]["value"]["tasks"],
                    "feedback": [{"member": "codex", "plan_feedback": "补充风险边界"}],
                })
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["host-turn", run_id])
                turn = json.loads(buf.getvalue())
                self.assertEqual(turn["stage"], "revise_plan")
                self.assertEqual(turn["expected_format"], "json")

                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--text", json.dumps(
                        {"action": "keep", "reason": "当前分工已覆盖风险边界"}, ensure_ascii=False
                    )])
                kicked.assert_called_once_with(run_path)
                res = json.loads(buf.getvalue())
                self.assertEqual(res["phase"], "running")
                self.assertEqual(res["job"], "revise_plan")

                # 2. Pause at adjudicate/T1 -> submit-host with conditional_pass resumes.
                status = team.read(run_path / "status.json")
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("adjudicate/T1", "adjudicate", {
                    "task": {"id": "T1", "role": "方案分析", "deliverable": "对比优劣"},
                    "trigger": "max_turns",
                    "trigger_reason": "3 轮追问未收敛",
                    "turn": 3,
                    "draft": "初稿内容",
                    "dialogue": [],
                    "author": "codex",
                    "challenger": "deepseek",
                })
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["host-turn", run_id])
                turn = json.loads(buf.getvalue())
                self.assertEqual(turn["stage"], "adjudicate")
                self.assertEqual(turn["expected_format"], "json")

                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--text", json.dumps({
                        "verdict": "conditional_pass",
                        "reason": "仅涉及次要前提，不影响主方案",
                        "conditions": "需在终稿注明前置约束",
                    }, ensure_ascii=False)])
                kicked.assert_called_once_with(run_path)
                res = json.loads(buf.getvalue())
                self.assertEqual(res["phase"], "running")
                self.assertEqual(res["job"], "adjudicate/T1")

                # 3. Pause at adjudicate/T2 -> submit-host accepts verdict=block and resumes worker to settle dispute block.
                status = team.read(run_path / "status.json")
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("adjudicate/T2", "adjudicate", {
                    "task": {"id": "T2", "role": "成本分析", "deliverable": "对比开销"},
                    "trigger": "resolve_block",
                    "trigger_reason": "核心假设失效",
                    "turn": 1,
                    "draft": "初稿内容",
                    "dialogue": [],
                    "author": "codex",
                    "challenger": "deepseek",
                })
                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--text", json.dumps({
                        "verdict": "block",
                        "reason": "核心前提被证伪，主结论无法成立",
                    }, ensure_ascii=False)])
                kicked.assert_called_once_with(run_path)
                res = json.loads(buf.getvalue())
                self.assertEqual(res["phase"], "running")
                self.assertEqual(res["job"], "adjudicate/T2")

                # 4. Pause at adjudicate/T3 -> host refusal {"blocked": ...} terminates immediately with block_category=dispute.
                status = team.read(run_path / "status.json")
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("adjudicate/T3", "adjudicate", {
                    "task": {"id": "T3", "role": "风险核查", "deliverable": "评估边界"},
                    "trigger": "resolve_block",
                    "trigger_reason": "关键约束缺失",
                    "turn": 1,
                    "draft": "初稿内容",
                    "dialogue": [],
                    "author": "codex",
                    "challenger": "deepseek",
                })
                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--text", json.dumps({
                        "blocked": "关键输入前提缺失，无法继续裁决",
                    }, ensure_ascii=False)])
                kicked.assert_not_called()
                blocked = json.loads(buf.getvalue())
                self.assertEqual(blocked["phase"], "blocked")
                self.assertEqual(blocked["block_category"], "dispute")
                self.assertIn("争议阻断（dispute）", (run_path / "discussion.md").read_text(encoding="utf-8"))
                self.assertIn("关键输入前提缺失", (run_path / "report.md").read_text(encoding="utf-8"))

    def test_runtime_files_includes_team_deliberate_and_submit_packages_it(self):
        self.assertIn("team_deliberate.py", team.RUNTIME_FILES)
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / "source"
            source.mkdir()
            for name in team.RUNTIME_FILES:
                (source / name).write_text("# test\n", encoding="utf-8")
            with patch.object(team, "RUNS", Path(work) / "runs"), \
                    patch.object(team, "SOURCE", source), \
                    patch.object(team, "register"):
                directory = team.submit({"topic": "V2 打包", "input": "材料"})
                self.assertTrue((directory / "runtime" / "team_deliberate.py").is_file())

    def test_cli_v2_flags_and_timeout_backward_compatibility(self):
        captured = []

        def fake_submit(request, *, wait_pid=None, initial_plan=None):
            captured.append((request, initial_plan))
            return Path("/tmp/fake-v2-run")

        with patch.object(team, "detect_initiator", return_value="codex"), \
                patch.object(team, "submit", side_effect=fake_submit), \
                patch.object(team, "desktop_deepseek_model", return_value=None):
            # 1. split defaults to 180s and omits V2 keys when not provided.
            team.main(["start", "--topic", "兼容分稿"])
            req_split, _ = captured.pop()
            self.assertEqual(req_split["timeout_seconds"], 180)
            self.assertNotIn("mode", req_split)

            # 2. deliberate defaults to 120s and parses CSV/JSON/key=value/repeatable V2 flags.
            team.main([
                "start", "--topic", "V2 研讨", "--mode", "deliberate", "--gate", "two_way",
                "--scoring-dims", "成本,风险",
                "--weights", "成本=3,风险=1",
                "--hard-constraints", "不中断服务",
                "--hard-constraints", "不增额外密钥",
                "--revisit-triggers", "错误率 > 1%;延迟翻倍",
                "--budget-calls", "14",
                "--wall-clock", "600",
                "--no-unreviewed-two-way-pilot",
            ])
            req_delib, _ = captured.pop()
            self.assertEqual(req_delib["mode"], "deliberate")
            self.assertEqual(req_delib["gate"], "two_way")
            self.assertEqual(req_delib["timeout_seconds"], 120)
            self.assertEqual(req_delib["scoring_dims"], ["成本", "风险"])
            self.assertEqual(req_delib["weights"], {"成本": 3.0, "风险": 1.0})
            self.assertEqual(req_delib["hard_constraints"], ["不中断服务", "不增额外密钥"])
            self.assertEqual(req_delib["revisit_triggers"], ["错误率 > 1%", "延迟翻倍"])
            self.assertEqual(req_delib["budget_calls"], 14)
            self.assertEqual(req_delib["wall_clock_seconds"], 600)
            self.assertIs(req_delib["allow_unreviewed_two_way_pilot"], False)

            # 3. hybrid defaults to 120s and explicit --timeout overrides.
            team.main([
                "start", "--topic", "混合模式", "--mode", "hybrid",
                "--hybrid-subtopics", "路由冲突子议题",
                "--timeout", "95",
                "--allow-unreviewed-two-way-pilot",
            ])
            req_hyb, _ = captured.pop()
            self.assertEqual(req_hyb["mode"], "hybrid")
            self.assertEqual(req_hyb["timeout_seconds"], 95)
            self.assertEqual(req_hyb["hybrid_subtopics"], ["路由冲突子议题"])
            self.assertIs(req_hyb["allow_unreviewed_two_way_pilot"], True)

            # 4. Positional comma/semicolon-separated --weights zipped with --scoring-dims.
            team.main([
                "start", "--topic", "位置权重", "--mode", "deliberate",
                "--scoring-dims", "feasibility,risk,cost",
                "--weights", "0.4,0.4,0.2",
            ])
            req_pos, _ = captured.pop()
            self.assertEqual(req_pos["weights"], {"feasibility": 0.4, "risk": 0.4, "cost": 0.2})

            team.main([
                "start", "--topic", "分号位置权重", "--mode", "deliberate",
                "--scoring-dims", "a,b",
                "--weights", "0.7;0.3",
            ])
            req_semi, _ = captured.pop()
            self.assertEqual(req_semi["weights"], {"a": 0.7, "b": 0.3})

            for bad_argv in (
                ["start", "--topic", "缺维度", "--mode", "deliberate", "--weights", "0.5,0.5"],
                ["start", "--topic", "数量不匹配", "--mode", "deliberate", "--scoring-dims", "a,b", "--weights", "0.4,0.4,0.2"],
                ["start", "--topic", "非正权重", "--mode", "deliberate", "--scoring-dims", "a,b", "--weights", "0,1"],
            ):
                with self.assertRaises(SystemExit) as bad_w:
                    team.main(bad_argv)
                self.assertEqual(bad_w.exception.code, 1)

            # 5. Invalid V2 config fails fast (exit code 1) before submit().
            with self.assertRaises(SystemExit) as bad_hyb:
                team.main(["start", "--topic", "非法参数", "--mode", "split", "--hybrid-subtopics", "S1"])
            self.assertEqual(bad_hyb.exception.code, 1)
            with self.assertRaises(SystemExit) as bad_members:
                team.main(["start", "--topic", "人数不足", "--mode", "deliberate", "--members", "codex,claude"])
            self.assertEqual(bad_members.exception.code, 1)

    def test_antigravity_host_vs_cli_initiator_in_deliberate_mode(self):
        captured = []

        def fake_submit(request, *, wait_pid=None, initial_plan=None):
            captured.append(request)
            return Path("/tmp/fake-v2-host")

        with patch.object(team, "detect_initiator", return_value="antigravity"), \
                patch.object(team, "submit", side_effect=fake_submit), \
                patch.object(team, "hud", side_effect=AssertionError("HUD should not be probed")), \
                patch.object(team, "desktop_deepseek_model", return_value=None):
            team.main(["start", "--topic", "前台主持研讨", "--mode", "deliberate"])
            req_host = captured.pop()
            self.assertTrue(req_host.get("host_initiator"))
            self.assertEqual(req_host["initiator"], "antigravity")
            self.assertEqual(req_host["reviewer"], "claude")
            self.assertEqual(req_host["members"], ["antigravity", "codex", "claude", "deepseek", "qoder"])
            self.assertEqual(req_host["timeout_seconds"], 120)

            team.main(["start", "--topic", "纯CLI研讨", "--mode", "deliberate", "--initiator", "codex"])
            req_cli = captured.pop()
            self.assertNotIn("host_initiator", req_cli)
            self.assertEqual(req_cli["initiator"], "codex")
            self.assertEqual(req_cli["members"], ["codex", "claude", "deepseek", "qoder"])

    def test_host_turn_and_submit_host_for_deliberate_stages(self):
        import io
        from contextlib import redirect_stdout
        import team_engine

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "source"
            source.mkdir()
            for name in team.RUNTIME_FILES:
                (source / name).write_text("# test\n", encoding="utf-8")
            runs = root / "runs"
            freeze_file = root / "freeze.json"
            freeze_file.write_text(json.dumps({
                "decision_question": "是否升级 V2",
                "hard_constraints": ["不中断"],
                "scoring_dims": ["成本", "风险"],
                "weights": {"成本": 1, "风险": 1},
                "gate": "one_way",
                "revisit_triggers": ["错误率 > 1%"],
            }, ensure_ascii=False), encoding="utf-8")
            bad_split_plan = root / "split-plan.json"
            bad_split_plan.write_text('{"tasks":[{"id":"T1","role":"r","deliverable":"d","depends_on":[]}]}', encoding="utf-8")

            with patch.object(team, "RUNS", runs), \
                    patch.object(team, "SOURCE", source), \
                    patch.object(team, "register"), \
                    patch.object(team, "detect_initiator", return_value="antigravity"), \
                    patch.object(team, "desktop_deepseek_model", return_value=None):
                # Mismatched split plan file rejected in deliberate mode.
                with self.assertRaises(SystemExit) as bad_exit:
                    team.main(["start", "--topic", "测试", "--mode", "deliberate", "--plan-file", str(bad_split_plan)])
                self.assertEqual(bad_exit.exception.code, 1)

                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["start", "--topic", "测试", "--mode", "deliberate", "--plan-file", str(freeze_file)])
                run_path = Path(buf.getvalue().strip())
                run_id = run_path.name
                status = team.read(run_path / "status.json")
                self.assertIn("freeze_issue", status["jobs"])
                self.assertEqual(status["jobs"]["freeze_issue"]["result"]["transport"], "host")

                req = team.read(run_path / "request.json")
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("select_disagreements", "select_disagreements", {
                    "candidate_disagreements": [{"id": "D1", "summary": "分歧1"}],
                    "max_select": 2,
                })
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["host-turn", run_id])
                turn = json.loads(buf.getvalue())
                self.assertEqual(turn["stage"], "select_disagreements")
                self.assertEqual(turn["expected_format"], "json")

                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--text", json.dumps({"selected_ids": ["D1"], "rationale": "影响排序"})])
                kicked.assert_called_once_with(run_path)
                self.assertEqual(json.loads(buf.getvalue())["job"], "select_disagreements")

                # Simulate deliberate seal pause and submit-host returning seal_status.
                status = team.read(run_path / "status.json")
                adr_md = "# ADR\n\n条件签收正文。\n"
                sha = team_engine.digest(adr_md)
                synth_val = {
                    "chosen_route": "P1",
                    "seal_intent": "conditional_seal",
                    "deviation_rationale": "条件豁免",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                    "open_disagreements": [],
                    "rollback_plan": "一键回滚",
                    "revisit_triggers": ["错误率 > 1%"],
                    "override_v_codes": ["V1"],
                    "residual_risk": "部分未测",
                    "owner": "antigravity",
                    "reopen_trigger": "7 天复测",
                    "adr_markdown": adr_md,
                }
                status["jobs"]["synthesize/1"] = {"stage": "synthesize", "attempts": [], "result": {"member": "antigravity", "value": synth_val}}
                status["review"] = {"round": 1, "member": "claude", "verdict": "revise", "sha256": sha, "reason": "V1 豁免"}
                status["deliberate"] = {
                    "mode": "deliberate",
                    "gate": "one_way",
                    "escalated": True,
                    "frozen": status["jobs"]["freeze_issue"]["result"]["value"],
                    "stage2_matrix": {"top1": "P1"},
                    "stage4_analysis": {"top1": "P1", "weights": {"成本": 0.5, "风险": 0.5}, "sensitivity": {}, "missing_evidence": []},
                    "open_disagreements": [],
                    "seal_status": "conditional_seal",
                    "route_verified": True,
                    "last_failed_v_codes": ["V1"],
                }
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("seal", "seal", {
                    "candidate": adr_md, "sha256": sha, "seal_type": "conditional_seal",
                    "reviewer": "claude", "review": status["review"],
                })
                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--text", json.dumps({"publish": True, "sha256": sha, "seal_type": "conditional_seal"})])
                kicked.assert_not_called()
                done = json.loads(buf.getvalue())
                self.assertEqual(done["phase"], "completed")
                self.assertEqual(done["seal_status"], "conditional_seal")

    def test_materialize_terminal_all_four_seal_types_and_sha256_mismatch(self):
        for seal_type in ("seal", "conditional_seal", "limited_pilot", "deferred"):
            with tempfile.TemporaryDirectory() as work:
                d = Path(work)
                adr_md = f"# ADR ({seal_type})\n\n正文内容。\n"
                sha = hashlib.sha256(adr_md.encode("utf-8")).hexdigest()
                (d / "request.json").write_text(json.dumps({"mode": "deliberate", "members": ["codex", "deepseek", "qoder", "claude"]}), encoding="utf-8")
                state = {
                    "phase": "completed",
                    "report_sha256": sha,
                    "jobs": {
                        "synthesize/1": {"stage": "synthesize", "result": {"member": "codex", "value": {"adr_markdown": adr_md}}},
                    },
                    "review": {"round": 1, "member": "claude", "verdict": "revise" if seal_type != "seal" else "pass", "sha256": sha, "reason": "核验"},
                    "seal": {"member": "codex", "sha256": sha, "seal_type": seal_type, "publish": seal_type != "deferred"},
                    "deliberate": {"mode": "deliberate", "seal_status": seal_type},
                }
                team.materialize_terminal(d, state)
                self.assertEqual((d / "report.md").read_text(encoding="utf-8"), adr_md)
                self.assertTrue((d / "discussion.md").is_file())

                # Tampering any of the 4 SHA-256 sources must raise ValueError!
                for field in ("report", "review", "seal"):
                    bad = json.loads(json.dumps(state))
                    if field == "report":
                        bad["report_sha256"] = "tampered"
                    elif field == "review":
                        bad["review"]["sha256"] = "tampered"
                    else:
                        bad["seal"]["sha256"] = "tampered"
                    with self.assertRaisesRegex(ValueError, "校验失败"):
                        team.materialize_terminal(d, bad)

    def test_discussion_renders_deliberate_and_hybrid_transcripts(self):
        req_delib = {
            "mode": "deliberate",
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
            "host_initiator": True,
            "member_config": {"antigravity": {"transport": "host"}},
        }
        pre_reveal_state = {
            "phase": "running",
            "deliberate": {
                "mode": "deliberate",
                "anonymization_revealed": False,
                "anonymization": {"P1": "codex"},
                "lineage": {"P1": {"id": "P1", "root_authors": ["codex"], "derived_from_baseline": False}},
                "proposals": {"P1": {"title": "异步方案", "core_mechanism": "事件流", "alternatives_considered": [{"name": "A", "rejection_reason": "高成本"}]}},
            },
            "jobs": {},
        }
        pre_txt = team.discussion(pre_reveal_state, req_delib)
        self.assertIn("匿名封存中", pre_txt)
        self.assertNotIn("提出者：codex", pre_txt)

        post_state = {
            "phase": "completed",
            "deliberate": {
                "mode": "deliberate",
                "anonymization_revealed": True,
                "frozen": {"decision_question": "架构选型", "gate": "one_way", "weights": {"成本": 1.0}, "hard_constraints": ["C1"], "revisit_triggers": ["R1"]},
                "lineage": {
                    "P1": {"id": "P1", "root_authors": ["codex"], "derived_from": [], "derived_from_baseline": False},
                    "V2": {"id": "V2", "root_authors": ["codex", "qoder"], "derived_from": ["P1"], "derived_from_baseline": False},
                },
                "proposals": {
                    "P1": {"title": "异步方案", "core_mechanism": "事件流", "alternatives_considered": [{"name": "A", "rejection_reason": "高成本"}]},
                    "V2": {"title": "改进异步方案", "core_mechanism": "自适应事件流", "alternatives_considered": [{"name": "A", "rejection_reason": "高成本"}]},
                },
                "stage2_matrix": {"ranking": ["P1"], "score_spread": 0.0, "candidates": {"P1": {"weighted_score": 8.5, "rater_count": 3, "steelmans": []}}},
                "stage3": {"branch": "full_refactor", "v2_retained": True, "v2_id": "V2", "refactor_author": "qoder", "premortem_author": "deepseek", "premortem": {"failure_chains": [{"severity": "high", "chain": "队列积压", "trigger_condition": "超时", "stop_loss_action": "降级"}]}},
                "stage4_analysis": {"sensitivity": {"perturbation_pct": 20, "rank_stable": True}, "missing_evidence": []},
                "gate_b": {f"V{i}": {"status": "pass", "evidence": "ok"} for i in range(1, 6)},
                "seal_status": "seal",
            },
            "seal": {"member": "antigravity", "sha256": "deadbeef", "seal_type": "seal"},
            "jobs": {},
        }
        post_txt = team.discussion(post_state, req_delib)
        for expected in ("提出者：codex", "Stage 2", "事前验尸", "V1", "deadbeef"):
            self.assertIn(expected, post_txt)
        # V2 must be rendered under Stage 3, NOT Stage 1!
        s1_idx = post_txt.index("### 一、匿名候选方案与谱系（Stage 1）")
        s2_idx = post_txt.index("### 二、匿名批量盲评与离散度（Stage 2）")
        s3_idx = post_txt.index("### 三、条件重构与事前验尸（Stage 3）")
        v2_heading_idx = post_txt.index("#### V2 · 改进异步方案")
        self.assertGreater(v2_heading_idx, s3_idx)
        self.assertNotIn("#### V2", post_txt[s1_idx:s2_idx])

        req_hybrid = dict(req_delib, mode="hybrid")
        hyb_state = {
            "phase": "completed",
            "deliberate": {"mode": "hybrid", "escalated": True, "subtopic": "缓存冲突", "trigger_source": "roundtable_conflict"},
            "seal": {"member": "antigravity", "sha256": "cafebabe", "seal_type": "seal"},
            "jobs": {
                "hybrid/review/1": {
                    "stage": "review",
                    "result": {"member": "claude", "value": {"verdict": "pass", "reason": "hybrid 主复核通过"}},
                },
                "review_substitute/1": {
                    "stage": "review_substitute",
                    "result": {"member": "deepseek", "value": {"verdict": "revise", "reason": "替补复核要求补回滚"}},
                },
                "hybrid/review_substitute/1": {
                    "stage": "review_substitute",
                    "result": {"member": "qoder", "value": {"verdict": "pass", "reason": "混合替补复核通过"}},
                },
            },
        }
        hyb_txt = team.discussion(hyb_state, req_hybrid)
        self.assertIn("局部升级决策研讨（hybrid）", hyb_txt)
        self.assertIn("缓存冲突", hyb_txt)
        for expected in (
            "hybrid/review/1",
            "hybrid 主复核通过",
            "review_substitute/1",
            "替补复核要求补回滚",
            "hybrid/review_substitute/1",
            "混合替补复核通过",
        ):
            self.assertIn(expected, hyb_txt)

    def test_discussion_handles_malformed_review_values_and_nondict_jobs_safely(self):
        req_hybrid = {
            "mode": "hybrid",
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
            "host_initiator": True,
            "member_config": {"antigravity": {"transport": "host"}},
        }
        malformed_state = {
            "phase": "completed",
            "deliberate": {"mode": "hybrid", "escalated": True, "subtopic": "异常载荷", "trigger_source": "roundtable_conflict"},
            "seal": {"member": "antigravity", "sha256": "cafebabe", "seal_type": "seal"},
            "jobs": {
                "hybrid/review/1": {"stage": "review", "result": {"member": "claude", "value": "raw-string-value"}},
                "hybrid/review/2": {"stage": "review", "result": {"member": "claude", "value": ["a", "b"]}},
                "hybrid/review/3": {"stage": "review", "result": {"member": "claude", "value": {"verdict": ["bad"], "findings": "单条非列表发现", "reason": "容错通过"}}},
                "hybrid/review/4": {"stage": "review", "result": {"member": "claude", "value": None}},
                "hybrid/review/5": {"stage": "review", "result": None},
                "hybrid/review/6": "non-dict-job",
            },
        }
        txt = team.discussion(malformed_state, req_hybrid)
        self.assertIn("hybrid/review/1", txt)
        self.assertIn("raw-string-value", txt)
        self.assertIn("hybrid/review/2", txt)
        self.assertIn("hybrid/review/3", txt)
        self.assertIn("单条非列表发现", txt)
        self.assertIn("容错通过", txt)
        self.assertIn("hybrid/review/4", txt)
        self.assertNotIn("hybrid/review/6", txt)

    def test_submit_host_handles_gate_a_blocked_cleanly_without_traceback(self):
        # Probe 6a (Finding 4): Blocked raised in verify_pre_seal/finalize_seal during submit-host
        # must cleanly mark run blocked(dispute) without an unhandled traceback.
        import io
        from contextlib import redirect_stdout
        import team_engine

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "source"
            source.mkdir()
            for name in team.RUNTIME_FILES:
                (source / name).write_text("# test\n", encoding="utf-8")
            runs = root / "runs"
            freeze_file = root / "freeze.json"
            freeze_file.write_text(json.dumps({
                "decision_question": "是否升级 V2",
                "hard_constraints": ["不中断"],
                "scoring_dims": ["成本", "风险"],
                "weights": {"成本": 1, "风险": 1},
                "gate": "one_way",
                "revisit_triggers": ["错误率 > 1%"],
            }, ensure_ascii=False), encoding="utf-8")

            with patch.object(team, "RUNS", runs), \
                    patch.object(team, "SOURCE", source), \
                    patch.object(team, "register"), \
                    patch.object(team, "detect_initiator", return_value="antigravity"), \
                    patch.object(team, "desktop_deepseek_model", return_value=None):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["start", "--topic", "测试 Gate A 阻塞", "--mode", "deliberate", "--plan-file", str(freeze_file)])
                run_path = Path(buf.getvalue().strip())
                run_id = run_path.name
                status = team.read(run_path / "status.json")
                req = team.read(run_path / "request.json")
                adr_md = "# ADR\n\n缺少 rollback_plan 应由门 A 拦截。\n"
                sha = team_engine.digest(adr_md)
                status["jobs"]["synthesize/1"] = {
                    "stage": "synthesize",
                    "attempts": [],
                    "result": {"member": "antigravity", "value": {
                        "chosen_route": "P1", "seal_intent": "seal", "deviation_rationale": "",
                        "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                        "open_disagreements": [], "rollback_plan": "", "revisit_triggers": ["错误率 > 1%"],
                        "adr_markdown": adr_md,
                    }},
                }
                status["review"] = {"round": 1, "member": "claude", "verdict": "pass", "sha256": sha, "reason": "ok"}
                status["deliberate"] = {
                    "mode": "deliberate", "gate": "one_way", "escalated": True,
                    "frozen": status["jobs"]["freeze_issue"]["result"]["value"],
                    "stage2_matrix": {"top1": "P1"},
                    "stage4_analysis": {"top1": "P1", "weights": {"成本": 0.5, "风险": 0.5}, "sensitivity": {}, "missing_evidence": []},
                    "open_disagreements": [], "seal_status": "seal", "route_verified": True, "last_failed_v_codes": [],
                }
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("seal", "seal", {
                    "candidate": adr_md, "sha256": sha, "seal_type": "seal",
                    "reviewer": "claude", "review": status["review"],
                })
                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main(["submit-host", run_id, "--text", json.dumps({"publish": True, "sha256": sha, "seal_type": "seal"})])
                kicked.assert_not_called()
                blocked = json.loads(buf.getvalue())
                self.assertEqual(blocked["phase"], "blocked")
                self.assertEqual(blocked["block_category"], "dispute")
                self.assertIn("rollback_plan", blocked["reason"])
                self.assertEqual(team.read(run_path / "status.json")["phase"], "blocked")
                self.assertIn("门 A", (run_path / "report.md").read_text(encoding="utf-8"))

                # Direct EngineBlocked raised from CLI path must exit cleanly with code 1 (no raw traceback).
                with patch.object(team_engine, "submit_host_turn", side_effect=team_engine.Blocked("直接阻断测试", category="dispute")):
                    with self.assertRaises(SystemExit) as sys_exc:
                        team.main(["submit-host", run_id, "--text", "{}"])
                    self.assertEqual(sys_exc.exception.code, 1)

    def test_discussion_and_render_deliberate_survive_all_malformed_probe2_shapes(self):
        # Probe 4 (Finding 6) & e8830a54 Probes 2/2b: non-dict jobs, bad weights, null/non-dict values, unhashable verdicts.
        req_delib = {
            "mode": "deliberate",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "member_config": {"codex": None},
        }
        for bad_jobs in (None, [], "bad", 123):
            out = team.discussion({"phase": "blocked", "jobs": bad_jobs, "deliberate": {"mode": "deliberate"}}, req_delib)
            self.assertIn("团队协作与讨论全过程记录", out)

        delib_malformed = {
            "mode": "deliberate",
            "phase": "completed",
            "deliberate": {
                "mode": "deliberate",
                "anonymization_revealed": True,
                "frozen": {"decision_question": "Q", "gate": "one_way", "weights": {"w1": "bad_float"}, "hard_constraints": "bad", "revisit_triggers": None},
                "proposals": {"P1": "bad_prop"},
                "lineage": {"P1": "bad_lin"},
                "stage1_convergence": "bad",
                "stage2_matrix": {"ranking": ["P1"], "candidates": {"P1": {"steelmans": ["str_sm"]}}},
                "open_disagreements": [{"id": ["unhashable"], "summary": "s"}, "plain"],
                "selected_disagreements": [{"id": ["unhashable2"], "summary": "s2"}],
                "stage3": {"branch": "full_refactor", "v2_retained": True, "v2_id": "V2", "premortem": {"failure_chains": ["bad_chain"]}},
                "stage4_analysis": {"sensitivity": "bad", "missing_evidence": "bad"},
                "gate_b": {"V1": "bad_gb"},
                "overridden_v_codes": "bad",
            },
            "seal": "bad_seal",
            "jobs": {
                "review/1": {"stage": "review", "result": None},
                "review/2": {"stage": "review", "result": {"member": "claude", "value": "bad_str"}},
                "review/3": "no result",
            },
        }
        out_delib = team.discussion(delib_malformed, req_delib)
        self.assertNotIn("review/1", out_delib)
        self.assertIn("review/2", out_delib)
        self.assertIn("bad_str", out_delib)
        self.assertIn("w1=bad_float", out_delib)

        split_malformed = {
            "phase": "completed",
            "seal": {"member": "codex", "sha256": "abc"},
            "jobs": {
                "draft/T1": {"stage": "draft", "attempts": None},
                "claim/codex": {"stage": "claim", "result": {"member": "codex", "value": {"choices": [{"id": "T1"}], "reason": "ok"}}},
                "question/T1": {"stage": "question", "pending": None, "result": {"member": "deepseek", "value": {"verdict": ["bad"], "reason": "r"}}},
                "adjudicate/T2": {"stage": "adjudicate", "pending": None, "result": {"member": "codex", "value": "str_val"}},
                "roundtable_nom/codex": {"stage": "roundtable_nom", "result": {"member": "codex", "value": "str_val"}},
                "roundtable_debate/C1/codex": {"stage": "roundtable_debate", "pending": None, "result": {"member": "codex", "value": {"position": ["bad"]}}},
                "seal": {"stage": "seal", "result": None},
            },
        }
        out_split = team.discussion(split_malformed, {"mode": "split", "members": ["codex", "deepseek", "claude"], "initiator": "codex", "reviewer": "claude"})
        self.assertIn("最终签收", out_split)
        self.assertIn("str_val", out_split)

    def test_submit_host_conditional_seal_override_mismatch_no_corruption(self):
        # Probe N1: mismatched override_v_codes on host conditional_seal must fail cleanly
        # before mutating status.json / events.jsonl / host-turn.json, and recover on retry.
        import io
        from contextlib import redirect_stdout
        import team_deliberate
        import team_engine

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "source"
            source.mkdir()
            for name in team.RUNTIME_FILES:
                (source / name).write_text("# test\n", encoding="utf-8")
            runs = root / "runs"
            freeze_file = root / "freeze.json"
            freeze_file.write_text(json.dumps({
                "decision_question": "是否启用条件豁免",
                "hard_constraints": ["不中断"],
                "scoring_dims": ["成本", "风险"],
                "weights": {"成本": 1, "风险": 1},
                "gate": "one_way",
                "revisit_triggers": ["错误率 > 1%"],
            }, ensure_ascii=False), encoding="utf-8")

            with patch.object(team, "RUNS", runs), \
                    patch.object(team, "SOURCE", source), \
                    patch.object(team, "register"), \
                    patch.object(team, "detect_initiator", return_value="antigravity"), \
                    patch.object(team, "desktop_deepseek_model", return_value=None):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    team.main(["start", "--topic", "测试 N1 host conditional_seal", "--mode", "deliberate", "--plan-file", str(freeze_file)])
                run_path = Path(buf.getvalue().strip())
                run_id = run_path.name
                status = team.read(run_path / "status.json")
                req = team.read(run_path / "request.json")
                adr_md = "# ADR N1\n\n条件豁免 V1。\n"
                sha = team_engine.digest(adr_md)
                status["jobs"]["synthesize/1"] = {
                    "stage": "synthesize",
                    "attempts": [],
                    "result": {"member": "antigravity", "value": {
                        "chosen_route": "P1", "seal_intent": "conditional_seal",
                        "override": True, "override_v_codes": ["V1"],
                        "residual_risk": "部分压测待补", "owner": "antigravity", "reopen_trigger": "7天复测",
                        "deviation_rationale": "",
                        "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                        "open_disagreements": [], "rollback_plan": "立即回滚",
                        "revisit_triggers": ["错误率 > 1%"], "adr_markdown": adr_md,
                    }},
                }
                status["review"] = {"round": 1, "member": "claude", "verdict": "revise", "sha256": sha, "reason": "V1 缺压测"}
                status["deliberate"] = {
                    "mode": "deliberate", "gate": "one_way", "escalated": True,
                    "frozen": status["jobs"]["freeze_issue"]["result"]["value"],
                    "stage2_matrix": {"top1": "P1"},
                    "stage4_analysis": {"top1": "P1", "weights": {"成本": 0.5, "风险": 0.5}, "sensitivity": {}, "missing_evidence": []},
                    "open_disagreements": [], "seal_status": "conditional_seal",
                    "route_verified": True, "last_failed_v_codes": ["V1"], "overridden_v_codes": ["V1"],
                }
                engine_team = team_engine.Team(run_path, req, status)
                engine_team.pause_for_host("seal", "seal", {
                    "candidate": adr_md, "sha256": sha, "seal_type": "conditional_seal",
                    "reviewer": "claude", "review": status["review"],
                })

                pre_status_text = (run_path / "status.json").read_text(encoding="utf-8")
                pre_events_text = (run_path / "events.jsonl").read_text(encoding="utf-8")
                self.assertTrue((run_path / "host-turn.json").is_file())

                # 1. Mismatched override_v_codes=["V2"] (with and without override=True) must fail with zero disk mutation
                for bad_payload in (
                    {"publish": True, "sha256": sha, "seal_type": "conditional_seal", "override": True, "override_v_codes": ["V2"]},
                    {"publish": True, "sha256": sha, "seal_type": "conditional_seal", "override_v_codes": ["V2"]},
                ):
                    with self.assertRaises(ValueError):
                        team_engine.submit_host_turn(run_path, json.dumps(bad_payload))
                    self.assertEqual((run_path / "status.json").read_text(encoding="utf-8"), pre_status_text)
                    self.assertEqual((run_path / "events.jsonl").read_text(encoding="utf-8"), pre_events_text)
                    self.assertTrue((run_path / "host-turn.json").is_file())
                    snap = team.read(run_path / "status.json")
                    self.assertEqual(snap["phase"], "awaiting_host")
                    self.assertEqual(snap["awaiting"]["job"], "seal")
                    self.assertNotIn("result", snap["jobs"]["seal"])

                # 2. Even if finalize_seal raises ValueError directly, submit_host_turn must NOT corrupt status.json
                with patch.object(team_deliberate, "finalize_seal", side_effect=ValueError("simulated finalize failure")):
                    with self.assertRaises(ValueError):
                        team_engine.submit_host_turn(
                            run_path,
                            json.dumps({"publish": True, "sha256": sha, "seal_type": "conditional_seal", "override": True, "override_v_codes": ["V1"]}),
                        )
                self.assertEqual((run_path / "status.json").read_text(encoding="utf-8"), pre_status_text)
                self.assertEqual((run_path / "events.jsonl").read_text(encoding="utf-8"), pre_events_text)
                self.assertTrue((run_path / "host-turn.json").is_file())

                # 3. Retry with matching override_v_codes=["V1"] succeeds cleanly via CLI submit-host
                buf = io.StringIO()
                with patch.object(team, "resume") as kicked, redirect_stdout(buf):
                    team.main([
                        "submit-host", run_id, "--text",
                        json.dumps({"publish": True, "sha256": sha, "seal_type": "conditional_seal", "override": True, "override_v_codes": ["V1"]}),
                    ])
                kicked.assert_not_called()
                done = json.loads(buf.getvalue())
                self.assertEqual(done["phase"], "completed")
                self.assertEqual(done["seal_status"], "conditional_seal")
                final_status = team.read(run_path / "status.json")
                self.assertEqual(final_status["phase"], "completed")
                self.assertEqual(final_status["deliberate"]["seal_status"], "conditional_seal")
                self.assertEqual(final_status["deliberate"]["overridden_v_codes"], ["V1"])
                self.assertFalse((run_path / "host-turn.json").exists())


if __name__ == "__main__":
    unittest.main()
