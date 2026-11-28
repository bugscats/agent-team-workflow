import sys as _sys
from pathlib import Path as _Path
_SCRIPTS_DIR = str(_Path(__file__).resolve().parent.parent / 'scripts')
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import team_deliberate as delib
import team_engine as engine


def make_proposal(tag, *, mech=None, alt="淘汰备选X", reason="复杂度过高且不可逆"):
    mech = mech or f"采用{tag}核心机制进行分层调度"
    return {
        "title": f"{tag} 候选方案",
        "core_mechanism": mech,
        "summary": f"{tag} 方案通过结构化分层与显式约束实现目标。",
        "implementation_plan": [f"{tag} 步骤1：建立边界", f"{tag} 步骤2：灰度验证"],
        "alternatives_considered": [{"name": alt, "rejection_reason": reason}],
        "key_assumptions": [f"{tag} 假设：接口保持稳定"],
        "cost_estimate": f"{tag} 预计开发 3 人日",
        "failure_modes": [f"{tag} 失败情形：依赖超时"],
        "exit_path": f"{tag} 退出路径：切回原静态配置",
        "evidence_anchors": [f"{tag} 证据：压测基线第 1 节"],
        "applicable_conditions": f"{tag} 适用中等并发",
    }


def make_gate_b(status="pass", failed=(), unverified=()):
    gb = {}
    for code in delib.V_CODES:
        if code in failed:
            gb[code] = {"status": "fail", "evidence": f"{code} 缺少可核验证据锚点"}
        elif code in unverified:
            gb[code] = {"status": "unverified", "evidence": f"{code} 待替补席独立核验"}
        else:
            gb[code] = {"status": "pass", "evidence": f"{code} 已核对 ADR 对应章节"}
    return gb


class DeliberateEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.dims = ["可行性与落地性", "风险与失败边界", "成本与性价比", "可逆性与演进空间"]
        self.base_cfg = {
            "topic": "是否引入 V2 状态机重构",
            "input": "当前系统日均 10 万请求，需控制回滚风险。",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "mode": "deliberate",
            "gate": "one_way",
            "hard_constraints": ["不中断线上读写"],
            "revisit_triggers": ["错误率 > 1%"],
            "scoring_dims": list(self.dims),
            "weights": {d: 0.25 for d in self.dims},
        }
        self.calls = []

    def _run_cli(self, cfg, handler):
        (self.dir / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", handler):
            return engine.run_team(self.dir)

    def _std_reviews(self, payload, *, scores_by_pid=None, ce_by_pid=None):
        scores_by_pid = scores_by_pid or {}
        ce_by_pid = ce_by_pid or {}
        revs = []
        for pid in payload["expected_proposal_ids"]:
            sc_map = scores_by_pid.get(pid, {})
            revs.append({
                "proposal_id": pid,
                "steelman": f"从最强逻辑来看，{pid} 的核心机制能够有效隔离风险并保持结构清晰。",
                "dim_scores": {
                    d: {"score": sc_map.get(d, 7.5), "evidence_anchor": f"{pid} 在 {d} 提供了清晰路径"}
                    for d in self.dims
                },
                "counterexamples_or_gaps": ce_by_pid.get(pid, []),
                "flip_condition": f"若 {pid} 的实测回滚时间超过 5 分钟则改判降级",
                "verdict_note": f"{pid} 整体论证充分，边界条件清晰。",
            })
        return {"reviews": revs}

    def test_stage0_host_freeze_issue_and_cli_auto_freeze(self):
        # 1. Host mode pauses at freeze_issue, rejects extra proposal keys, normalizes weights.
        host_cfg = dict(
            self.base_cfg,
            members=["antigravity", "codex", "deepseek", "qoder", "claude"],
            initiator="antigravity",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
        )
        s0 = self._run_cli(host_cfg, lambda *a, **kw: {"text": "{}", "session": "s", "transport": "test"})
        self.assertEqual(s0["phase"], "awaiting_host")
        self.assertEqual(s0["awaiting"]["job"], "freeze_issue")

        bad_freeze = {
            "decision_question": "Q",
            "hard_constraints": ["C1"],
            "scoring_dims": ["成本", "风险"],
            "weights": {"成本": 3, "风险": 1},
            "gate": "one_way",
            "revisit_triggers": ["R1"],
            "proposals": ["不允许宿主在 Stage 0 写草案"],
        }
        with self.assertRaises(engine.SchemaError) as ctx:
            delib.accept_deliberate("freeze_issue", json.dumps(bad_freeze), {"mode": "deliberate"})
        self.assertIn("proposals", ctx.exception.unexpected_keys)

        good_freeze = dict(bad_freeze)
        del good_freeze["proposals"]
        engine.submit_host_turn(self.dir, json.dumps(good_freeze, ensure_ascii=False))
        st = json.loads((self.dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "running")
        val = st["jobs"]["freeze_issue"]["result"]["value"]
        self.assertAlmostEqual(val["weights"]["成本"], 0.75)
        self.assertAlmostEqual(val["weights"]["风险"], 0.25)

        # 2. CLI mode auto-freezes with 0 calls (codex gets no pre-Stage-1 freeze call).
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        d2 = Path(tmp2.name)
        cli_calls = []

        def cli_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            cli_calls.append((member, p["stage"]))
            if p["stage"] == "proposal":
                return {"text": json.dumps(make_proposal(member), ensure_ascii=False), "session": member, "transport": "test"}
            if p["stage"] == "baseline_proposal":
                return {"text": json.dumps({"assessment": "先核查风险", "checks": ["回滚可控"], "has_executable_route": False}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if p["stage"] == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if p["stage"] == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "超时", "severity": "high",
                           "early_signal": "队列积压", "stop_loss_action": "降级"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if p["stage"] == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                others = [k for k in p["proposals"] if k != top1]
                adr = {
                    "chosen_route": top1,
                    "seal_intent": "seal",
                    "rejected_alternatives": [{"route": others[0], "rejection_reason": "性价比低于首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "一键切换回旧路由",
                    "revisit_triggers": ["错误率 > 1%"],
                    "adr_markdown": f"# ADR\n\n选定 {top1}。\n",
                }
                return {"text": json.dumps(adr, ensure_ascii=False), "session": member, "transport": "test"}
            if p["stage"] == "review":
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "V1–V5 全部满足",
                    "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if p["stage"] == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(f"unexpected stage {p['stage']}")

        (d2 / "request.json").write_text(json.dumps(self.base_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", cli_client):
            res = engine.run_team(d2)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertFalse(any(st == "freeze_issue" for _, st in cli_calls))
        self.assertEqual(res["deliberate"]["frozen"]["frozen_by"], "cli_auto")
        self.assertLessEqual(res["budget"]["total_calls"], 14)

    def test_stage1_blind_proposals_anonymization_lineage_and_overlap_merge(self):
        repair_seen = []

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                # codex initially omits alternatives_considered -> triggers R2 format repair!
                if member == "codex" and not p.get("format_repair"):
                    bad = make_proposal("codex")
                    del bad["alternatives_considered"]
                    return {"text": json.dumps(bad, ensure_ascii=False), "session": "codex-s1", "transport": "test"}
                if member == "codex" and p.get("format_repair"):
                    repair_seen.append(p)
                    return {"text": json.dumps(make_proposal("codex", mech="完全独立的异步事件流方案"), ensure_ascii=False),
                            "session": "codex-s1", "transport": "test"}
                if member == "deepseek":
                    # Substantially overlaps with claude baseline route!
                    return {"text": json.dumps(make_proposal("共享基线", mech="基于只读快照的双门校验路由机制"), ensure_ascii=False),
                            "session": member, "transport": "test"}
                return {"text": json.dumps(make_proposal("qoder", mech="轻量化本地缓存与降级开关方案"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                prop = make_proposal("共享基线", mech="基于只读快照的双门校验路由机制")
                prop.update({"assessment": "建议纳入只读快照机制", "checks": ["校验无状态泄漏"], "has_executable_route": True})
                return {"text": json.dumps(prop, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "blind_review":
                # Verify identity fields are strictly stripped from Stage 2 proposals!
                for pid, prop_body in p["proposals"].items():
                    for secret in ("member", "session", "token", "ticket", "root_authors", "is_baseline", "derived_from_baseline"):
                        self.assertNotIn(secret, prop_body)
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "超时", "severity": "high",
                           "early_signal": "队列积压", "stop_loss_action": "降级"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                # Pick non-baseline route so regular reviewer validates
                non_base = [k for k, lin in p["lineage"].items() if not lin["derived_from_baseline"]][0]
                other = [k for k in p["proposals"] if k != non_base][0]
                return {"text": json.dumps({
                    "chosen_route": non_base,
                    "seal_intent": "seal",
                    "deviation_rationale": "避开基线待核验项，优先选非基线方案" if non_base != p["stage4_analysis"]["top1"] else "",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "存在耦合限制"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "切回默认",
                    "revisit_triggers": ["错误率 > 1%"],
                    "adr_markdown": f"# ADR\n\n选定 {non_base}。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "核验通过", "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        state = self._run_cli(self.base_cfg, client)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual(len(repair_seen), 1)
        self.assertIn("alternatives_considered", repair_seen[0]["missing_keys"])
        # deepseek + claude merged into 1 cluster -> 3 clusters total (P1..P3)
        self.assertEqual(sorted(state["deliberate"]["proposals"].keys()), ["P1", "P2", "P3"])
        merged_clusters = [lin for lin in state["deliberate"]["lineage"].values() if lin["derived_from_baseline"]]
        self.assertEqual(len(merged_clusters), 1)
        self.assertEqual(set(merged_clusters[0]["root_authors"]), {"deepseek", "claude"})

    def test_stage2_blind_review_claude_inclusion_steelman_and_dispersion(self):
        seen_reviewers = {}
        sycophant_repaired = []

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                prop = make_proposal("claude", mech="claude 基线机制")
                prop.update({"assessment": "含可执行基线", "checks": ["c1"], "has_executable_route": True})
                return {"text": json.dumps(prop, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "blind_review":
                seen_reviewers[member] = list(p["expected_proposal_ids"])
                sess = kwargs.get("session") or "cx"
                if member == "codex" and not p.get("format_repair"):
                    bad = self._std_reviews(p)
                    bad["reviews"][0]["steelman"] = "同意"  # Sycophancy rejected!
                    return {"text": json.dumps(bad, ensure_ascii=False), "session": sess, "transport": "test"}
                if member == "codex" and p.get("format_repair"):
                    sycophant_repaired.append(p)
                # Inject high dispersion on P1 first dim (codex/claude give 9.0, qoder gives 4.0 -> spread 5.0 >= 3.0)
                scores = {}
                for pid in p["expected_proposal_ids"]:
                    if pid == "P1":
                        scores[pid] = {"可行性与落地性": 4.0 if member == "qoder" else 9.0}
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores), ensure_ascii=False),
                        "session": sess, "transport": "test"}
            if st == "v2_refactor":
                parent = p["top1_id"]
                v2 = make_proposal("v2", mech="重构后的双层自适应熔断机制")
                v2.update({
                    "parent_proposal_id": parent,
                    "inherited_mechanisms": ["分层校验"],
                    "replaced_mechanisms": ["静态阈值改为自适应熔断"],
                    "discarded_mechanisms": ["全局锁"],
                    "remaining_issues": ["待压测冷启动延迟"],
                    "addressed_disagreements": [d["id"] for d in p["selected_disagreements"]],
                    "changed_dimensions": ["可行性与落地性"],
                })
                return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "超时", "severity": "high",
                           "early_signal": "错误上升", "stop_loss_action": "回滚"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "v2_rereview":
                return {"text": json.dumps({
                    "v2_id": p["v2_id"],
                    "steelman": "v2 版本用自适应熔断替代了静态阈值，解决了离散度高的问题。",
                    "changed_dim_scores": {"可行性与落地性": {"score": 8.5, "evidence_anchor": "熔断配置见 v2 第2步"}},
                    "unchanged_dims": p["unchanged_dimensions"],
                    "counterexamples_or_gaps": [],
                    "flip_condition": "若冷启动延迟高于 200ms 则回退",
                    "verdict_note": "v2 对关键分歧做出了实质回应。",
                    "conflict_disclosure": p.get("conflict_disclosure") or "无额外利益冲突",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "synthesize":
                chosen = p["stage4_analysis"]["top1"]
                others = [k for k in p["proposals"] if k != chosen]
                return {"text": json.dumps({
                    "chosen_route": chosen,
                    "seal_intent": "seal",
                    "rejected_alternatives": [{"route": others[0], "rejection_reason": "分数与可逆性不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "立即回滚",
                    "revisit_triggers": ["错误率 > 1%"],
                    "adr_markdown": f"# ADR\n\n采用 {chosen}。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st in ("review", "review_substitute"):
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "核验通过", "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        state = self._run_cli(self.base_cfg, client)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        # All 4 reviewers participated, including claude, and none reviewed own proposal!
        self.assertEqual(set(seen_reviewers.keys()), {"claude", "codex", "deepseek", "qoder"})
        for rev_member, expected_pids in seen_reviewers.items():
            self.assertEqual(len(expected_pids), 3)
            for pid in expected_pids:
                self.assertNotIn(rev_member, state["deliberate"]["lineage"][pid]["root_authors"])
        self.assertEqual(len(sycophant_repaired), 1)
        self.assertGreaterEqual(len(state["deliberate"]["open_disagreements"]), 1)
        self.assertLessEqual(len(state["deliberate"]["selected_disagreements"]), 2)

    def test_gap3_three_way_branching_full_premortem_and_skip(self):
        def run_case(cfg_patch, prop_fn, ce_fn, score_fn):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            d = Path(tmp.name)
            cfg = dict(self.base_cfg, **cfg_patch)
            stages = []

            def client(member, prompt, **kwargs):
                p = json.loads(prompt.splitlines()[-1])
                st = p["stage"]
                stages.append((member, st))
                if st == "proposal":
                    return {"text": json.dumps(prop_fn(member), ensure_ascii=False), "session": member, "transport": "test"}
                if st == "baseline_proposal":
                    return {"text": json.dumps({"assessment": "纯基线", "checks": ["c1"], "has_executable_route": False}, ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "blind_review":
                    revs = self._std_reviews(p, scores_by_pid=score_fn(p), ce_by_pid=ce_fn(p))
                    return {"text": json.dumps(revs, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "premortem":
                    chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                               "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                    return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "synthesize":
                    top1 = p["stage4_analysis"]["top1"]
                    other = [k for k in p["proposals"] if k != top1][0]
                    return {"text": json.dumps({
                        "chosen_route": top1, "seal_intent": "seal",
                        "rejected_alternatives": [{"route": other, "rejection_reason": "低于首选"}],
                        "open_disagreements": p["open_disagreements"],
                        "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                        "adr_markdown": f"# ADR\n\n{top1}\n",
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "review":
                    return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "seal":
                    return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                            "session": member, "transport": "test"}
                raise AssertionError(st)

            (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            with patch.object(engine, "call", client):
                return engine.run_team(d), stages

        def distinct_prop(m):
            if m == "codex":
                return {
                    "title": "事件溯源状态机架构",
                    "core_mechanism": "采用只追加日志与状态快照重放实现高可追溯性",
                    "summary": "以事件日志为唯一真源，通过周期性快照压缩重放延迟。",
                    "implementation_plan": ["建立 WAL 日志流", "配置每千条事件触发快照", "实现幂等重放器"],
                    "alternatives_considered": [{"name": "关系型直接更新", "rejection_reason": "历史状态追溯成本高"}],
                    "key_assumptions": ["磁盘顺序写吞吐充足"],
                    "cost_estimate": "5 人日后端研发与压测",
                    "failure_modes": ["重放索引损坏需全量扫描"],
                    "exit_path": "导出最新快照切换回常规表",
                    "evidence_anchors": ["WAL 压测报告表 2"],
                    "applicable_conditions": "适合强审计场景",
                }
            if m == "deepseek":
                return {
                    "title": "边缘缓存分层读写模式",
                    "core_mechanism": "引入本地内存环形缓冲区与异步批量回源",
                    "summary": "优先降低热路径读取延迟，非关键写操作走批量合并。",
                    "implementation_plan": ["部署进程内 LRU 缓存", "设置 50ms 批刷窗口"],
                    "alternatives_considered": [{"name": "强一致分布式锁", "rejection_reason": "跨机房 RTT 开销大"}],
                    "key_assumptions": ["允许 50ms 最终一致窗口"],
                    "cost_estimate": "2 人日配置调优",
                    "failure_modes": ["突发节点宕机丢失未刷盘窗口"],
                    "exit_path": "关闭本地缓存直连主库",
                    "evidence_anchors": ["线上 P99 延迟分布图"],
                    "applicable_conditions": "读多写少场景",
                }
            return {
                "title": "无状态边缘网关直通路由",
                "core_mechanism": "取消中间聚合层并由网关按租户分片直连下游服务",
                "summary": "极简架构减少中间跳转，以租户隔离降低单点爆炸半径。",
                "implementation_plan": ["下发租户分片哈希表", "配置按分片独立熔断器"],
                "alternatives_considered": [{"name": "中心化消息总线", "rejection_reason": "运维链路过重"}],
                "key_assumptions": ["租户流量分布均匀"],
                "cost_estimate": "1 人日网关规则发布",
                "failure_modes": ["大租户倾斜触发单分片过载"],
                "exit_path": "撤回分片规则恢复默认池",
                "evidence_anchors": ["网关监控大盘 3 月记录"],
                "applicable_conditions": "多租户隔离优先",
            }
        # Case A: two_way + distinct proposals + minor counterexample + score_spread > 0.5 -> skip!
        s_skip, st_skip = run_case(
            {"gate": "two_way"},
            distinct_prop,
            lambda p: {p["expected_proposal_ids"][0]: [{"detail": "文案略冗长可精简", "evidence_anchor": "第1段", "impact_scope": "minor"}]},
            lambda p: {"P1": {d: 9.0 for d in self.dims}, "P2": {d: 7.0 for d in self.dims}, "P3": {d: 6.0 for d in self.dims}},
        )
        self.assertEqual(s_skip["deliberate"]["stage3"]["branch"], "skip")
        self.assertFalse(any(st == "premortem" for _, st in st_skip))

        # Case B: two_way + 0 counterexamples -> forced premortem_only!
        s_zero_ce, _ = run_case(
            {"gate": "two_way"},
            distinct_prop,
            lambda p: {},
            lambda p: {"P1": {d: 9.0 for d in self.dims}, "P2": {d: 7.0 for d in self.dims}, "P3": {d: 6.0 for d in self.dims}},
        )
        self.assertEqual(s_zero_ce["deliberate"]["stage3"]["branch"], "premortem_only")

        # Case C: two_way + identical core mechanism -> forced premortem_only!
        s_id_mech, _ = run_case(
            {"gate": "two_way"},
            lambda m: make_proposal(m, mech="统一采用中心队列异步重试机制", alt=f"备选{m}", reason=f"不同理由{m * 4}"),
            lambda p: {p["expected_proposal_ids"][0]: [{"detail": "细微日志开销", "evidence_anchor": "cost", "impact_scope": "minor"}]},
            lambda p: {"P1": {d: 9.0 for d in self.dims}, "P2": {d: 7.0 for d in self.dims}, "P3": {d: 6.0 for d in self.dims}},
        )
        self.assertEqual(s_id_mech["deliberate"]["stage3"]["branch"], "premortem_only")

        # Case D: two_way + low score_spread <= 0.5 -> forced premortem_only!
        s_low_sp, _ = run_case(
            {"gate": "two_way"},
            distinct_prop,
            lambda p: {p["expected_proposal_ids"][0]: [{"detail": "细微日志开销", "evidence_anchor": "cost", "impact_scope": "minor"}]},
            lambda p: {pid: {d: 7.5 for d in self.dims} for pid in p["expected_proposal_ids"]},
        )
        self.assertEqual(s_low_sp["deliberate"]["stage3"]["branch"], "premortem_only")

        # Case E: one_way -> forced premortem_only even with minor counterexample & high spread!
        s_one_way, _ = run_case(
            {"gate": "one_way"},
            distinct_prop,
            lambda p: {p["expected_proposal_ids"][0]: [{"detail": "细微日志开销", "evidence_anchor": "cost", "impact_scope": "minor"}]},
            lambda p: {"P1": {d: 9.0 for d in self.dims}, "P2": {d: 7.0 for d in self.dims}, "P3": {d: 6.0 for d in self.dims}},
        )
        self.assertEqual(s_one_way["deliberate"]["stage3"]["branch"], "premortem_only")

    def test_gap2_v2_author_selection_and_three_seat_isolation(self):
        # Verify 3-seat separation both when v2 is NOT derived from baseline (rereview=claude)
        # and when v2 IS derived from baseline (rereview=3rd author with conflict_disclosure).
        for baseline_top1 in (False, True):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            d = Path(tmp.name)

            def client(member, prompt, **kwargs):
                p = json.loads(prompt.splitlines()[-1])
                st = p["stage"]
                if st == "proposal":
                    return {"text": json.dumps(make_proposal(member, mech=f"{member} 独立路线"), ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "baseline_proposal":
                    if baseline_top1:
                        prop = make_proposal("claude-base", mech="claude 基线专属可执行路线")
                        prop.update({"assessment": "基线胜出路线", "checks": ["c1"], "has_executable_route": True})
                    else:
                        prop = {"assessment": "仅基线检查", "checks": ["c1"], "has_executable_route": False}
                    return {"text": json.dumps(prop, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "blind_review":
                    # Make claude baseline proposal top1 if baseline_top1 else codex proposal top1
                    target_key = "claude-base" if baseline_top1 else "codex"
                    scores = {}
                    ce = {}
                    for pid in p["expected_proposal_ids"]:
                        title = p["proposals"][pid]["title"]
                        is_top = target_key in title
                        scores[pid] = {dim: (9.5 if is_top else 6.0) for dim in self.dims}
                        if is_top:
                            ce[pid] = [{"detail": "影响排序的边界反例", "evidence_anchor": "第2节", "impact_scope": "ranking"}]
                    return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores, ce_by_pid=ce), ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "v2_refactor":
                    v2 = make_proposal("v2", mech="重构后全新的混合隔离方案")
                    v2.update({
                        "parent_proposal_id": p["top1_id"],
                        "inherited_mechanisms": ["原核心"],
                        "replaced_mechanisms": ["边界改写"],
                        "discarded_mechanisms": [],
                        "remaining_issues": [],
                        "addressed_disagreements": [x["id"] for x in p["selected_disagreements"]],
                        "changed_dimensions": ["风险与失败边界"],
                    })
                    return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "premortem":
                    chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                               "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                    return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "v2_rereview":
                    return {"text": json.dumps({
                        "v2_id": p["v2_id"],
                        "steelman": "重构方案针对性增强了风险边界隔离与降级机制。",
                        "changed_dim_scores": {"风险与失败边界": {"score": 9.0, "evidence_anchor": "v2 步骤2"}},
                        "unchanged_dims": p["unchanged_dimensions"],
                        "counterexamples_or_gaps": [],
                        "flip_condition": "若压测发现延迟翻倍则改判",
                        "verdict_note": "重构后风险维度提升显著。",
                        "conflict_disclosure": p.get("conflict_disclosure") or "独立席位无冲突",
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "synthesize":
                    # Choose non-baseline route when baseline_top1 to complete cleanly
                    non_base = [k for k, lin in p["lineage"].items() if not lin["derived_from_baseline"]][0]
                    other = [k for k in p["proposals"] if k != non_base][0]
                    return {"text": json.dumps({
                        "chosen_route": non_base,
                        "seal_intent": "seal",
                        "deviation_rationale": "规避基线路线未核验风险" if non_base != p["stage4_analysis"]["top1"] else "",
                        "rejected_alternatives": [{"route": other, "rejection_reason": "备选未入主选"}],
                        "open_disagreements": p["open_disagreements"],
                        "rollback_plan": "回滚",
                        "revisit_triggers": ["R1"],
                        "adr_markdown": f"# ADR\n\n{non_base}\n",
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "review":
                    return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "seal":
                    return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                            "session": member, "transport": "test"}
                raise AssertionError(st)

            (d / "request.json").write_text(json.dumps(self.base_cfg, ensure_ascii=False), encoding="utf-8")
            with patch.object(engine, "call", client):
                res = engine.run_team(d)
            self.assertEqual(res["phase"], "completed", res.get("reason"))
            st3 = res["deliberate"]["stage3"]
            ref_a, pm_a, rr_a = st3["refactor_author"], st3["premortem_author"], st3["rereview_author"]
            self.assertEqual(len({ref_a, pm_a, rr_a}), 3)
            self.assertEqual(pm_a, "deepseek")
            if baseline_top1:
                self.assertNotEqual(rr_a, "claude")
                self.assertTrue(st3.get("conflict_disclosure"))
            else:
                self.assertEqual(rr_a, "claude")
                top1 = res["deliberate"]["stage2_matrix"]["top1"]
                self.assertNotIn(ref_a, res["deliberate"]["lineage"][top1]["root_authors"])

    def test_gap1_substantive_change_parallel_3b_unequal_raters_and_budget_skip(self):
        # 1. Non-substantive v2 (similarity >= 0.90) is discarded, v2_rereview not called.
        tmp1 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp1.cleanup)
        d1 = Path(tmp1.name)
        stages_1 = []

        def non_substantive_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            stages_1.append(st)
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                ce = {p["expected_proposal_ids"][0]: [{"detail": "影响排序反例", "evidence_anchor": "第1节", "impact_scope": "ranking"}]}
                return {"text": json.dumps(self._std_reviews(p, ce_by_pid=ce), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "v2_refactor":
                # Copy top1 verbatim -> similarity == 1.0 >= 0.90 -> discarded!
                v2 = copy.deepcopy(p["top1_proposal"])
                v2.pop("proposal_id", None)
                v2.update({
                    "parent_proposal_id": p["top1_id"],
                    "inherited_mechanisms": ["全部继承"],
                    "replaced_mechanisms": ["仅微调表述"],
                    "discarded_mechanisms": [],
                    "remaining_issues": [],
                    "addressed_disagreements": [],
                    "changed_dimensions": ["可行性与落地性"],
                })
                return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "备选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": "# ADR\n\n保留原方案。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        (d1 / "request.json").write_text(json.dumps(self.base_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", non_substantive_client):
            s1 = engine.run_team(d1)
        self.assertEqual(s1["phase"], "completed", s1.get("reason"))
        self.assertFalse(s1["deliberate"]["stage3"]["v2_retained"])
        self.assertIn("相似度", s1["deliberate"]["stage3"]["v2_discarded_reason"])
        self.assertNotIn("v2_rereview", stages_1)

        # 2. Budget-tight run skips optional v2_rereview and records missing_evidence without aborting!
        # Stage 1 (4) + Stage 2 (4) + v2_refactor (1) + premortem (1) + Stage 4 reserve (3) = 13 calls -> budget_calls=13 leaves 0 extra for v2_rereview!
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        d2 = Path(tmp2.name)
        cfg2 = dict(self.base_cfg, budget_calls=13)

        def budget_tight_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "v2_refactor":
                v2 = make_proposal("v2", mech="全新的实质重构机制")
                v2.update({
                    "parent_proposal_id": p["top1_id"],
                    "inherited_mechanisms": ["原框架"],
                    "replaced_mechanisms": ["全新机制"],
                    "discarded_mechanisms": [],
                    "remaining_issues": ["需实测"],
                    "addressed_disagreements": [],
                    "changed_dimensions": ["可行性与落地性"],
                })
                return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
            return non_substantive_client(member, prompt, **kwargs)

        (d2 / "request.json").write_text(json.dumps(cfg2, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", budget_tight_client):
            s2 = engine.run_team(d2)
        self.assertEqual(s2["phase"], "completed", s2.get("reason"))
        self.assertTrue(s2["deliberate"]["stage3"]["v2_retained"])
        self.assertTrue(s2["jobs"]["v2_rereview"].get("skipped"))
        v2_dims = s2["deliberate"]["stage4_analysis"]["matrix"]["V2"]["dimensions"]
        # Changed dim was NOT mean-imputed when v2_rereview was skipped!
        self.assertIsNone(v2_dims["可行性与落地性"]["mean"])
        self.assertEqual(v2_dims["可行性与落地性"]["rater_count"], 0)
        # Unchanged dims inherited from parent with unequal rater counts (3 raters).
        self.assertEqual(v2_dims["风险与失败边界"]["rater_count"], 3)
        self.assertTrue(s2["deliberate"]["stage4_analysis"]["missing_evidence"])

    def test_gap4_gate_a_gate_b_subjective_veto_and_single_override(self):
        # 1. Subjective "分低"/"得分不如" veto without V1-V5 fail downgrades to pass + open_disagreements!
        subj_rev = delib.accept_deliberate("review", json.dumps({
            "verdict": "revise",
            "sha256": "abc",
            "reason": "该方案分低，得分不如 P2",
            "gate_b": make_gate_b(),
        }, ensure_ascii=False), {"sha256": "abc", "mode": "deliberate"})
        self.assertEqual(subj_rev["verdict"], "pass")
        self.assertTrue(subj_rev["subjective_downgrade"])

        # 2. verdict == "pass" with any V-code fail rejected by SchemaError.
        with self.assertRaises(engine.SchemaError):
            delib.accept_deliberate("review", json.dumps({
                "verdict": "pass",
                "sha256": "abc",
                "reason": "放行",
                "gate_b": make_gate_b(failed=("V1",)),
            }, ensure_ascii=False), {"sha256": "abc", "mode": "deliberate"})

        # 3. Single conditional_seal override succeeds; 2nd consecutive same-V-code fail -> Blocked(dispute)!
        host_cfg = dict(
            self.base_cfg,
            members=["antigravity", "codex", "deepseek", "qoder", "claude"],
            initiator="antigravity",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
        )
        # Run 1: conditional_seal override once succeeds!
        round_v_fail = [0]

        def client_override(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独立机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "review":
                round_v_fail[0] += 1
                return {"text": json.dumps({
                    "verdict": "revise",
                    "sha256": p["sha256"],
                    "reason": "V1 核心结论缺证据锚点",
                    "gate_b": make_gate_b(failed=("V1",)),
                    "finding": {"issue": "V1 缺证据", "change": "补全数据"},
                }, ensure_ascii=False), "session": member, "transport": "test"}
            raise AssertionError(st)

        (self.dir / "request.json").write_text(json.dumps(host_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", client_override):
            engine.run_team(self.dir)  # pauses at freeze_issue
            engine.submit_host_turn(self.dir, json.dumps({
                "decision_question": host_cfg["topic"],
                "hard_constraints": ["C1"],
                "scoring_dims": self.dims,
                "weights": {d: 0.25 for d in self.dims},
                "gate": "one_way",
                "revisit_triggers": ["R1"],
            }, ensure_ascii=False))
            s_wait = engine.run_team(self.dir)
            self.assertEqual(s_wait["awaiting"]["job"], "synthesize/1")
            engine.submit_host_turn(self.dir, json.dumps({
                "chosen_route": "P1",
                "seal_intent": "conditional_seal",
                "deviation_rationale": "测试条件豁免",
                "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                "open_disagreements": [],
                "rollback_plan": "切回旧版",
                "revisit_triggers": ["错误率 > 1%"],
                "override_v_codes": ["V1"],
                "residual_risk": "部分指标未实测",
                "owner": "antigravity",
                "reopen_trigger": "上线 7 天复测",
                "adr_markdown": "# ADR\n\n条件豁免签收。\n",
            }, ensure_ascii=False))
            s_seal = engine.run_team(self.dir)
            self.assertEqual(s_seal["awaiting"]["job"], "seal")
            done = engine.submit_host_turn(self.dir, json.dumps({
                "publish": True, "sha256": s_seal["awaiting"]["sha256"], "seal_type": "conditional_seal",
            }))
            self.assertEqual(done["phase"], "completed")
            self.assertEqual(done["deliberate"]["seal_status"], "conditional_seal")
            self.assertEqual(done["deliberate"]["overridden_v_codes"], ["V1"])

        # Run 2: same V-code (V1) overridden once and fails again in round 2 -> Blocked(dispute)!
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        d2 = Path(tmp2.name)
        (d2 / "request.json").write_text(json.dumps(host_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", client_override):
            engine.run_team(d2)
            engine.submit_host_turn(d2, json.dumps({
                "decision_question": host_cfg["topic"], "hard_constraints": ["C1"],
                "scoring_dims": self.dims, "weights": {d: 0.25 for d in self.dims},
                "gate": "one_way", "revisit_triggers": ["R1"],
            }, ensure_ascii=False))
            s2 = engine.run_team(d2)
            # Pre-seed V1 in overridden_v_codes to test consecutive failure block
            s2["deliberate"]["overridden_v_codes"] = ["V1"]
            (d2 / "status.json").write_text(json.dumps(s2, ensure_ascii=False), encoding="utf-8")
            engine.submit_host_turn(d2, json.dumps({
                "chosen_route": "P1", "seal_intent": "seal",
                "deviation_rationale": "偏离原因",
                "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                "open_disagreements": [],
                "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                "adr_markdown": "# ADR\n\n再次尝试。\n",
            }, ensure_ascii=False))
            blocked = engine.run_team(d2)
            self.assertEqual(blocked["phase"], "blocked")
            self.assertEqual(blocked["block_category"], "dispute")
            self.assertIn("V1", blocked["reason"])

    def test_baseline_recusal_substitute_and_unverified_fallbacks(self):
        # Case A: one_way + unverified baseline route (substitute timeout) -> forbids seal, allows deferred!
        # Case B: two_way + allow_unreviewed_two_way_pilot=True + unverified -> limited_pilot succeeds!
        # Case C: two_way + allow_unreviewed_two_way_pilot=False + unverified -> forbids limited_pilot, requires deferred!
        for case_name, gate, allow_pilot, expected_seal in (
            ("one_way_deferred", "one_way", True, "deferred"),
            ("two_way_pilot", "two_way", True, "limited_pilot"),
            ("two_way_no_pilot_deferred", "two_way", False, "deferred"),
        ):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            d = Path(tmp.name)
            cfg = dict(
                self.base_cfg,
                gate=gate,
                allow_unreviewed_two_way_pilot=allow_pilot,
                budget_calls=18,
            )

            def client(member, prompt, **kwargs):
                p = json.loads(prompt.splitlines()[-1])
                st = p["stage"]
                if st == "proposal":
                    return {"text": json.dumps(make_proposal(member, mech=f"{member} 方案机制"), ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "baseline_proposal":
                    prop = make_proposal("claude-base", mech="claude 独立基线可执行机制")
                    prop.update({"assessment": "含可执行路线", "checks": ["c1"], "has_executable_route": True})
                    return {"text": json.dumps(prop, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "blind_review":
                    scores = {}
                    for pid in p["expected_proposal_ids"]:
                        if "claude" in p["proposals"][pid]["title"]:
                            scores[pid] = {dim: 9.5 for dim in self.dims}
                    return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores), ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "premortem":
                    chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                               "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                    return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "review_substitute":
                    # Simulate substitute unavailable/failing -> triggers unverified fallback without crashing!
                    raise RuntimeError("substitute offline")
                if st == "synthesize":
                    top1 = p["stage4_analysis"]["top1"]
                    other = [k for k in p["proposals"] if k != top1][0]
                    if expected_seal == "limited_pilot" and p["round"] == 1:
                        adr = {
                            "chosen_route": top1,
                            "seal_intent": "limited_pilot",
                            "unreviewed_notice": True,
                            "v1_v5_passed": False,
                            "pilot_scope": "仅 5% 内部测试流量",
                            "stop_loss_signals": ["错误率 > 0.5%"],
                            "rollback_condition": "任意 5xx 连续 3 次立即回滚",
                            "deviation_rationale": "替补席离线，仅以双向门限量试行验证",
                            "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                            "open_disagreements": p["open_disagreements"],
                            "revisit_triggers": ["试行满 48 小时"],
                            "adr_markdown": f"# ADR 限量试行\n\n{top1} 未获独立复核，仅限量试行。\n",
                        }
                    elif p["round"] == 1:
                        # First try formal seal -> must be rejected by one_way / no_pilot -> round 2 deferred!
                        adr = {
                            "chosen_route": top1,
                            "seal_intent": "seal",
                            "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                            "open_disagreements": p["open_disagreements"],
                            "rollback_plan": "回滚",
                            "revisit_triggers": ["R1"],
                            "adr_markdown": "# ADR 试图正式采纳\n",
                        }
                    else:
                        adr = {
                            "chosen_route": top1,
                            "seal_intent": "deferred",
                            "unblock_conditions": ["补齐合格替补作者独立 V1–V5 核验"],
                            "rejected_alternatives": [{"route": other, "rejection_reason": "暂缓等待核验"}],
                            "open_disagreements": p["open_disagreements"],
                            "revisit_triggers": ["替补复核恢复后立即重评"],
                            "adr_markdown": "# ADR 暂缓决定\n\n因未获独立复核，本单向/禁试行方案暂缓。\n",
                        }
                    return {"text": json.dumps(adr, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "review":
                    # claude locally recuses from baseline route -> returns unverified on V1-V5 for that route
                    return {"text": json.dumps({
                        "verdict": "pass",
                        "sha256": p["sha256"],
                        "reason": "基线路线由本席局部回避，V1–V5 待替补核验",
                        "gate_b": make_gate_b(unverified=("V1",)),
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "seal":
                    return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": p["seal_type"]}),
                            "session": member, "transport": "test"}
                raise AssertionError(st)

            with self.subTest(case=case_name):
                (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                with patch.object(engine, "call", client):
                    res = engine.run_team(d)
                self.assertEqual(res["phase"], "completed", res.get("reason"))
                self.assertEqual(res["deliberate"]["seal_status"], expected_seal)
                self.assertEqual(res["seal"]["seal_type"], expected_seal)
                self.assertEqual(res["report_sha256"], res["seal"]["sha256"])
                self.assertEqual(res["report_sha256"], res["review"]["sha256"])
                if expected_seal == "deferred":
                    # Round 1 formal seal was rejected!
                    self.assertEqual(res["review"]["round"], 2)

    def test_hybrid_local_escalation_and_no_conflict_passthrough(self):
        # 1. Default hybrid (budget_calls=14, enable_roundtable=True) no-conflict -> stays in split <= 14 calls.
        tmp1 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp1.cleanup)
        d1 = Path(tmp1.name)
        cfg1 = {
            "topic": "普通并行拆解",
            "input": "输入材料共十条。",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "mode": "hybrid",
            "gate": "two_way",
        }

        def passthrough_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "plan":
                ans = {"tasks": [
                    {"id": "T1", "role": "A", "deliverable": "D1", "depends_on": []},
                    {"id": "T2", "role": "B", "deliverable": "D2", "depends_on": []},
                ]}
            elif st == "claim":
                ans = {"choices": ["T1" if member == "codex" else "T2"], "reason": "匹配"}
            elif st == "baseline":
                ans = {"assessment": "十条材料", "checks": ["c1"]}
            elif st == "draft":
                return {"text": f"{member} 初稿：统一采用十条材料方案。", "session": member, "transport": "test"}
            elif st == "question":
                ans = {"verdict": "clear", "quote": "十条材料", "reason": "一致"}
            elif st == "roundtable_nom":
                ans = {"missing_points": [], "conflicts": []}
            elif st == "synthesize":
                self.assertFalse(p.get("deliberate", {}).get("escalated", False))
                return {"text": "# 最终汇总\n\n一致采用十条材料方案。\n", "session": member, "transport": "test"}
            elif st == "review":
                ans = {"verdict": "pass", "sha256": p["sha256"], "reason": "通过"}
            elif st == "seal":
                ans = {"publish": True, "sha256": p["sha256"]}
            else:
                raise AssertionError(st)
            return {"text": json.dumps(ans, ensure_ascii=False), "session": member, "transport": "test"}

        (d1 / "request.json").write_text(json.dumps(cfg1, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", passthrough_client):
            s1 = engine.run_team(d1)
        self.assertEqual(s1["phase"], "completed", s1.get("reason"))
        self.assertFalse(s1["deliberate"]["escalated"])
        self.assertLessEqual(s1["budget"]["total_calls"], 14)

        # 2. Default hybrid (budget_calls=14, enable_roundtable=True) draft conflict + one_way -> escalates locally <= 14 calls!
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        d2 = Path(tmp2.name)
        cfg2 = dict(cfg1, gate="one_way")

        def escalated_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "draft":
                if member == "codex":
                    return {"text": "codex 初稿：必须选择方案A，禁止并行。", "session": member, "transport": "test"}
                return {"text": f"{member} 初稿：必须选择方案B，与对立路线互斥。", "session": member, "transport": "test"}
            if st == "question":
                ans = {"verdict": "clear", "quote": p["draft"][:6], "reason": "已知冲突"}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": member, "transport": "test"}
            if st in ("plan", "claim", "baseline"):
                return passthrough_client(member, prompt, **kwargs)
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 局部升级方案"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                self.assertTrue(p["deliberate"]["escalated"])
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1,
                    "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "综合得分较低"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "切回本地状态",
                    "revisit_triggers": ["延迟 > 50ms"],
                    "adr_markdown": f"# 混合模式 ADR\n\n局部子议题采用 {top1}。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                self.assertTrue(p["deliberate"]["escalated"])
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "V1–V5 全部通过",
                    "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        (d2 / "request.json").write_text(json.dumps(cfg2, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", escalated_client):
            s2 = engine.run_team(d2)
        self.assertEqual(s2["phase"], "completed", s2.get("reason"))
        self.assertTrue(s2["deliberate"]["escalated"])
        self.assertLessEqual(s2["budget"]["total_calls"], 14)
        self.assertEqual(s2["deliberate"]["seal_status"], "seal")
        self.assertIn("V1", s2["review"]["gate_b"])
        self.assertTrue(s2["deliberate"]["stage4_analysis"]["missing_evidence"])

    def test_cli_conditional_seal_completes_without_self_block_and_consecutive_override_blocks(self):
        # 1. Pure CLI mode conditional_seal (with override=True) must NOT self-block on next 50ms tick!
        tmp1 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp1.cleanup)
        d1 = Path(tmp1.name)

        def cli_cond_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1,
                    "seal_intent": "conditional_seal",
                    "override": True,
                    "override_v_codes": ["V1"],
                    "residual_risk": "部分压测待补",
                    "owner": "codex",
                    "reopen_trigger": "上线 7 天复测",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "切回旧版",
                    "revisit_triggers": ["R1"],
                    "adr_markdown": "# CLI 条件签收 ADR\n\n一次性豁免 V1。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "revise",
                    "sha256": p["sha256"],
                    "reason": "V1 缺压测证据",
                    "gate_b": make_gate_b(failed=("V1",)),
                    "finding": {"issue": "V1 缺证据", "change": "补压测"},
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({
                    "publish": True, "sha256": p["sha256"], "seal_type": "conditional_seal",
                    "override": True, "override_v_codes": ["V1"],
                }), "session": member, "transport": "test"}
            raise AssertionError(st)

        (d1 / "request.json").write_text(json.dumps(self.base_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", cli_cond_client):
            s1 = engine.run_team(d1)
        self.assertEqual(s1["phase"], "completed", s1.get("reason"))
        self.assertEqual(s1["deliberate"]["seal_status"], "conditional_seal")
        self.assertEqual(s1["deliberate"]["overridden_v_codes"], ["V1"])
        self.assertEqual(s1["seal"]["seal_type"], "conditional_seal")
        self.assertEqual(s1["deliberate"]["budget"], s1["budget"])

        # 2. Genuine round 1 override of V1 (while V2 also fails -> revise) vs round 2 V1 fail -> Blocked(dispute)!
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        d2 = Path(tmp2.name)
        cfg2 = dict(self.base_cfg, budget_calls=18)

        def consec_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "review":
                failed = ("V1", "V2") if p["round"] == 1 else ("V1",)
                return {"text": json.dumps({
                    "verdict": "revise",
                    "sha256": p["sha256"],
                    "reason": f"第 {p['round']} 轮 Gate B 未通过",
                    "gate_b": make_gate_b(failed=failed),
                    "finding": {"issue": "V1 仍缺证据", "change": "补证据"},
                }, ensure_ascii=False), "session": member, "transport": "test"}
            return cli_cond_client(member, prompt, **kwargs)

        (d2 / "request.json").write_text(json.dumps(cfg2, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", consec_client):
            s2 = engine.run_team(d2)
        self.assertEqual(s2["phase"], "blocked")
        self.assertEqual(s2["block_category"], "dispute")
        self.assertIn("review/2", s2["jobs"])
        self.assertIn("V1", s2["reason"])
        self.assertEqual(s2["deliberate"]["overridden_v_codes"], ["V1"])

        # 3. R1 plain revise (seal_intent="seal", no override, V2 fail) -> R2 1st conditional_seal (override_v_codes=["V2"], V2 fail)
        # uses only ONE override and completes as conditional_seal.
        tmp3 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp3.cleanup)
        d3 = Path(tmp3.name)
        cfg3 = dict(self.base_cfg, budget_calls=18)

        def r1_revise_r2_cond_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                if p["round"] == 1:
                    return {"text": json.dumps({
                        "chosen_route": top1, "seal_intent": "seal",
                        "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                        "open_disagreements": p["open_disagreements"],
                        "rollback_plan": "切回旧版", "revisit_triggers": ["R1"],
                        "adr_markdown": "# CLI ADR R1\n\n尝试常规签收。\n",
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "conditional_seal",
                    "override": True, "override_v_codes": ["V2"],
                    "residual_risk": "回滚演练待补", "owner": "codex", "reopen_trigger": "上线 7 天复测",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "切回旧版", "revisit_triggers": ["R1"],
                    "adr_markdown": "# CLI ADR R2\n\n第2轮首次豁免 V2。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "revise", "sha256": p["sha256"],
                    "reason": f"第 {p['round']} 轮 V2 缺演练记录",
                    "gate_b": make_gate_b(failed=("V2",)),
                    "finding": {"issue": "V2 缺演练", "change": "补演练"},
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({
                    "publish": True, "sha256": p["sha256"], "seal_type": "conditional_seal",
                    "override": True, "override_v_codes": ["V2"],
                }), "session": member, "transport": "test"}
            return cli_cond_client(member, prompt, **kwargs)

        (d3 / "request.json").write_text(json.dumps(cfg3, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", r1_revise_r2_cond_client):
            s3 = engine.run_team(d3)
        self.assertEqual(s3["phase"], "completed", s3.get("reason"))
        self.assertEqual(s3["deliberate"]["seal_status"], "conditional_seal")
        self.assertEqual(s3["deliberate"]["overridden_v_codes"], ["V2"])
        self.assertEqual(s3["seal"]["seal_type"], "conditional_seal")

    def test_stage4_v2_missing_dim_normalization_and_superseded_by(self):
        # When v2_rereview is skipped, V2 weighted_score must normalize over available weights (not treat None as 0.0),
        # parent must have superseded_by="V2", and stage4_analysis["top1"] must exclude superseded parent.
        cfg = dict(self.base_cfg, budget_calls=13)

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                # Make codex proposal P? top1 with 9.0 across all dims, others 6.0.
                scores = {}
                ce = {}
                for pid in p["expected_proposal_ids"]:
                    is_codex = "codex" in p["proposals"][pid]["title"]
                    scores[pid] = {dn: (9.0 if is_codex else 6.0) for dn in self.dims}
                    if is_codex:
                        ce[pid] = [{"detail": "影响排序的反例", "evidence_anchor": "第1节", "impact_scope": "ranking"}]
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores, ce_by_pid=ce), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "v2_refactor":
                v2 = make_proposal("v2", mech="全面演进的自适应方案")
                v2.update({
                    "parent_proposal_id": p["top1_id"],
                    "inherited_mechanisms": ["原分层"],
                    "replaced_mechanisms": ["静态切自适应"],
                    "discarded_mechanisms": [],
                    "remaining_issues": [],
                    "addressed_disagreements": [x["id"] for x in p["selected_disagreements"]],
                    "changed_dimensions": ["可行性与落地性"],
                })
                return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "低于首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": f"# ADR\n\n采用 {top1}。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        s4 = res["deliberate"]["stage4_analysis"]
        parent_id = res["deliberate"]["stage2_matrix"]["top1"]
        self.assertEqual(s4["matrix"][parent_id].get("superseded_by"), "V2")
        self.assertEqual(s4["matrix"]["V2"]["weighted_score"], 9.0)
        self.assertEqual(s4["top1"], "V2")

    def test_premortem_only_budget_reserve_guard_and_one_way_deferred(self):
        # With budget_calls=11 in CLI mode (Stage 1=4 + Stage 2=4 -> rem_calls=3 == stage4_reserve),
        # premortem_only skips premortem without BudgetExhausted and records premortem_missing=True -> one_way forbids formal seal!
        cfg = dict(self.base_cfg, gate="one_way", budget_calls=11)

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                scores = {
                    pid: {dn: (9.0 if pid == "P1" else 6.0) for dn in self.dims}
                    for pid in p["expected_proposal_ids"]
                }
                ce = {p["expected_proposal_ids"][0]: [{"detail": "小瑕疵", "evidence_anchor": "第1段", "impact_scope": "minor"}]}
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores, ce_by_pid=ce), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                self.assertTrue(p["stage3"].get("premortem_missing"))
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1,
                    "seal_intent": "deferred",
                    "unblock_conditions": ["补跑单向门事前验尸"],
                    "rejected_alternatives": [{"route": other, "rejection_reason": "暂缓等待验尸"}],
                    "open_disagreements": p["open_disagreements"],
                    "revisit_triggers": ["预算放开后补齐事前验尸"],
                    "adr_markdown": "# ADR 暂缓\n\n因事前验尸缺预算，单向门暂缓。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "deferred"}),
                        "session": member, "transport": "test"}
            if st == "premortem":
                raise AssertionError("premortem must be skipped when rem_calls <= stage4_reserve")
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertTrue(res["jobs"]["premortem"].get("skipped"))
        self.assertTrue(res["deliberate"]["stage3"].get("premortem_missing"))
        self.assertEqual(res["deliberate"]["seal_status"], "deferred")
        self.assertLessEqual(res["budget"]["total_calls"], 11)

        # Also verify with budget_calls=13 that round 1 formal seal is rejected on one_way when premortem_missing=True!
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        d2 = Path(tmp2.name)
        cfg2 = dict(self.base_cfg, gate="one_way", budget_calls=13)
        # Force rem_calls=3 after Stage 2 via 2 format repairs in Stage 1 so premortem_only skips premortem, leaving budget for round 2!
        # Simpler: set budget_calls=13 and do 2 format repairs in Stage 1 -> total Stage 1+2 = 10 calls, rem=3 == stage4_reserve -> skips premortem -> Wait: then rem=3 only fits 1 round; let's verify check_gate_a / _evaluate_stage4_round directly via host mode!
        host_cfg = dict(
            self.base_cfg,
            members=["antigravity", "codex", "deepseek", "qoder", "claude"],
            initiator="antigravity",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
            budget_calls=9,  # Stage 1 (4) + Stage 2 (4) = 8 -> rem=1 == stage4_reserve(1) -> premortem skipped!
        )

        def host_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 方案"), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}), "session": member, "transport": "test"}
            if st == "blind_review":
                ce = {p["expected_proposal_ids"][0]: [{"detail": "小问题", "evidence_anchor": "第1段", "impact_scope": "minor"}]}
                return {"text": json.dumps(self._std_reviews(p, ce_by_pid=ce), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False), "session": member, "transport": "test"}
            raise AssertionError(st)

        (d2 / "request.json").write_text(json.dumps(host_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", host_client):
            engine.run_team(d2)
            engine.submit_host_turn(d2, json.dumps({
                "decision_question": host_cfg["topic"], "hard_constraints": ["C1"],
                "scoring_dims": self.dims, "weights": {d: 0.25 for d in self.dims},
                "gate": "one_way", "revisit_triggers": ["R1"],
            }, ensure_ascii=False))
            s_wait = engine.run_team(d2)
            self.assertEqual(s_wait["awaiting"]["job"], "synthesize/1")
            top1 = s_wait["deliberate"]["stage4_analysis"]["top1"]
            other = [k for k in s_wait["deliberate"]["proposals"] if k != top1][0]
            engine.submit_host_turn(d2, json.dumps({
                "chosen_route": top1, "seal_intent": "seal",
                "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                "open_disagreements": [], "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                "adr_markdown": "# ADR 试图正式签收\n",
            }, ensure_ascii=False))
            s_revise = engine.run_team(d2)
            # Formal seal must be rejected -> pauses at synthesize/2!
            self.assertEqual(s_revise["phase"], "awaiting_host")
            self.assertEqual(s_revise["awaiting"]["job"], "synthesize/2")

    def test_one_way_unverified_route_blocks_conditional_seal(self):
        # Challenger #1: one_way gate + route_verified=False must block conditional_seal override!
        host_cfg = dict(
            self.base_cfg,
            gate="one_way",
            members=["antigravity", "codex", "deepseek", "qoder", "claude"],
            initiator="antigravity",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
        )

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 方案"), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "baseline_proposal":
                prop = make_proposal("claude-base", mech="claude 独立基线")
                prop.update({"assessment": "含可执行路线", "checks": ["c1"], "has_executable_route": True})
                return {"text": json.dumps(prop, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "blind_review":
                scores = {}
                for pid in p["expected_proposal_ids"]:
                    if "claude" in p["proposals"][pid]["title"]:
                        scores[pid] = {dn: 9.5 for dn in self.dims}
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review_substitute":
                raise RuntimeError("substitute offline")
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "revise", "sha256": p["sha256"], "reason": "V1 缺证据",
                    "gate_b": make_gate_b(failed=("V1",), unverified=("V2",)),
                    "finding": {"issue": "V1 缺证据", "change": "补证据"},
                }, ensure_ascii=False), "session": member, "transport": "test"}
            raise AssertionError(st)

        (self.dir / "request.json").write_text(json.dumps(host_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", client):
            engine.run_team(self.dir)
            engine.submit_host_turn(self.dir, json.dumps({
                "decision_question": host_cfg["topic"], "hard_constraints": ["C1"],
                "scoring_dims": self.dims, "weights": {d: 0.25 for d in self.dims},
                "gate": "one_way", "revisit_triggers": ["R1"],
            }, ensure_ascii=False))
            s_wait = engine.run_team(self.dir)
            base_pid = [k for k, lin in s_wait["deliberate"]["lineage"].items() if lin["derived_from_baseline"]][0]
            other = [k for k in s_wait["deliberate"]["proposals"] if k != base_pid][0]
            engine.submit_host_turn(self.dir, json.dumps({
                "chosen_route": base_pid,
                "seal_intent": "conditional_seal",
                "override_v_codes": ["V1"],
                "residual_risk": "替补未完成",
                "owner": "antigravity",
                "reopen_trigger": "R1",
                "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                "open_disagreements": [],
                "rollback_plan": "回滚",
                "revisit_triggers": ["R1"],
                "adr_markdown": "# ADR\n\n尝试对未核验基线条件豁免。\n",
            }, ensure_ascii=False))
            s_next = engine.run_team(self.dir)
            self.assertEqual(s_next["phase"], "awaiting_host")
            self.assertEqual(s_next["awaiting"]["job"], "synthesize/2")

        # Also verify check_gate_a() directly rejects conditional_seal when route_verified=False.
        t = engine.Team(self.dir, host_cfg, {"phase": "running", "events": [], "jobs": {}, "deliberate": {
            "frozen": {"gate": "one_way"}, "stage4_analysis": {"top1": "P1", "weights": {"a": 1}, "sensitivity": {}, "missing_evidence": []},
            "open_disagreements": [],
        }})
        with self.assertRaises(engine.Blocked):
            delib.check_gate_a(t, {
                "chosen_route": "P1", "seal_intent": "conditional_seal", "override_v_codes": ["V1"],
                "residual_risk": "r", "owner": "antigravity", "reopen_trigger": "rt",
                "rejected_alternatives": [{"route": "P2", "rejection_reason": "no"}],
                "open_disagreements": [], "rollback_plan": "rb", "revisit_triggers": ["R1"],
                "adr_markdown": "# ADR\n",
            }, {"sha256": delib.digest("# ADR\n")}, route_verified=False, failed_v_codes=("V1",))

    def test_budget_15_dispatches_review_substitute_and_cli_substitute_revise_advances_round2(self):
        # Combines Reviewer #6, #7, Challenger #2, #3:
        # - budget_calls=15 (Stage1=4 + Stage2=4 + Stage3=3 + synth/1=1 + review/1=1 -> rem=2) MUST dispatch review_substitute/1!
        # - CLI mode where claude returns verdict="pass" (recused) and review_substitute/1 returns verdict="revise" (subjective or V1 fail)
        #   advances cleanly to Round 2 with sub_val's finding, and populates OD-SUB-SUBJ fields without duplicates.
        cfg = dict(self.base_cfg, budget_calls=18)
        sub_rounds = []

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "baseline_proposal":
                prop = make_proposal("claude-base", mech="claude 独立基线机制")
                prop.update({"assessment": "可执行基线", "checks": ["c1"], "has_executable_route": True})
                return {"text": json.dumps(prop, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "blind_review":
                scores = {}
                ce = {}
                for pid in p["expected_proposal_ids"]:
                    if "claude" in p["proposals"][pid]["title"]:
                        scores[pid] = {dn: 9.5 for dn in self.dims}
                        ce[pid] = [{"detail": "基线需补强边界", "evidence_anchor": "第1节", "impact_scope": "ranking"}]
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores, ce_by_pid=ce), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "v2_refactor":
                v2 = make_proposal("v2", mech="基线衍生重构方案")
                v2.update({
                    "parent_proposal_id": p["top1_id"],
                    "inherited_mechanisms": ["基线核查"], "replaced_mechanisms": ["重构边界"],
                    "discarded_mechanisms": [], "remaining_issues": [],
                    "addressed_disagreements": [x["id"] for x in p["selected_disagreements"]],
                    "changed_dimensions": ["可行性与落地性"],
                })
                return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "v2_rereview":
                return {"text": json.dumps({
                    "v2_id": p["v2_id"], "steelman": "基线衍生 v2 提升了落地稳定性与边界清晰度。",
                    "changed_dim_scores": {"可行性与落地性": {"score": 9.8, "evidence_anchor": "v2 步骤1"}},
                    "unchanged_dims": p["unchanged_dimensions"], "counterexamples_or_gaps": [],
                    "flip_condition": "若压测超时则改判", "verdict_note": "增量重构后整体方案可行性提升显著。",
                    "conflict_disclosure": p.get("conflict_disclosure") or "已披露",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "synthesize":
                chosen = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != chosen][0]
                if p["round"] == 2:
                    self.assertIn("finding", p["previous_review"])
                return {"text": json.dumps({
                    "chosen_route": chosen, "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": f"# ADR R{p['round']}\n\n选定 {chosen}。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "基线衍生路线本席局部回避",
                    "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review_substitute":
                sub_rounds.append(p["round"])
                if p["round"] == 1:
                    return {"text": json.dumps({
                        "verdict": "revise", "sha256": p["sha256"], "reason": "替补发现 V1 缺压测锚点",
                        "gate_b": make_gate_b(failed=("V1",)),
                        "finding": {"issue": "V1 缺压测锚点", "change": "补写第 1 节数据"},
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "替补核验通过",
                    "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertEqual(sub_rounds, [1, 2])
        self.assertEqual(res["review"]["round"], 2)
        # Verify counterexample candidate_disagreements have mandatory fields.
        for item in res["deliberate"].get("candidate_disagreements", []):
            for req_k in ("affected_decision", "missing_evidence", "revisit_trigger"):
                self.assertTrue(item.get(req_k), f"Missing {req_k} in {item}")

        # Verify budget_calls=15 (13 calls before review_substitute -> rem=2) does NOT skip review_substitute!
        tmp_15 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_15.cleanup)
        d_15 = Path(tmp_15.name)
        cfg_15 = dict(self.base_cfg, budget_calls=15)
        sub_15 = []

        def client_15(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            if p["stage"] == "review_substitute":
                sub_15.append(p["round"])
                # Subjective score-only veto downgraded -> populates OD-SUB-SUBJ-1 with mandatory fields!
                return {"text": json.dumps({
                    "verdict": "revise", "sha256": p["sha256"], "reason": "该方案分低，得分不如其他方案",
                    "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            return client(member, prompt, **kwargs)

        (d_15 / "request.json").write_text(json.dumps(cfg_15, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", client_15):
            r_15 = engine.run_team(d_15)
        self.assertEqual(r_15["phase"], "completed", r_15.get("reason"))
        self.assertEqual(sub_15, [1])
        self.assertEqual(r_15["budget"]["total_calls"], 15)
        sub_ods = [od for od in r_15["deliberate"]["open_disagreements"] if od.get("id") == "OD-SUB-SUBJ-1"]
        self.assertEqual(len(sub_ods), 1)
        for req_k in ("affected_decision", "missing_evidence", "revisit_trigger"):
            self.assertTrue(sub_ods[0].get(req_k))

    def test_synthesize_and_gate_a_use_stage4_top1_when_v2_overtakes_p1(self):
        # Challenger #4: when V2 overtakes P1 in stage4_analysis["top1"], choosing V2 without deviation_rationale
        # must pass accept_deliberate("synthesize"), while choosing P1 without deviation_rationale must fail!
        data = {
            "mode": "deliberate",
            "gate": "one_way",
            "proposals": {"P1": {}, "P2": {}, "V2": {}},
            "stage2_matrix": {"top1": "P1"},
            "stage4_analysis": {"top1": "V2"},
        }
        base_synth = {
            "seal_intent": "seal",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
            "open_disagreements": [],
            "rollback_plan": "一键切回",
            "revisit_triggers": ["R1"],
            "adr_markdown": "# ADR\n\n采用 V2。\n",
        }
        # Choosing V2 (stage4 top1) without deviation_rationale succeeds!
        ok = delib.accept_deliberate("synthesize", json.dumps({"chosen_route": "V2", **base_synth}, ensure_ascii=False), data)
        self.assertEqual(ok["chosen_route"], "V2")
        # Choosing P1 (stage2 top1, NOT stage4 top1) without deviation_rationale raises SchemaError!
        with self.assertRaises(engine.SchemaError) as ctx:
            delib.accept_deliberate("synthesize", json.dumps({"chosen_route": "P1", **base_synth}, ensure_ascii=False), data)
        self.assertIn("deviation_rationale", ctx.exception.missing_keys)

    def test_partial_override_round1_recovers_in_round2_cli_and_host(self):
        # Challenger 2 Bug 1: Round 1 partial override_v_codes=["V1"] on ("V1", "V2") -> revise,
        # must NOT self-block before Round 2; Round 2 fixes both -> review/2 passes and completes!
        def make_client():
            def client(member, prompt, **kwargs):
                p = json.loads(prompt.splitlines()[-1])
                st = p["stage"]
                if st == "proposal":
                    return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "baseline_proposal":
                    return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                            "session": member, "transport": "test"}
                if st == "blind_review":
                    return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
                if st == "premortem":
                    chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                               "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                    return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                            "session": member, "transport": "test"}
                if st == "synthesize":
                    top1 = p["stage4_analysis"]["top1"]
                    other = [k for k in p["proposals"] if k != top1][0]
                    if p["round"] == 1:
                        return {"text": json.dumps({
                            "chosen_route": top1, "seal_intent": "conditional_seal",
                            "override": True, "override_v_codes": ["V1"],
                            "residual_risk": "部分压测待补", "owner": "codex", "reopen_trigger": "上线 7 天复测",
                            "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                            "open_disagreements": p["open_disagreements"],
                            "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                            "adr_markdown": "# ADR R1\n\n尝试部分豁免 V1。\n",
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    return {"text": json.dumps({
                        "chosen_route": top1, "seal_intent": "seal",
                        "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                        "open_disagreements": p["open_disagreements"],
                        "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                        "adr_markdown": "# ADR R2\n\nV1 与 V2 均已补齐。\n",
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "review":
                    if p["round"] == 1:
                        return {"text": json.dumps({
                            "verdict": "revise", "sha256": p["sha256"], "reason": "V1 与 V2 均未过",
                            "gate_b": make_gate_b(failed=("V1", "V2")),
                            "finding": {"issue": "V1/V2 缺证据", "change": "补证据"},
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    return {"text": json.dumps({
                        "verdict": "pass", "sha256": p["sha256"], "reason": "R2 全部通过",
                        "gate_b": make_gate_b(),
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                if st == "seal":
                    return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                            "session": member, "transport": "test"}
                raise AssertionError(st)
            return client

        # 1. CLI mode
        res_cli = self._run_cli(dict(self.base_cfg, budget_calls=18), make_client())
        self.assertEqual(res_cli["phase"], "completed", res_cli.get("reason"))
        self.assertIn("review/2", res_cli["jobs"])
        self.assertEqual(res_cli["review"]["round"], 2)
        self.assertEqual(res_cli["deliberate"]["seal_status"], "seal")
        self.assertEqual(res_cli["deliberate"]["overridden_v_codes"], [])
        self.assertNotIn("主持人一次性豁免", delib.render_deliberate_discussion(res_cli, self.base_cfg))

        # 2. Host mode
        tmp_host = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_host.cleanup)
        dh = Path(tmp_host.name)
        host_cfg = dict(
            self.base_cfg,
            members=["antigravity", "codex", "deepseek", "qoder", "claude"],
            initiator="antigravity",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
            budget_calls=18,
        )
        (dh / "request.json").write_text(json.dumps(host_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", make_client()):
            engine.run_team(dh)
            engine.submit_host_turn(dh, json.dumps({
                "decision_question": host_cfg["topic"], "hard_constraints": ["C1"],
                "scoring_dims": self.dims, "weights": {d: 0.25 for d in self.dims},
                "gate": "one_way", "revisit_triggers": ["R1"],
            }, ensure_ascii=False))
            s1 = engine.run_team(dh)
            self.assertEqual(s1["awaiting"]["job"], "synthesize/1")
            top1 = s1["deliberate"]["stage4_analysis"]["top1"]
            other = [k for k in s1["deliberate"]["proposals"] if k != top1][0]
            engine.submit_host_turn(dh, json.dumps({
                "chosen_route": top1, "seal_intent": "conditional_seal",
                "override": True, "override_v_codes": ["V1"],
                "residual_risk": "部分压测待补", "owner": "antigravity", "reopen_trigger": "7天复测",
                "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                "open_disagreements": [], "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                "adr_markdown": "# Host ADR R1\n\n尝试部分豁免。\n",
            }, ensure_ascii=False))
            s2 = engine.run_team(dh)
            self.assertEqual(s2["phase"], "awaiting_host")
            self.assertEqual(s2["awaiting"]["job"], "synthesize/2")
            engine.submit_host_turn(dh, json.dumps({
                "chosen_route": top1, "seal_intent": "seal",
                "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                "open_disagreements": [], "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                "adr_markdown": "# Host ADR R2\n\n已补齐全部证据。\n",
            }, ensure_ascii=False))
            s3 = engine.run_team(dh)
            self.assertEqual(s3["phase"], "awaiting_host")
            self.assertEqual(s3["awaiting"]["job"], "seal")
            self.assertIn("review/2", s3["jobs"])
            engine.submit_host_turn(dh, json.dumps({
                "publish": True, "sha256": s3["awaiting"]["sha256"], "seal_type": "seal",
            }, ensure_ascii=False))
            s4 = engine.run_team(dh)
        self.assertEqual(s4["phase"], "completed", s4.get("reason"))
        self.assertIn("review/2", s4["jobs"])
        self.assertEqual(s4["review"]["round"], 2)
        self.assertEqual(s4["deliberate"]["seal_status"], "seal")
        self.assertEqual(s4["deliberate"]["overridden_v_codes"], [])
        self.assertNotIn("主持人一次性豁免", delib.render_deliberate_discussion(s4, host_cfg))

    def test_gate_a_rejects_od_subj_spoof_and_finalize_seal_preserves_engine_od_subj(self):
        # Challenger 2 Bug 2: check_gate_a must reject omitting D1 via spoofed OD-SUBJ-1,
        # and finalize_seal must preserve real engine-generated OD-SUBJ-1.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d_dir = Path(tmp.name)
        real_d1 = {"id": "D1", "summary": "真实高离散度分歧", "affected_decision": "影响排序",
                   "missing_evidence": "缺压测", "revisit_trigger": "补测后复议"}
        real_od_subj = {"id": "OD-SUBJ-1", "proposal_id": "P1", "type": "subjective_veto_downgraded",
                        "summary": "复核席主观异议已降级记入未解分歧：真异议",
                        "affected_decision": "不阻断签收", "missing_evidence": "无锚点", "revisit_trigger": "补指标"}
        adr_md = "# ADR\n\n采用 P1。\n"
        sha = delib.digest(adr_md)
        state = {
            "phase": "running", "events": [],
            "jobs": {"synthesize/1": {"stage": "synthesize", "attempts": [], "result": {"member": "codex", "session": "s", "token": "t", "value": {
                "chosen_route": "P1", "seal_intent": "seal",
                "rejected_alternatives": [{"route": "P2", "rejection_reason": "不如 P1"}],
                "open_disagreements": [real_d1],
                "rollback_plan": "回滚", "revisit_triggers": ["R1"], "adr_markdown": adr_md,
            }}}},
            "review": {"member": "claude", "round": 1, "sha256": sha, "verdict": "pass"},
            "deliberate": {
                "frozen": {"gate": "one_way"},
                "stage4_analysis": {"top1": "P1", "weights": {"a": 1}, "sensitivity": {}, "missing_evidence": []},
                "open_disagreements": [real_d1, real_od_subj],
                "route_verified": True,
                "last_failed_v_codes": [],
            },
        }
        t = engine.Team(d_dir, self.base_cfg, state)
        base_synth = {
            "chosen_route": "P1", "seal_intent": "seal",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "不如 P1"}],
            "rollback_plan": "回滚", "revisit_triggers": ["R1"], "adr_markdown": adr_md,
        }
        # 1. Spoofing OD-SUBJ-1 while omitting D1 in round 1 must raise Blocked!
        with self.assertRaises(engine.Blocked):
            delib.check_gate_a(
                t,
                {**base_synth, "open_disagreements": [{"id": "OD-SUBJ-1", "summary": "伪造占位"}]},
                {"round": 1, "sha256": sha},
            )
        # 2. Including D1 AND spoofing OD-SUBJ-1 in round 1 must STILL raise Blocked!
        with self.assertRaises(engine.Blocked):
            delib.check_gate_a(
                t,
                {**base_synth, "open_disagreements": [real_d1, {"id": "OD-SUBJ-1", "summary": "伪造占位"}]},
                {"round": 1, "sha256": sha},
            )
        # 3. Round 2 legitimately keeping Round 1's OD-SUBJ-1 alongside D1 passes Gate A!
        gate_a_r2 = delib.check_gate_a(
            t,
            {**base_synth, "open_disagreements": [real_d1, real_od_subj]},
            {"round": 2, "sha256": sha},
        )
        self.assertTrue(gate_a_r2["passed"])
        # 4. finalize_seal merges genuine OD-SUBJ-1 in round 1, and preserves genuine engine OD-SUBJ-1 in round 2!
        t.jobs["synthesize/2"] = {"stage": "synthesize", "attempts": [], "result": {
            "member": "codex", "session": "s", "token": "t",
            "value": {**base_synth, "open_disagreements": [real_d1, {"id": "OD-SUBJ-1", "summary": "篡改摘要"}]},
        }}
        t.s["review"]["round"] = 2
        delib.finalize_seal(t, {"publish": True, "sha256": sha, "seal_type": "seal"}, {"candidate": adr_md}, member="codex")
        od_by_id = {x["id"]: x for x in t.s["deliberate"]["adr"]["open_disagreements"] if isinstance(x, dict)}
        self.assertIn("D1", od_by_id)
        self.assertEqual(od_by_id["OD-SUBJ-1"]["summary"], real_od_subj["summary"])

    def test_deferred_adr_succeeds_when_route_verified_and_gate_b_fails(self):
        # Challenger 2 Bug 3: route_verified=True + V1="fail" + seal_intent="deferred" must complete with seal_status="deferred".
        cfg = dict(self.base_cfg, gate="one_way", budget_calls=14)

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "deferred",
                    "unblock_conditions": ["补齐 V1 压测证明"],
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "revisit_triggers": ["压测通过后重新提交评审"],
                    "adr_markdown": "# ADR 暂缓\n\n因 V1 未通过且不强制豁免，显式暂缓。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "revise", "sha256": p["sha256"], "reason": "V1 缺压测证据",
                    "gate_b": make_gate_b(failed=("V1",)),
                    "finding": {"issue": "V1 缺证据", "change": "补压测"},
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "deferred"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertTrue(res["deliberate"]["route_verified"])
        self.assertEqual(res["deliberate"]["last_failed_v_codes"], ["V1"])
        self.assertEqual(res["deliberate"]["seal_status"], "deferred")
        self.assertEqual(res["seal"]["seal_type"], "deferred")

    def test_full_refactor_budget_reserve_guard_with_stage1_repairs(self):
        # Challenger 2 Bug 4: 3 Stage 1 repairs under budget_calls=14 leaves rem_calls=3 == stage4_reserve,
        # so full_refactor MUST skip v2_refactor cleanly and complete Stage 4 without BudgetExhausted at seal.
        cfg = dict(self.base_cfg, gate="one_way", budget_calls=14)

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                if p.get("attempt", 1) == 1 and not p.get("format_repair"):
                    return {"text": '{"title": "incomplete"}', "session": member, "transport": "test"}
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                # Trigger high dispersion -> full_refactor
                scores = {}
                for pid in p["expected_proposal_ids"]:
                    scores[pid] = {dn: (9.5 if member == "claude" else 4.0) for dn in self.dims}
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st in ("v2_refactor", "premortem", "v2_rereview"):
                raise AssertionError(f"{st} must be skipped when rem_calls <= stage4_reserve")
            if st == "synthesize":
                self.assertTrue(p["stage3"].get("premortem_missing"))
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "deferred",
                    "unblock_conditions": ["预算充足后补跑 v2 重构与事前验尸"],
                    "rejected_alternatives": [{"route": other, "rejection_reason": "暂缓对比"}],
                    "open_disagreements": p["open_disagreements"],
                    "revisit_triggers": ["扩容预算后复议"],
                    "adr_markdown": "# ADR 暂缓\n\n因预算预留 Stage 4 而跳过 Stage 3 重构，单向门暂缓。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "deferred"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertEqual(res["deliberate"]["stage3"]["branch"], "full_refactor")
        self.assertTrue(res["jobs"]["v2_refactor"].get("skipped"))
        self.assertTrue(res["deliberate"]["stage3"].get("premortem_missing"))
        self.assertEqual(res["deliberate"]["seal_status"], "deferred")
        self.assertLessEqual(res["budget"]["total_calls"], 14)

    def test_seal_type_mismatch_rejected_across_accept_verify_finalize_and_recovers_on_repair(self):
        # Challenger 3 Bug: seal_type must match Gate-A-verified expected seal_type across
        # accept_deliberate("seal"), verify_pre_seal(), and finalize_seal().
        sha = delib.digest("# ADR\n\n测试正文。\n")

        # 1. accept_deliberate("seal") raises SchemaError on mismatched seal_type
        for expected_st, wrong_st in (
            ("deferred", "seal"),
            ("limited_pilot", "seal"),
            ("conditional_seal", "seal"),
            ("seal", "deferred"),
        ):
            with self.subTest(expected=expected_st, wrong=wrong_st):
                with self.assertRaises(engine.SchemaError) as ctx:
                    delib.accept_deliberate(
                        "seal",
                        json.dumps({"publish": True, "sha256": sha, "seal_type": wrong_st}),
                        {"sha256": sha, "seal_type": expected_st},
                    )
                self.assertIn("seal_type", ctx.exception.invalid_fields)

        # 2. verify_pre_seal() and finalize_seal() directly reject mismatched seal_type even if data omits seal_type
        for expected_st, synth_extra, route_ver, failed_v in (
            (
                "deferred",
                {
                    "seal_intent": "deferred",
                    "unblock_conditions": ["补齐 V1"],
                    "revisit_triggers": ["R1"],
                },
                True,
                ["V1"],
            ),
            (
                "limited_pilot",
                {
                    "seal_intent": "limited_pilot",
                    "unreviewed_notice": True,
                    "v1_v5_passed": False,
                    "pilot_scope": "5% 灰度",
                    "stop_loss_signals": ["错误率 > 1%"],
                    "rollback_condition": "立即切回",
                    "deviation_rationale": "基线未获替补复核",
                    "revisit_triggers": ["48h 复盘"],
                },
                False,
                [],
            ),
            (
                "conditional_seal",
                {
                    "seal_intent": "conditional_seal",
                    "override": True,
                    "override_v_codes": ["V1"],
                    "residual_risk": "部分压测待补",
                    "owner": "codex",
                    "reopen_trigger": "7天复测",
                    "rollback_plan": "回滚",
                    "revisit_triggers": ["R1"],
                },
                True,
                ["V1"],
            ),
        ):
            with self.subTest(direct_reject=expected_st):
                tmp_d = tempfile.TemporaryDirectory()
                self.addCleanup(tmp_d.cleanup)
                adr_md = "# ADR\n\n测试正文。\n"
                adr_sha = delib.digest(adr_md)
                gate_mode = "two_way" if expected_st == "limited_pilot" else "one_way"
                synth_val = {
                    "chosen_route": "P1",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "不如 P1"}],
                    "open_disagreements": [],
                    "adr_markdown": adr_md,
                    **synth_extra,
                }
                t = engine.Team(
                    Path(tmp_d.name),
                    dict(self.base_cfg, gate=gate_mode),
                    {
                        "phase": "running",
                        "events": [],
                        "jobs": {
                            "synthesize/1": {
                                "stage": "synthesize",
                                "attempts": [],
                                "result": {"member": "codex", "session": "s", "token": "t", "value": synth_val},
                            }
                        },
                        "review": {"member": "claude", "round": 1, "sha256": adr_sha, "verdict": "pass"},
                        "deliberate": {
                            "frozen": {"gate": gate_mode},
                            "stage4_analysis": {"top1": "P1", "weights": {"a": 1}, "sensitivity": {}, "missing_evidence": []},
                            "open_disagreements": [],
                            "route_verified": route_ver,
                            "last_failed_v_codes": failed_v,
                            "seal_status": expected_st,
                        },
                    },
                )
                bad_seal = {"publish": True, "sha256": adr_sha, "seal_type": "seal"}
                with self.assertRaises(ValueError):
                    delib.verify_pre_seal(t, bad_seal, {"candidate": adr_md})
                with self.assertRaises(ValueError):
                    delib.finalize_seal(t, bad_seal, {"candidate": adr_md}, member="codex")
                self.assertNotIn("seal", t.s)

        # 3. End-to-end CLI run: deferred (one_way, V1="fail") receiving seal_type="seal"
        # (a) without repair -> blocks (never upgrades to "seal"); (b) with R2 targeted repair -> recovers as "deferred"
        for fix_on_repair in (False, True):
            with self.subTest(cli_fix_on_repair=fix_on_repair):
                cfg = dict(self.base_cfg, gate="one_way", budget_calls=15)
                seal_prompts = []

                def cli_deferred_client(member, prompt, **kwargs):
                    p = json.loads(prompt.splitlines()[-1])
                    st = p["stage"]
                    if st == "proposal":
                        return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                                "session": member, "transport": "test"}
                    if st == "baseline_proposal":
                        return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                                "session": member, "transport": "test"}
                    if st == "blind_review":
                        return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "premortem":
                        chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                                   "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                        return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                                "session": member, "transport": "test"}
                    if st == "synthesize":
                        top1 = p["stage4_analysis"]["top1"]
                        other = [k for k in p["proposals"] if k != top1][0]
                        return {"text": json.dumps({
                            "chosen_route": top1, "seal_intent": "deferred",
                            "unblock_conditions": ["补齐 V1 压测证明"],
                            "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                            "open_disagreements": p["open_disagreements"],
                            "revisit_triggers": ["压测通过后重新提交评审"],
                            "adr_markdown": "# ADR 暂缓\n\n因 V1 未通过显式暂缓。\n",
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "review":
                        return {"text": json.dumps({
                            "verdict": "revise", "sha256": p["sha256"], "reason": "V1 缺压测证据",
                            "gate_b": make_gate_b(failed=("V1",)),
                            "finding": {"issue": "V1 缺证据", "change": "补压测"},
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "seal":
                        seal_prompts.append(p)
                        if fix_on_repair and p.get("format_repair") is True:
                            self.assertIn("seal_type", p.get("invalid_fields", {}))
                            return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": p["seal_type"]}),
                                    "session": member, "transport": "test"}
                        return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                                "session": member, "transport": "test"}
                    raise AssertionError(st)

                tmp_cli = tempfile.TemporaryDirectory()
                self.addCleanup(tmp_cli.cleanup)
                d_cli = Path(tmp_cli.name)
                (d_cli / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                with patch.object(engine, "call", cli_deferred_client):
                    res = engine.run_team(d_cli)
                self.assertGreaterEqual(len(seal_prompts), 2)
                if fix_on_repair:
                    self.assertEqual(res["phase"], "completed", res.get("reason"))
                    self.assertEqual(res["deliberate"]["seal_status"], "deferred")
                    self.assertEqual(res["seal"]["seal_type"], "deferred")
                    self.assertTrue(res["jobs"]["seal"].get("format_repair_used"))
                else:
                    self.assertEqual(res["phase"], "blocked")
                    self.assertEqual(res["block_category"], "technical")
                    self.assertIn("seal_type", res["reason"])
                    self.assertNotIn("seal", res)

        # 4. End-to-end Host run: two_way limited_pilot (route_verified=False) rejects seal_type="seal" cleanly
        tmp_host = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_host.cleanup)
        dh = Path(tmp_host.name)
        host_cfg = dict(
            self.base_cfg,
            members=["antigravity", "codex", "deepseek", "qoder", "claude"],
            initiator="antigravity",
            host_initiator=True,
            member_config={"antigravity": {"transport": "host"}},
            gate="two_way",
            allow_unreviewed_two_way_pilot=True,
            budget_calls=18,
        )

        def host_pilot_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                prop = make_proposal("claude-base", mech="claude 基线机制")
                prop.update({"assessment": "含可执行路线", "checks": ["c1"], "has_executable_route": True})
                return {"text": json.dumps(prop, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "blind_review":
                scores = {}
                for pid in p["expected_proposal_ids"]:
                    if "claude" in p["proposals"][pid]["title"]:
                        scores[pid] = {dim: 9.5 for dim in self.dims}
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "基线局部回避",
                    "gate_b": make_gate_b(unverified=("V1",)),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review_substitute":
                raise RuntimeError("substitute offline")
            raise AssertionError(st)

        (dh / "request.json").write_text(json.dumps(host_cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", host_pilot_client):
            engine.run_team(dh)
            engine.submit_host_turn(dh, json.dumps({
                "decision_question": host_cfg["topic"], "hard_constraints": ["C1"],
                "scoring_dims": self.dims, "weights": {d: 0.25 for d in self.dims},
                "gate": "two_way", "revisit_triggers": ["R1"],
            }, ensure_ascii=False))
            s1 = engine.run_team(dh)
            self.assertEqual(s1["awaiting"]["job"], "synthesize/1")
            top1 = s1["deliberate"]["stage4_analysis"]["top1"]
            other = [k for k in s1["deliberate"]["proposals"] if k != top1][0]
            engine.submit_host_turn(dh, json.dumps({
                "chosen_route": top1,
                "seal_intent": "limited_pilot",
                "unreviewed_notice": True,
                "v1_v5_passed": False,
                "pilot_scope": "仅 5% 灰度流量",
                "stop_loss_signals": ["错误率 > 0.5%"],
                "rollback_condition": "连续报错立即回滚",
                "deviation_rationale": "替补离线，仅做双向门限量试行",
                "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                "open_disagreements": [],
                "revisit_triggers": ["试行满 48 小时"],
                "adr_markdown": "# Host 限量试行 ADR\n\n未经独立复核，仅限量试行。\n",
            }, ensure_ascii=False))
            s_seal = engine.run_team(dh)
            self.assertEqual(s_seal["phase"], "awaiting_host")
            self.assertEqual(s_seal["awaiting"]["job"], "seal")
            self.assertEqual(s_seal["jobs"]["seal"]["pending"]["seal_type"], "limited_pilot")
            self.assertEqual(s_seal["deliberate"]["seal_status"], "limited_pilot")
            with self.assertRaises(engine.SchemaError):
                engine.submit_host_turn(dh, json.dumps({
                    "publish": True, "sha256": s_seal["awaiting"]["sha256"], "seal_type": "seal",
                }))
            status_mid = json.loads((dh / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status_mid["phase"], "awaiting_host")
            done = engine.submit_host_turn(dh, json.dumps({
                "publish": True, "sha256": s_seal["awaiting"]["sha256"], "seal_type": "limited_pilot",
            }))
        self.assertEqual(done["phase"], "completed", done.get("reason"))
        self.assertEqual(done["deliberate"]["seal_status"], "limited_pilot")
        self.assertEqual(done["seal"]["seal_type"], "limited_pilot")

    def test_synthesize_missing_open_disagreement_id_triggers_r2_repair_and_recovers(self):
        # Step 1.1: dropping input D1 from synthesize.open_disagreements raises SchemaError
        # with expected_schema preserving D1, allowing R2 repair to recover before Gate A.
        d1_item = {
            "id": "D1",
            "summary": "P1 在维度「可行性与落地性」分歧显著",
            "affected_decision": "影响排序",
            "missing_evidence": "待补压测",
            "revisit_trigger": "压测后重评",
        }
        bad_synth = {
            "chosen_route": "P1",
            "seal_intent": "seal",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本较高"}],
            "open_disagreements": [],
            "rollback_plan": "切回原系统",
            "revisit_triggers": ["错误率 > 1%"],
            "adr_markdown": "# ADR\n\n选择 P1。\n",
        }
        with self.assertRaises(engine.SchemaError) as ctx:
            delib.accept_deliberate(
                "synthesize",
                json.dumps(bad_synth, ensure_ascii=False),
                {"mode": "deliberate", "gate": "one_way", "proposals": {"P1": {}, "P2": {}}, "open_disagreements": [d1_item]},
            )
        self.assertIn("open_disagreements", ctx.exception.invalid_fields)
        self.assertIn("D1", ctx.exception.invalid_fields["open_disagreements"])
        self.assertEqual(ctx.exception.expected_schema["open_disagreements"], [d1_item])

        # Also verify repair_schema_for_stage helpers (Step 1.2)
        base_false_schema = delib.repair_schema_for_stage("baseline_proposal", {"has_executable_route": False})
        self.assertEqual(set(base_false_schema), {"assessment", "checks", "has_executable_route"})
        base_true_schema = delib.repair_schema_for_stage("baseline_proposal", {"has_executable_route": True})
        self.assertIn("core_mechanism", base_true_schema)
        rev_schema = delib.repair_schema_for_stage("review", {"sha256": "abc"})
        self.assertIn("finding", rev_schema)
        self.assertIn("issue", rev_schema["finding"])
        self.assertIn("change", rev_schema["finding"])
        v2_schema = delib.repair_schema_for_stage("v2_refactor", {"frozen": {"scoring_dims": [{"name": "consistency"}]}})
        self.assertEqual(v2_schema["changed_dimensions"], ["consistency"])

        # End-to-end R2 recovery when synthesize drops D1 on first attempt (4+4+1+2+2+1+1 = 15)
        cfg = dict(self.base_cfg, gate="one_way", budget_calls=15)
        synth_repairs = []

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                scores = {pid: {"可行性与落地性": 4.0 if member == "qoder" else 9.0} for pid in p["expected_proposal_ids"][:1]}
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "v2_refactor":
                v2 = make_proposal("v2", mech="自适应重构机制")
                v2.update({
                    "parent_proposal_id": p["top1_id"],
                    "inherited_mechanisms": ["原分层"],
                    "replaced_mechanisms": ["静态切自适应"],
                    "discarded_mechanisms": [],
                    "remaining_issues": [],
                    "addressed_disagreements": [x["id"] for x in p["selected_disagreements"]],
                    "changed_dimensions": ["可行性与落地性"],
                })
                return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "v2_rereview":
                return {"text": json.dumps({
                    "v2_id": p["v2_id"],
                    "steelman": "v2 版本用自适应熔断替代了静态阈值，解决了离散度高的问题。",
                    "changed_dim_scores": {"可行性与落地性": {"score": 8.5, "evidence_anchor": "熔断配置见 v2 第2步"}},
                    "unchanged_dims": p["unchanged_dimensions"],
                    "counterexamples_or_gaps": [],
                    "flip_condition": "若冷启动延迟高于 200ms 则回退",
                    "verdict_note": "v2 对关键分歧做出了实质回应。",
                    "conflict_disclosure": p.get("conflict_disclosure") or "无额外利益冲突",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "synthesize":
                if not p.get("format_repair"):
                    return {"text": json.dumps({
                        "chosen_route": "P1",
                        "seal_intent": "seal",
                        "deviation_rationale": "直接选 P1",
                        "rejected_alternatives": [{"route": "P2", "rejection_reason": "不如 P1"}],
                        "open_disagreements": [],
                        "rollback_plan": "切回",
                        "revisit_triggers": ["R1"],
                        "adr_markdown": "# ADR\n\n选择 P1。\n",
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                synth_repairs.append(p)
                preserved = p["expected_schema"]["open_disagreements"]
                return {"text": json.dumps({
                    "chosen_route": "P1",
                    "seal_intent": "seal",
                    "deviation_rationale": "直接选 P1",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "不如 P1"}],
                    "open_disagreements": preserved,
                    "rollback_plan": "切回",
                    "revisit_triggers": ["R1"],
                    "adr_markdown": "# ADR\n\n保留 D1 并选择 P1。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertEqual(len(synth_repairs), 1)
        self.assertTrue(any(x.get("id") == "D1" for x in res["deliberate"]["adr"]["open_disagreements"]))

    def test_one_way_stage3_budget_guard_falls_back_to_premortem_only(self):
        # Step 1.3: When 2 Stage 1 repairs leave rem_calls == stage4_reserve + 1 (4 calls) on one_way,
        # full_refactor must fall back directly to premortem_only (1 call) instead of dispatching v2_refactor
        # and skipping mandatory premortem!
        cfg = dict(self.base_cfg, gate="one_way", budget_calls=14)
        repaired_members = set()

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                if member in ("codex", "deepseek") and member not in repaired_members:
                    repaired_members.add(member)
                    return {"text": '{"title": "incomplete"}', "session": member, "transport": "test"}
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                scores = {pid: {"可行性与落地性": 4.0 if member == "qoder" else 9.0} for pid in p["expected_proposal_ids"][:1]}
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "v2_refactor":
                raise AssertionError("one_way with rem_calls == stage4_reserve + 1 must fall back to premortem_only without calling v2_refactor")
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": f"# ADR\n\n采用 {top1}。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertEqual(res["deliberate"]["stage3"]["branch"], "premortem_only")
        self.assertFalse(res["deliberate"]["stage3"].get("premortem_missing", False))
        self.assertTrue(res["jobs"]["v2_refactor"].get("skipped"))
        self.assertEqual(len((res["deliberate"]["stage3"].get("premortem") or {}).get("failure_chains", [])), 3)
        self.assertEqual(res["deliberate"]["seal_status"], "seal")
        self.assertEqual(res["budget"]["total_calls"], 14)

    def test_v2_rereview_hard_constraint_updates_screen_missing_evidence_and_open_disagreements(self):
        cfg = dict(self.base_cfg, gate="one_way", budget_calls=14)

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                ce_by_pid = {
                    pid: [{"detail": f"{pid} 存在跨区容灾硬约束缺口", "evidence_anchor": f"{pid} 退出路径", "impact_scope": "hard_constraint"}]
                    for pid in p["expected_proposal_ids"][:1]
                }
                return {"text": json.dumps(self._std_reviews(p, ce_by_pid=ce_by_pid), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "v2_refactor":
                v2 = make_proposal("v2", mech="重构后硬约束隔离机制")
                v2.update({
                    "parent_proposal_id": p["top1_id"],
                    "inherited_mechanisms": ["原核心路由"],
                    "replaced_mechanisms": ["静态切分 -> 跨区熔断"],
                    "discarded_mechanisms": ["单区写入"],
                    "remaining_issues": [],
                    "addressed_disagreements": [x["id"] for x in p["selected_disagreements"]],
                    "changed_dimensions": [self.dims[0]],
                })
                return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [
                    {"chain": "跨区脑裂导致双写冲突", "trigger_condition": "分区超时", "severity": "critical",
                     "early_signal": "epoch 冲突 > 0", "stop_loss_action": "立即冻结全局写"},
                    {"chain": "冷启动缓存击穿", "trigger_condition": "重启", "severity": "high",
                     "early_signal": "p99 > 400ms", "stop_loss_action": "限流降级"},
                    {"chain": "监控延迟盲区", "trigger_condition": "采样丢包", "severity": "medium",
                     "early_signal": "心跳丢失", "stop_loss_action": "切回保守只读"},
                ]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "v2_rereview":
                return {"text": json.dumps({
                    "v2_id": p["v2_id"],
                    "steelman": "v2 引入了跨区熔断并保持原路由优势。",
                    "changed_dim_scores": {self.dims[0]: {"score": 8.4, "evidence_anchor": "v2 实施步骤1"}},
                    "unchanged_dims": p["unchanged_dimensions"],
                    "counterexamples_or_gaps": [
                        {"detail": "分区期冻结写入缺少 RTO/RPO 书面佐证", "evidence_anchor": "v2 假设1", "impact_scope": "hard_constraint"},
                        {"detail": "重启类配置未纳入 2 秒回滚口径", "evidence_anchor": "v2 失败模式", "impact_scope": "reversibility"},
                    ],
                    "flip_condition": "若实测 RTO > 60s 则下调",
                    "verdict_note": "v2 仍有 hard_constraint 与 reversibility 缺口待核。",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "deferred",
                    "unblock_conditions": ["补齐 RTO/RPO 书面佐证"],
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "revisit_triggers": ["RTO/RPO 实测出炉后重评"],
                    "adr_markdown": "# ADR 暂缓\n\n因 V2 仍存在 hard_constraint 缺口，暂缓采纳。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "暂缓结论与缺口登记一致", "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "deferred"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        s4 = res["deliberate"]["stage4_analysis"]
        v2_hc = s4["hard_constraint_screen"]["V2"]
        self.assertFalse(v2_hc["passed"])
        self.assertTrue(any("分区期冻结写入" in f for f in v2_hc["flags"]))
        me_text = "\n".join(s4["missing_evidence"])
        self.assertIn("分区期冻结写入", me_text)
        self.assertIn("重启类配置未纳入 2 秒回滚口径", me_text)
        self.assertIn("跨区脑裂导致双写冲突", me_text)
        od_ids = {x.get("id") for x in res["deliberate"]["open_disagreements"] if isinstance(x, dict)}
        self.assertIn("D1", od_ids)
        self.assertIn("OD-V2-1", od_ids)
        disc = delib.render_deliberate_discussion(res, cfg)
        self.assertIn("D1", disc)
        self.assertIn("OD-V2-1", disc)

    def test_synthesize_rejects_non_dict_open_disagreements_even_when_input_empty(self):
        base_synth = {
            "chosen_route": "P1",
            "seal_intent": "seal",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "不如 P1"}],
            "rollback_plan": "切回",
            "revisit_triggers": ["R1"],
            "adr_markdown": "# ADR\n\n选择 P1。\n",
        }
        data = {"mode": "deliberate", "gate": "one_way", "proposals": {"P1": {}, "P2": {}}, "open_disagreements": []}
        for bad_ods in (["bad_str"], [123], [{}]):
            with self.subTest(bad_ods=bad_ods):
                with self.assertRaises(engine.SchemaError) as ctx:
                    delib.accept_deliberate("synthesize", json.dumps({**base_synth, "open_disagreements": bad_ods}), data)
                self.assertIn("open_disagreements", ctx.exception.invalid_fields)

    def test_stage4_reserve_recomputed_when_v2_refactor_pivots_to_baseline_parent(self):
        cfg = dict(self.base_cfg, gate="one_way", budget_calls=14)
        baseline_pid = [None]

        def client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                prop = make_proposal("claude-base", mech="claude 基线高可用机制")
                prop.update({"assessment": "独立基线可执行方案", "checks": ["核对回滚"], "has_executable_route": True})
                return {"text": json.dumps(prop, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "blind_review":
                scores = {}
                ce_by_pid = {}
                for pid in p["expected_proposal_ids"]:
                    title = str(p["proposals"][pid].get("title", ""))
                    if "claude-base" in title:
                        baseline_pid[0] = pid
                        scores[pid] = {d: 6.5 for d in self.dims}
                    else:
                        scores[pid] = {d: 8.5 for d in self.dims}
                first_pid = p["expected_proposal_ids"][0]
                ce_by_pid[first_pid] = [{"detail": "需补充限流边界", "evidence_anchor": "步骤1", "impact_scope": "ranking"}]
                return {"text": json.dumps(self._std_reviews(p, scores_by_pid=scores, ce_by_pid=ce_by_pid), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "v2_refactor":
                # Stage 2 top1 is non-baseline, but v2_refactor pivots to baseline_pid!
                bpid = baseline_pid[0] or "P4"
                self.assertNotEqual(p["top1_id"], bpid)
                v2 = make_proposal("v2", mech="基于基线方案重构的 V2 机制")
                v2.update({
                    "parent_proposal_id": bpid,
                    "inherited_mechanisms": ["基线核心路径"],
                    "replaced_mechanisms": ["静态校验 -> 自适应限流"],
                    "discarded_mechanisms": ["旧法"],
                    "remaining_issues": [],
                    "addressed_disagreements": [x["id"] for x in p["selected_disagreements"]],
                    "changed_dimensions": [self.dims[0]],
                })
                return {"text": json.dumps(v2, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "v2_rereview":
                raise AssertionError("v2_rereview must be skipped when V2 pivots to baseline-derived parent under 14-call budget")
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": "V2",
                    "seal_intent": "seal",
                    "deviation_rationale": "采用由基线衍生重构的 V2 方案",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如 V2"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "一键回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": "# ADR\n\n采用基线衍生 V2 并经替补复核通过。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st in ("review", "review_substitute"):
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "ok", "gate_b": make_gate_b()}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertTrue(res["deliberate"]["lineage"]["V2"]["derived_from_baseline"])
        self.assertTrue(res["jobs"]["v2_rereview"].get("skipped"))
        self.assertIn("review_substitute/1", res["jobs"])
        self.assertEqual(res["deliberate"]["seal_status"], "seal")
        self.assertEqual(res["budget"]["total_calls"], 14)

    def test_compute_stage4_analysis_symmetric_for_multiple_hard_constraint_selected_disagreements(self):
        # Fix 2: snapshot initial_open_empty before iterating selected_disagreements so two identical
        # hard_constraint items (SD-1, SD-2) addressed by v2_refactor behave symmetrically.
        dim_names = list(self.dims)
        dims_obj = [{"name": dn, "description": dn} for dn in dim_names]
        weights = {dn: 0.25 for dn in dim_names}
        p1_dims = {
            dn: {"mean": 8.0, "rater_count": 3, "missing_raters": ["codex"], "source": "stage2"}
            for dn in dim_names
        }
        sd_1 = {
            "id": "SD-1", "proposal_id": "P1", "impact_scope": "hard_constraint",
            "summary": "跨区一致性硬约束分歧 1", "affected_decision": "影响采纳条件",
            "missing_evidence": "缺跨区压测", "revisit_trigger": "补测后复议",
        }
        sd_2 = {
            "id": "SD-2", "proposal_id": "P1", "impact_scope": "hard_constraint",
            "summary": "跨区一致性硬约束分歧 2", "affected_decision": "影响采纳条件",
            "missing_evidence": "缺故障演练", "revisit_trigger": "演练后复议",
        }
        state = {
            "phase": "running",
            "events": [],
            "jobs": {
                "v2_refactor": {
                    "stage": "v2_refactor",
                    "attempts": [],
                    "result": {
                        "member": "qoder",
                        "session": "s",
                        "token": "t",
                        "value": {
                            "changed_dimensions": [dim_names[0]],
                            "addressed_disagreements": ["SD-1", "SD-2"],
                            "remaining_issues": [],
                        },
                    },
                },
                "v2_rereview": {
                    "stage": "v2_rereview",
                    "attempts": [],
                    "result": {
                        "member": "claude",
                        "session": "s",
                        "token": "t",
                        "value": {
                            "changed_dim_scores": {dim_names[0]: {"score": 8.5, "evidence_anchor": "v2 步骤1"}},
                            "counterexamples_or_gaps": [],
                        },
                    },
                },
            },
            "deliberate": {
                "frozen": {
                    "gate": "one_way",
                    "hard_constraints": ["不中断线上读写"],
                    "scoring_dims": dims_obj,
                    "weights": weights,
                },
                "proposals": {
                    "P1": make_proposal("P1"),
                    "V2": make_proposal("V2"),
                },
                "lineage": {
                    "P1": {"root_authors": ["codex"], "derived_from_baseline": False},
                    "V2": {"root_authors": ["codex"], "derived_from": ["P1"], "derived_from_baseline": False},
                },
                "stage2_matrix": {
                    "top1": "P1",
                    "candidates": {"P1": {"weighted_score": 8.0, "dimensions": p1_dims}},
                },
                "stage3": {"branch": "full_refactor", "v2_retained": True, "v2_id": "V2", "missing_evidence": []},
                "open_disagreements": [],
                "selected_disagreements": [sd_1, sd_2],
                "candidate_disagreements": [],
            },
        }
        t = engine.Team(self.dir, self.base_cfg, state)
        delib._compute_stage4_analysis(t, t.s["deliberate"])
        result_ids = [x["id"] for x in t.s["deliberate"]["open_disagreements"] if isinstance(x, dict)]
        self.assertEqual(result_ids, ["SD-1", "SD-2"])

    def test_synthesize_open_disagreements_detail_preservation_and_hybrid_render(self):
        # Fix 4:
        # 1. accept_deliberate("synthesize") rejects id-only entry [{"id": "OD-1"}] when not in input data["open_disagreements"].
        base_synth = {
            "chosen_route": "P1",
            "seal_intent": "seal",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "不如 P1"}],
            "rollback_plan": "切回原方案",
            "revisit_triggers": ["错误率 > 1%"],
            "adr_markdown": "# ADR\n\n采用 P1。\n",
        }
        with self.assertRaises(engine.SchemaError) as ctx:
            delib.accept_deliberate(
                "synthesize",
                json.dumps({**base_synth, "open_disagreements": [{"id": "OD-1"}]}, ensure_ascii=False),
                {"mode": "deliberate", "gate": "one_way", "proposals": {"P1": {}, "P2": {}}, "open_disagreements": []},
            )
        self.assertIn("open_disagreements", ctx.exception.invalid_fields)

        # 2. When OD-1 IS in input open_disagreements, accept_deliberate & finalize_seal backfill full details.
        od1_full = {
            "id": "OD-1",
            "summary": "跨区写入一致性仍存在延迟窗口",
            "affected_decision": "需限制跨区写流量比例",
            "missing_evidence": "缺少多可用区故障注入压测",
            "revisit_trigger": "故障注入报告完成后复议",
        }
        accepted = delib.accept_deliberate(
            "synthesize",
            json.dumps({**base_synth, "open_disagreements": [{"id": "OD-1"}]}, ensure_ascii=False),
            {"mode": "deliberate", "gate": "one_way", "proposals": {"P1": {}, "P2": {}}, "open_disagreements": [od1_full]},
        )
        self.assertEqual(accepted["open_disagreements"], [od1_full])

        # Even if synthesize/1 stored id-only [{"id": "OD-1"}] directly, finalize_seal backfills details from d["open_disagreements"].
        adr_md = base_synth["adr_markdown"]
        sha = delib.digest(adr_md)
        state = {
            "phase": "running",
            "events": [],
            "jobs": {
                "synthesize/1": {
                    "stage": "synthesize",
                    "attempts": [],
                    "result": {
                        "member": "codex",
                        "session": "s",
                        "token": "t",
                        "value": {**base_synth, "open_disagreements": [{"id": "OD-1"}]},
                    },
                },
                "hybrid/review/1": {
                    "stage": "review",
                    "result": {"member": "claude", "value": {"verdict": "pass", "sha256": sha, "reason": "hybrid 复核通过"}},
                },
                "hybrid/review_substitute/1": {
                    "stage": "review_substitute",
                    "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": sha, "reason": "hybrid 替补通过"}},
                },
            },
            "review": {"member": "claude", "round": 1, "sha256": sha, "verdict": "pass"},
            "deliberate": {
                "mode": "hybrid",
                "escalated": True,
                "frozen": {"gate": "one_way"},
                "stage4_analysis": {"top1": "P1", "weights": {"a": 1}, "sensitivity": {}, "missing_evidence": []},
                "open_disagreements": [od1_full],
                "route_verified": True,
                "last_failed_v_codes": [],
                "gate_b": make_gate_b(),
            },
        }
        t = engine.Team(self.dir, self.base_cfg, state)
        delib.finalize_seal(t, {"publish": True, "sha256": sha, "seal_type": "seal"}, {"candidate": adr_md}, member="codex")
        self.assertEqual(t.s["deliberate"]["adr"]["open_disagreements"], [od1_full])

        # 3. render_deliberate_discussion with embedded=False renders hybrid/review/* and hybrid/review_substitute/*.
        rendered = delib.render_deliberate_discussion(t.s, self.base_cfg, embedded=False)
        self.assertIn("hybrid/review/1", rendered)
        self.assertIn("hybrid/review_substitute/1", rendered)

    def test_contradictory_override_rejected_and_mismatched_r1_override_blocks_r2_override(self):
        # 2f: seal_intent="seal" + override=False + non-empty override_v_codes must raise SchemaError.
        data = {
            "gate": "one_way",
            "stage4_analysis": {"top1": "P1"},
            "proposals": {"P1": {}, "P2": {}},
            "open_disagreements": [],
        }
        base_synth = {
            "chosen_route": "P1",
            "seal_intent": "seal",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "高成本"}],
            "open_disagreements": [],
            "rollback_plan": "立即回滚",
            "revisit_triggers": ["R1"],
            "adr_markdown": "# ADR\n\n正文。\n",
        }
        with self.assertRaises(engine.SchemaError) as ctx_2f:
            delib.accept_deliberate(
                "synthesize",
                json.dumps({**base_synth, "override": False, "override_v_codes": ["V2"]}, ensure_ascii=False),
                data,
            )
        self.assertIn("override_v_codes", ctx_2f.exception.invalid_fields)

        # Empty list is harmless and allowed.
        ok_2f = delib.accept_deliberate(
            "synthesize",
            json.dumps({**base_synth, "override": False, "override_v_codes": []}, ensure_ascii=False),
            data,
        )
        self.assertEqual(ok_2f["override_v_codes"], [])

        # 2g: R1 conditional_seal(override_v_codes=["V1"]) when R1 fails V2 -> R2 conditional_seal(override_v_codes=["V2"])
        # when R2 fails V2 must block in engine (cannot spend a 2nd override attempt).
        def r1_mismatch_r2_second_override_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                ov_codes = ["V1"] if p["round"] == 1 else ["V2"]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "conditional_seal",
                    "override": True, "override_v_codes": ov_codes,
                    "residual_risk": "压测待补", "owner": "codex", "reopen_trigger": "7天复测",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": f"# ADR R{p['round']}\n\n尝试豁免 {ov_codes}。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "revise", "sha256": p["sha256"], "reason": "V2 未过",
                    "gate_b": make_gate_b(failed=("V2",)),
                    "finding": {"issue": "V2 缺证据", "change": "补证据"},
                }, ensure_ascii=False), "session": member, "transport": "test"}
            raise AssertionError(st)

        res_2g = self._run_cli(dict(self.base_cfg, budget_calls=18), r1_mismatch_r2_second_override_client)
        self.assertEqual(res_2g["phase"], "blocked")
        self.assertEqual(res_2g["block_category"], "dispute")
        self.assertEqual(res_2g["deliberate"]["overridden_v_codes"], ["V1"])

    def test_deliberate_cli_forwards_initiator_session_desktop_handoff_and_archive(self):
        # Finding 1: deliberate CLI must forward initiator_session into synthesize/seal and arm desktop_handoff/archive,
        # and propagate synthesize/1's session to synthesize/2 and seal when initiator_session was not preset.
        sess_uuid = "11111111-2222-3333-4444-555555555555"
        seen_preset = []

        def preset_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st in ("synthesize", "seal"):
                seen_preset.append((st, member, kwargs.get("session")))
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": "# ADR\n\n会话透传。\n",
                }, ensure_ascii=False), "session": kwargs.get("session") or sess_uuid, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({"verdict": "pass", "sha256": p["sha256"], "reason": "通过", "gate_b": make_gate_b()}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": kwargs.get("session") or sess_uuid, "transport": "test"}
            raise AssertionError(st)

        preset_cfg = dict(
            self.base_cfg,
            initiator_session=sess_uuid,
            desktop_queue_if_busy=True,
            manage_initiator_archive=True,
            budget_calls=18,
        )
        with patch("team_archive.prepare") as mock_prepare:
            res_preset = self._run_cli(preset_cfg, preset_client)
        self.assertEqual(res_preset["phase"], "completed", res_preset.get("reason"))
        self.assertEqual(seen_preset, [("synthesize", "codex", sess_uuid), ("seal", "codex", sess_uuid)])
        self.assertTrue(res_preset["jobs"]["synthesize/1"]["attempts"][0]["desktop_handoff"])
        self.assertTrue(res_preset["jobs"]["seal"]["attempts"][0]["desktop_handoff"])
        self.assertGreaterEqual(mock_prepare.call_count, 2)

        # Without preset initiator_session, synthesize/1's returned session propagates to synthesize/2 and seal.
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        d2 = Path(tmp2.name)
        seen_prop = []

        def prop_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st in ("synthesize", "seal"):
                seen_prop.append((st, p.get("round"), kwargs.get("session")))
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": f"# ADR R{p['round']}\n\n传播会话。\n",
                }, ensure_ascii=False), "session": "synth-sess-1", "transport": "test"}
            if st == "review":
                if p["round"] == 1:
                    return {"text": json.dumps({
                        "verdict": "revise", "sha256": p["sha256"], "reason": "R1 退修",
                        "gate_b": make_gate_b(failed=("V1",)),
                        "finding": {"issue": "V1 缺证据", "change": "补证据"},
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "R2 通过",
                    "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": "synth-sess-1", "transport": "test"}
            return preset_client(member, prompt, **kwargs)

        cfg2 = dict(self.base_cfg, budget_calls=18)
        (d2 / "request.json").write_text(json.dumps(cfg2, ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", prop_client):
            res_prop = engine.run_team(d2)
        self.assertEqual(res_prop["phase"], "completed", res_prop.get("reason"))
        self.assertEqual(seen_prop, [
            ("synthesize", 1, None),
            ("synthesize", 2, "synth-sess-1"),
            ("seal", None, "synth-sess-1"),
        ])

    def test_hybrid_preserves_split_open_disagreements_when_blind_review_runs(self):
        # Finding 3: schedule_hybrid() must preserve normalized split_context["open_disagreements"] after _aggregate_stage2().
        hyb_cfg = dict(
            self.base_cfg,
            mode="hybrid",
            budget_calls=20,
            members=["codex", "deepseek", "qoder", "claude"],
            initiator="codex",
            reviewer="claude",
        )
        engine.validate(hyb_cfg)
        state = {"phase": "running", "jobs": {}, "events": [], "request_sha256": "x"}
        t = engine.Team(self.dir, hyb_cfg, state)
        for m in hyb_cfg["members"]:
            if m == "claude":
                continue
            t.jobs[f"hybrid/proposal/{m}"] = {
                "stage": "proposal",
                "attempts": [],
                "result": {"member": m, "session": m, "token": f"tk-{m}", "value": make_proposal(m, mech=f"{m} 机制")},
            }
        # Pre-populate proposals via first tick? Easier: call schedule_hybrid with split_context once proposals & blind_reviews exist.
        split_ctx = {
            "discussions": [],
            "open_disagreements": [
                {"conflict_id": "C1", "task_a": "T1", "task_b": "T2", "summary": "split 阶段 C1 仍未收敛"},
            ],
        }
        # Let schedule_hybrid build Stage 1 clusters first; mock submit so blind_review jobs don't spawn threads.
        with patch.object(t, "submit", side_effect=lambda k, stg, mems, data, **kw: t.jobs.setdefault(k, {"stage": stg, "pending": data, "attempts": []})):
            first = delib.schedule_hybrid(t, split_ctx)
        self.assertIsNone(first)
        d = t.s["deliberate"]
        for r in [hyb_cfg["reviewer"], *t.authors]:
            rk = f"hybrid/blind_review/{r}"
            if rk in t.jobs:
                pending_data = t.jobs[rk]["pending"]
                t.jobs[rk]["result"] = {
                    "member": r, "session": r, "token": f"tk-br-{r}",
                    "value": delib.accept_deliberate("blind_review", json.dumps(self._std_reviews(pending_data), ensure_ascii=False), pending_data),
                }
        with patch.object(t, "submit", side_effect=lambda k, stg, mems, data, **kw: t.jobs.setdefault(k, {"stage": stg, "pending": data, "attempts": []})):
            second = delib.schedule_hybrid(t, split_ctx)
        self.assertIsNone(second)
        if "premortem" in t.jobs and "result" not in t.jobs["premortem"]:
            pm_data = t.jobs["premortem"]["pending"]
            chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                       "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
            t.jobs["premortem"]["result"] = {
                "member": t.jobs["premortem"]["pending"].get("member", "deepseek"),
                "session": "pm", "token": "tk-pm",
                "value": {"target_proposal_id": pm_data["target_id"], "failure_chains": chains},
            }
        third = delib.schedule_hybrid(t, split_ctx)
        self.assertEqual(third, "proceed")
        od_ids = [x.get("id") for x in d["open_disagreements"] if isinstance(x, dict)]
        self.assertIn("OD-SPLIT-1", od_ids)
        self.assertTrue(any("split 阶段 C1 仍未收敛" in str(x.get("summary", "")) for x in d["open_disagreements"] if isinstance(x, dict)))

    def test_stage4_override_cardinality_3b_3c_3d_and_deferred_clear_2a(self):
        # 3B: enforce max 1 unique V-code in accept_deliberate("synthesize") & accept_deliberate("seal")
        synth_data = {
            "gate": "one_way",
            "stage4_analysis": {"top1": "P1"},
            "proposals": {"P1": {}, "P2": {}},
            "open_disagreements": [],
        }
        base_cond = {
            "chosen_route": "P1",
            "seal_intent": "conditional_seal",
            "override": True,
            "residual_risk": "部分未测",
            "owner": "codex",
            "reopen_trigger": "7天复测",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "高成本"}],
            "open_disagreements": [],
            "rollback_plan": "立即回滚",
            "revisit_triggers": ["R1"],
            "adr_markdown": "# ADR\n\n正文。\n",
        }
        for bad_ov in (["V1", "V2"], ["V1", "V1"]):
            with self.assertRaises(engine.SchemaError) as ctx_s:
                delib.accept_deliberate("synthesize", json.dumps({**base_cond, "override_v_codes": bad_ov}, ensure_ascii=False), synth_data)
            self.assertIn("override_v_codes", ctx_s.exception.invalid_fields)
            with self.assertRaises(engine.SchemaError) as ctx_seal:
                delib.accept_deliberate("seal", json.dumps({"publish": True, "sha256": "abc", "seal_type": "conditional_seal", "override": True, "override_v_codes": bad_ov}), {"sha256": "abc", "seal_type": "conditional_seal"})
            self.assertIn("override_v_codes", ctx_seal.exception.invalid_fields)

        # 2a: R1 mismatched conditional_seal(ov=["V1"]) when V2 fails -> R2 deferred -> overridden_v_codes cleared
        def r1_cond_r2_deferred_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特机制"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                if p["round"] == 1:
                    return {"text": json.dumps({
                        "chosen_route": top1, "seal_intent": "conditional_seal",
                        "override": True, "override_v_codes": ["V1"],
                        "residual_risk": "V1 风险", "owner": "codex", "reopen_trigger": "7天复测",
                        "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                        "open_disagreements": p["open_disagreements"],
                        "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                        "adr_markdown": "# ADR R1\n\n尝试豁免 V1。\n",
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                return {"text": json.dumps({
                    "chosen_route": "暂缓采纳（待补齐 V2 证据）", "seal_intent": "deferred",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "unblock_conditions": ["补齐 V2 压测演练"], "revisit_triggers": ["R1"],
                    "adr_markdown": "# ADR R2\n\n暂缓采纳。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                return {"text": json.dumps({
                    "verdict": "revise", "sha256": p["sha256"], "reason": "V2 未过",
                    "gate_b": make_gate_b(failed=("V2",)),
                    "finding": {"issue": "V2 缺证据", "change": "补证据"},
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "deferred"}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        tmp_2a = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_2a.cleanup)
        d_2a = Path(tmp_2a.name)
        (d_2a / "request.json").write_text(json.dumps(dict(self.base_cfg, budget_calls=18), ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", r1_cond_r2_deferred_client):
            res_2a = engine.run_team(d_2a)
        self.assertEqual(res_2a["phase"], "completed", res_2a.get("reason"))
        self.assertEqual(res_2a["deliberate"]["seal_status"], "deferred")
        self.assertEqual(res_2a["deliberate"]["overridden_v_codes"], [])

        # 3D: R1 mismatched conditional_seal(ov=["V2"]) when V1 fails -> R2 all-pass conditional_seal(ov=["V1"]) must Block(dispute)
        def r1_mismatch_r2_pass_cond_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                ov_codes = ["V2"] if p["round"] == 1 else ["V1"]
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "conditional_seal",
                    "override": True, "override_v_codes": ov_codes,
                    "residual_risk": "风险", "owner": "codex", "reopen_trigger": "7天复测",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": f"# ADR R{p['round']}\n\n条件豁免 {ov_codes}。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                if p["round"] == 1:
                    return {"text": json.dumps({
                        "verdict": "revise", "sha256": p["sha256"], "reason": "V1 未过",
                        "gate_b": make_gate_b(failed=("V1",)),
                        "finding": {"issue": "V1 缺证据", "change": "补证据"},
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "R2 全过",
                    "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            return r1_cond_r2_deferred_client(member, prompt, **kwargs)

        tmp_3d = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_3d.cleanup)
        d_3d = Path(tmp_3d.name)
        (d_3d / "request.json").write_text(json.dumps(dict(self.base_cfg, budget_calls=18), ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", r1_mismatch_r2_pass_cond_client):
            res_3d = engine.run_team(d_3d)
        self.assertEqual(res_3d["phase"], "blocked")
        self.assertEqual(res_3d["block_category"], "dispute")
        self.assertEqual(res_3d["deliberate"]["overridden_v_codes"], ["V2"])

        # 3C: R1 mismatched conditional_seal(ov=["V2"]) when V1 fails -> R2 plain seal (V1 fail) -> R3 plain seal (pass)
        def r1_mismatch_r2_plain_r3_seal_client(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                if p["round"] == 1:
                    return {"text": json.dumps({
                        "chosen_route": top1, "seal_intent": "conditional_seal",
                        "override": True, "override_v_codes": ["V2"],
                        "residual_risk": "风险", "owner": "codex", "reopen_trigger": "7天复测",
                        "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                        "open_disagreements": p["open_disagreements"],
                        "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                        "adr_markdown": "# ADR 3C R1\n",
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                return {"text": json.dumps({
                    "chosen_route": top1, "seal_intent": "seal",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "rollback_plan": "回滚", "revisit_triggers": ["R1"],
                    "adr_markdown": f"# ADR 3C R{p['round']}\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                if p["round"] in (1, 2):
                    return {"text": json.dumps({
                        "verdict": "revise", "sha256": p["sha256"], "reason": "V1 未过",
                        "gate_b": make_gate_b(failed=("V1",)),
                        "finding": {"issue": "V1 缺证据", "change": "补证据"},
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                return {"text": json.dumps({
                    "verdict": "pass", "sha256": p["sha256"], "reason": "R3 全过",
                    "gate_b": make_gate_b(),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                        "session": member, "transport": "test"}
            return r1_cond_r2_deferred_client(member, prompt, **kwargs)

        tmp_3c = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_3c.cleanup)
        d_3c = Path(tmp_3c.name)
        (d_3c / "request.json").write_text(json.dumps(dict(self.base_cfg, budget_calls=20), ensure_ascii=False), encoding="utf-8")
        with patch.object(engine, "call", r1_mismatch_r2_plain_r3_seal_client):
            res_3c = engine.run_team(d_3c)
        self.assertEqual(res_3c["phase"], "completed", res_3c.get("reason"))
        self.assertEqual(res_3c["deliberate"]["seal_status"], "seal")
        self.assertEqual(res_3c["deliberate"]["overridden_v_codes"], [])

    def test_n2_subjective_veto_variants_and_per_code_mixed_downgrade(self):
        # Probe N2: all 4 subjective-score-only variants downgrade cleanly, objective evidence is preserved,
        # and mixed subjective + objective V-codes downgrade individually without leaking subjective text.
        sha = delib.digest("# ADR N2\n\n测试主观否决。\n")
        for variant in (
            "该方案评分太低，不如 P2",
            "该方案总分较低，不建议采纳",
            "The proposal's score is too low compared to P2",
            "整体不如 P2 方案",
        ):
            with self.subTest(variant=variant):
                res = delib.accept_deliberate(
                    "review",
                    json.dumps({
                        "verdict": "revise",
                        "sha256": sha,
                        "reason": variant,
                        "gate_b": {**make_gate_b(), "V1": {"status": "fail", "evidence": variant}},
                        "finding": {"issue": variant, "change": "换用 P2"},
                    }, ensure_ascii=False),
                    {"sha256": sha, "mode": "deliberate"},
                )
                self.assertEqual(res["verdict"], "pass")
                self.assertIs(res.get("subjective_downgrade"), True)
                self.assertEqual(res["gate_b"]["V1"]["status"], "pass")

        # Objective evidence mentioning score must NOT be downgraded.
        obj_res = delib.accept_deliberate(
            "review",
            json.dumps({
                "verdict": "revise",
                "sha256": sha,
                "reason": "V1 缺少量化基准，且评分偏低",
                "gate_b": {**make_gate_b(), "V1": {"status": "fail", "evidence": "缺少 V1 压测基准锚点，评分偏低"}},
                "finding": {"issue": "缺少 V1 压测基准", "change": "补充压测数据"},
            }, ensure_ascii=False),
            {"sha256": sha, "mode": "deliberate"},
        )
        self.assertEqual(obj_res["verdict"], "revise")
        self.assertEqual(obj_res["gate_b"]["V1"]["status"], "fail")
        self.assertNotIn("subjective_downgrade", obj_res)

        # Mixed subjective V1 + objective V2 fail: V1 downgraded individually, V2 stays fail & verdict stays revise.
        mixed = delib.accept_deliberate(
            "review",
            json.dumps({
                "verdict": "revise",
                "sha256": sha,
                "reason": "该方案评分太低",
                "gate_b": {
                    **make_gate_b(),
                    "V1": {"status": "fail", "evidence": "该方案评分太低，不如 P2"},
                    "V2": {"status": "fail", "evidence": "缺少具体回滚演练记录"},
                },
                "findings": [
                    {"issue": "该方案评分太低", "change": "换用 P2"},
                    {"issue": "缺少具体回滚演练记录", "change": "补充回滚演练时间与验证步骤"},
                ],
            }, ensure_ascii=False),
            {"sha256": sha, "mode": "deliberate"},
        )
        self.assertEqual(mixed["verdict"], "revise")
        self.assertIs(mixed.get("subjective_downgrade"), True)
        self.assertEqual(mixed["gate_b"]["V1"]["status"], "pass")
        self.assertNotIn("评分太低", mixed["gate_b"]["V1"]["evidence"])
        self.assertEqual(mixed["gate_b"]["V2"]["status"], "fail")
        self.assertNotIn("评分太低", mixed["reason"])
        self.assertEqual(len(mixed["findings"]), 1)
        self.assertIn("回滚演练", mixed["finding"]["issue"])
        self.assertIn("评分太低", mixed["subjective_objection"])

        # C1: Mixed subjective V1 + objective V2 with combined reason & finding sanitizes subjective clauses cleanly.
        mixed_combined = delib.accept_deliberate(
            "review",
            json.dumps({
                "verdict": "revise",
                "sha256": sha,
                "reason": "该方案评分太低，且缺少具体回滚演练记录",
                "gate_b": {
                    **make_gate_b(),
                    "V1": {"status": "fail", "evidence": "该方案评分太低，不如 P2"},
                    "V2": {"status": "fail", "evidence": "缺少具体回滚演练记录"},
                },
                "findings": [
                    {"issue": "该方案评分太低，且缺少具体回滚演练记录", "change": "换用 P2，且补充回滚演练时间与验证步骤"},
                ],
            }, ensure_ascii=False),
            {"sha256": sha, "mode": "deliberate"},
        )
        self.assertEqual(mixed_combined["verdict"], "revise")
        self.assertIs(mixed_combined.get("subjective_downgrade"), True)
        self.assertEqual(mixed_combined["gate_b"]["V1"]["status"], "pass")
        self.assertEqual(mixed_combined["gate_b"]["V2"]["status"], "fail")
        self.assertNotIn("评分太低", mixed_combined["reason"])
        self.assertIn("缺少具体回滚演练记录", mixed_combined["reason"])
        self.assertNotIn("评分太低", mixed_combined["finding"]["issue"])
        self.assertIn("缺少具体回滚演练记录", mixed_combined["finding"]["issue"])
        self.assertIn("评分太低", mixed_combined["subjective_objection"])

    def test_n3_limited_pilot_two_way_rejects_objective_gate_b_fail(self):
        # Probe N3: two_way + V1="unverified" + V2="fail" + seal_intent="limited_pilot"
        # must NOT seal limited_pilot on Round 1; must revise until V2 passes (or block on block/round 3).
        cfg = dict(self.base_cfg, gate="two_way", allow_unreviewed_two_way_pilot=True, budget_calls=18)

        def client_n3(member, prompt, **kwargs):
            p = json.loads(prompt.splitlines()[-1])
            st = p["stage"]
            if st == "proposal":
                return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "baseline_proposal":
                return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                        "session": member, "transport": "test"}
            if st == "blind_review":
                return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
            if st == "premortem":
                chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                           "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                        "session": member, "transport": "test"}
            if st == "synthesize":
                top1 = p["stage4_analysis"]["top1"]
                other = [k for k in p["proposals"] if k != top1][0]
                return {"text": json.dumps({
                    "chosen_route": top1,
                    "seal_intent": "limited_pilot",
                    "unreviewed_notice": True,
                    "v1_v5_passed": False,
                    "pilot_scope": "仅 5% 灰度流量",
                    "stop_loss_signals": ["错误率 > 0.5%"],
                    "rollback_condition": "立即切回旧路由",
                    "deviation_rationale": "V1 待核验，仅以双向门限量试行",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "非首选"}],
                    "open_disagreements": p["open_disagreements"],
                    "revisit_triggers": ["48h 后复盘"],
                    "adr_markdown": f"# ADR N3 R{p['round']}\n\n限量试行。\n",
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "review":
                if p["round"] == 1:
                    return {"text": json.dumps({
                        "verdict": "revise",
                        "sha256": p["sha256"],
                        "reason": "V2 缺少回滚演练记录",
                        "gate_b": make_gate_b(failed=("V2",), unverified=("V1",)),
                        "finding": {"issue": "V2 缺回滚演练", "change": "补充回滚演练记录"},
                    }, ensure_ascii=False), "session": member, "transport": "test"}
                return {"text": json.dumps({
                    "verdict": "pass",
                    "sha256": p["sha256"],
                    "reason": "V2 已补全，仅 V1 待核验",
                    "gate_b": make_gate_b(unverified=("V1",)),
                }, ensure_ascii=False), "session": member, "transport": "test"}
            if st == "seal":
                return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": p["seal_type"]}),
                        "session": member, "transport": "test"}
            raise AssertionError(st)

        res = self._run_cli(cfg, client_n3)
        self.assertEqual(res["phase"], "completed", res.get("reason"))
        self.assertIn("review/2", res["jobs"])
        self.assertEqual(res["review"]["round"], 2)
        self.assertEqual(res["deliberate"]["seal_status"], "limited_pilot")
        self.assertEqual(res["deliberate"]["last_failed_v_codes"], [])

        # Also verify check_gate_a rejects limited_pilot directly if failed_v_codes is non-empty
        tmp_ga = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_ga.cleanup)
        adr_md = "# ADR GA\n\n限量试行。\n"
        sha = delib.digest(adr_md)
        t_ga = engine.Team(
            Path(tmp_ga.name),
            cfg,
            {
                "phase": "running", "events": [], "jobs": {},
                "deliberate": {
                    "frozen": {"gate": "two_way"},
                    "stage4_analysis": {"top1": "P1", "weights": {"a": 1}, "sensitivity": {}, "missing_evidence": []},
                    "open_disagreements": [],
                },
            },
        )
        with self.assertRaises(engine.Blocked):
            delib.check_gate_a(
                t_ga,
                {
                    "chosen_route": "P1", "seal_intent": "limited_pilot",
                    "unreviewed_notice": True, "v1_v5_passed": False,
                    "pilot_scope": "5%", "stop_loss_signals": ["err>1%"],
                    "rollback_condition": "rollback", "deviation_rationale": "pilot",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "cost"}],
                    "open_disagreements": [], "revisit_triggers": ["48h"],
                    "adr_markdown": adr_md,
                },
                {"round": 1, "sha256": sha},
                route_verified=False,
                failed_v_codes=("V2",),
            )

    def test_c2_cli_conditional_seal_override_v_codes_mismatch_triggers_repair_and_blocks_cleanly(self):
        # Cycle 3 Finding C2: accept_deliberate("seal") validates override_v_codes against deliberate state
        # via SchemaError so CLI-mode mismatches trigger R2 targeted JSON repair (and block cleanly if exhausted)
        # rather than persisting an invalid seal result and crashing Team.run() with an unhandled ValueError.
        sha = delib.digest("# ADR C2\n\n条件豁免。\n")
        for delib_ctx in (
            {"last_failed_v_codes": ["V1"], "overridden_v_codes": ["V1"]},
            {"last_failed_v_codes": ["V1"], "overridden_v_codes": []},
            {"last_failed_v_codes": [], "overridden_v_codes": ["V1"]},
        ):
            with self.subTest(delib_ctx=delib_ctx):
                with self.assertRaises(engine.SchemaError) as ctx:
                    delib.accept_deliberate(
                        "seal",
                        json.dumps({
                            "publish": True,
                            "sha256": sha,
                            "seal_type": "conditional_seal",
                            "override": True,
                            "override_v_codes": ["V2"],
                        }),
                        {"sha256": sha, "seal_type": "conditional_seal", "deliberate": delib_ctx},
                    )
                self.assertIn("override_v_codes", ctx.exception.invalid_fields)
                self.assertEqual(ctx.exception.expected_schema.get("override_v_codes"), ["V1"])

        # CLI-mode recovery via R2 targeted repair, and clean block when mismatch persists across repair/retries
        for fix_on_repair in (True, False):
            with self.subTest(fix_on_repair=fix_on_repair):
                cfg = dict(self.base_cfg, gate="one_way", budget_calls=18)
                seal_calls = []

                def c2_client(member, prompt, **kwargs):
                    p = json.loads(prompt.splitlines()[-1])
                    st = p["stage"]
                    if st == "proposal":
                        return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                                "session": member, "transport": "test"}
                    if st == "baseline_proposal":
                        return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                                "session": member, "transport": "test"}
                    if st == "blind_review":
                        return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "premortem":
                        chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                                   "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                        return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                                "session": member, "transport": "test"}
                    if st == "synthesize":
                        top1 = p["stage4_analysis"]["top1"]
                        other = [k for k in p["proposals"] if k != top1][0]
                        return {"text": json.dumps({
                            "chosen_route": top1, "seal_intent": "conditional_seal",
                            "override": True, "override_v_codes": ["V1"],
                            "residual_risk": "V1 风险", "owner": "codex", "reopen_trigger": "7天复测",
                            "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                            "open_disagreements": p["open_disagreements"],
                            "rollback_plan": "立即回滚", "revisit_triggers": ["R1"],
                            "adr_markdown": "# ADR C2\n\n条件豁免 V1。\n",
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "review":
                        return {"text": json.dumps({
                            "verdict": "revise", "sha256": p["sha256"], "reason": "V1 缺压测证据",
                            "gate_b": make_gate_b(failed=("V1",)),
                            "finding": {"issue": "V1 缺证据", "change": "补证据"},
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "seal":
                        seal_calls.append((p.get("attempt"), bool(p.get("format_repair")), p.get("invalid_fields"), p.get("expected_schema")))
                        ov = ["V1"] if (fix_on_repair and p.get("format_repair")) else ["V2"]
                        return {"text": json.dumps({
                            "publish": True, "sha256": p["sha256"],
                            "seal_type": "conditional_seal", "override": True, "override_v_codes": ov,
                        }), "session": member, "transport": "test"}
                    raise AssertionError(st)

                tmp_sub = tempfile.TemporaryDirectory()
                self.addCleanup(tmp_sub.cleanup)
                d_sub = Path(tmp_sub.name)
                (d_sub / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                with patch.object(engine, "call", c2_client):
                    res = engine.run_team(d_sub)
                self.assertGreaterEqual(len(seal_calls), 2)
                self.assertFalse(seal_calls[0][1])
                self.assertTrue(seal_calls[1][1])
                self.assertIn("override_v_codes", seal_calls[1][2] or {})
                self.assertEqual((seal_calls[1][3] or {}).get("override_v_codes"), ["V1"])
                if fix_on_repair:
                    self.assertEqual(res["phase"], "completed", res.get("reason"))
                    self.assertEqual(res["deliberate"]["seal_status"], "conditional_seal")
                    self.assertEqual(res["deliberate"]["overridden_v_codes"], ["V1"])
                else:
                    self.assertEqual(res["phase"], "blocked")
                    self.assertEqual(res["block_category"], "technical")
                    self.assertNotIn("result", res["jobs"]["seal"])

    def test_d1_unconditional_subjective_clause_sanitization_and_non_keyword_objective_clauses(self):
        # D1b: _strip_subjective_clauses splits clauses BEFORE checking _is_subjective_score_only,
        # preserving valid non-keyword objective clauses.
        for raw_txt, expected_clean, expected_removed_sub in (
            ("该方案回滚超时，导致评分太低", "该方案回滚超时", "导致评分太低"),
            ("该方案评分太低，且回滚超时未覆盖", "回滚超时未覆盖", "该方案评分太低"),
            ("The score is too low, and it lacks rollback evidence", "it lacks rollback evidence", "The score is too low"),
        ):
            with self.subTest(raw_txt=raw_txt):
                cleaned, removed = delib._strip_subjective_clauses(raw_txt)
                self.assertEqual(cleaned, expected_clean)
                self.assertEqual(removed, [expected_removed_sub])

        # Pure subjective multi-clause text is still stripped completely.
        cleaned_pure, removed_pure = delib._strip_subjective_clauses("该方案评分太低，不如 P2")
        self.assertEqual(cleaned_pure, "")
        self.assertEqual(removed_pure, ["该方案评分太低", "不如 P2"])

        # D1a: When V2 fails objectively (subjective_downgrade=False), subjective reason/finding
        # must still be sanitized unconditionally, with objective V-code summary synthesized if empty.
        sha = delib.digest("# ADR D1a\n\n客观失败附带主观理由。\n")
        res_empty_reason = delib.accept_deliberate(
            "review",
            json.dumps({
                "verdict": "revise",
                "sha256": sha,
                "reason": "该方案评分太低",
                "gate_b": make_gate_b(failed=("V2",)),
                "finding": {"issue": "该方案评分太低", "change": "换用 P2，且补充回滚演练"},
            }, ensure_ascii=False),
            {"sha256": sha, "mode": "deliberate"},
        )
        self.assertEqual(res_empty_reason["verdict"], "revise")
        self.assertEqual(res_empty_reason["gate_b"]["V2"]["status"], "fail")
        self.assertNotIn("subjective_downgrade", res_empty_reason)
        self.assertNotIn("评分太低", res_empty_reason["reason"])
        self.assertIn("V2", res_empty_reason["reason"])
        self.assertIn("缺少可核验证据锚点", res_empty_reason["reason"])
        self.assertNotIn("评分太低", res_empty_reason["finding"]["issue"])
        self.assertIn("V2", res_empty_reason["finding"]["issue"])
        self.assertIn("评分太低", res_empty_reason["subjective_objection"])

        # Mixed non-keyword objective clause + subjective clause under objective V2 fail
        res_mixed_non_kw = delib.accept_deliberate(
            "review",
            json.dumps({
                "verdict": "revise",
                "sha256": sha,
                "reason": "该方案回滚超时，导致评分太低",
                "gate_b": make_gate_b(failed=("V2",)),
                "findings": [
                    {"issue": "该方案评分太低", "change": "换用 P2"},
                    {"issue": "该方案评分太低，且回滚超时未覆盖", "change": "优化回滚超时上限"},
                ],
            }, ensure_ascii=False),
            {"sha256": sha, "mode": "deliberate"},
        )
        self.assertEqual(res_mixed_non_kw["reason"], "该方案回滚超时")
        self.assertEqual(len(res_mixed_non_kw["findings"]), 1)
        self.assertEqual(res_mixed_non_kw["finding"]["issue"], "回滚超时未覆盖")
        self.assertIn("导致评分太低", res_mixed_non_kw["subjective_objection"])
        self.assertIn("该方案评分太低", res_mixed_non_kw["subjective_objection"])

    def test_d2_seal_override_boolean_consistency_and_cli_repair(self):
        sha = delib.digest("# ADR D2\n\n签收 override 一致性。\n")
        # 1. conditional_seal omitting override & override_v_codes stays valid (backward compat)
        ok_omit = delib.accept_deliberate(
            "seal",
            json.dumps({"publish": True, "sha256": sha, "seal_type": "conditional_seal"}),
            {"sha256": sha, "seal_type": "conditional_seal"},
        )
        self.assertEqual(ok_omit["seal_type"], "conditional_seal")

        # 2. conditional_seal + override=False (with or without override_v_codes) raises SchemaError
        for payload in (
            {"publish": True, "sha256": sha, "seal_type": "conditional_seal", "override": False},
            {"publish": True, "sha256": sha, "seal_type": "conditional_seal", "override": False, "override_v_codes": ["V1"]},
            {"publish": True, "sha256": sha, "seal_type": "conditional_seal", "override": "yes"},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(engine.SchemaError) as ctx:
                    delib.accept_deliberate(
                        "seal",
                        json.dumps(payload),
                        {"sha256": sha, "seal_type": "conditional_seal", "deliberate": {"last_failed_v_codes": ["V1"], "overridden_v_codes": ["V1"]}},
                    )
                self.assertIn("override", ctx.exception.invalid_fields)

        # 3. Non-conditional seal types reject override=True, non-bool override, or non-empty override_v_codes
        for st in ("seal", "limited_pilot", "deferred"):
            for bad_payload, exp_key in (
                ({"publish": True, "sha256": sha, "seal_type": st, "override": True}, "override"),
                ({"publish": True, "sha256": sha, "seal_type": st, "override": True, "override_v_codes": ["V1"]}, "override"),
                ({"publish": True, "sha256": sha, "seal_type": st, "override": "false"}, "override"),
                ({"publish": True, "sha256": sha, "seal_type": st, "override": False, "override_v_codes": ["V1"]}, "override_v_codes"),
            ):
                with self.subTest(seal_type=st, bad_payload=bad_payload):
                    with self.assertRaises(engine.SchemaError) as ctx:
                        delib.accept_deliberate("seal", json.dumps(bad_payload), {"sha256": sha, "seal_type": st})
                    self.assertIn(exp_key, ctx.exception.invalid_fields)
                    if "override_v_codes" in bad_payload:
                        self.assertIn("override_v_codes", ctx.exception.invalid_fields)

        # 4. CLI mode: seal returning seal+override=True repairs cleanly on attempt 2, or blocks cleanly if persistent
        for fix_on_repair in (True, False):
            with self.subTest(fix_on_repair=fix_on_repair):
                cfg = dict(self.base_cfg, gate="one_way", budget_calls=18)
                seal_calls = []

                def d2_cli_client(member, prompt, **kwargs):
                    p = json.loads(prompt.splitlines()[-1])
                    st = p["stage"]
                    if st == "proposal":
                        return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                                "session": member, "transport": "test"}
                    if st == "baseline_proposal":
                        return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                                "session": member, "transport": "test"}
                    if st == "blind_review":
                        return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "premortem":
                        chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                                   "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                        return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                                "session": member, "transport": "test"}
                    if st == "synthesize":
                        top1 = p["stage4_analysis"]["top1"]
                        other = [k for k in p["proposals"] if k != top1][0]
                        return {"text": json.dumps({
                            "chosen_route": top1, "seal_intent": "seal",
                            "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                            "open_disagreements": p["open_disagreements"],
                            "rollback_plan": "立即回滚", "revisit_triggers": ["R1"],
                            "adr_markdown": "# ADR D2 CLI\n\n常规签收。\n",
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "review":
                        return {"text": json.dumps({
                            "verdict": "pass", "sha256": p["sha256"], "reason": "V1–V5 全部通过",
                            "gate_b": make_gate_b(),
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "seal":
                        seal_calls.append((bool(p.get("format_repair")), p.get("invalid_fields")))
                        if fix_on_repair and p.get("format_repair"):
                            return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": "seal"}),
                                    "session": member, "transport": "test"}
                        return {"text": json.dumps({
                            "publish": True, "sha256": p["sha256"],
                            "seal_type": "seal", "override": True, "override_v_codes": ["V1"],
                        }), "session": member, "transport": "test"}
                    raise AssertionError(st)

                tmp_sub = tempfile.TemporaryDirectory()
                self.addCleanup(tmp_sub.cleanup)
                d_sub = Path(tmp_sub.name)
                (d_sub / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                with patch.object(engine, "call", d2_cli_client):
                    res = engine.run_team(d_sub)
                self.assertGreaterEqual(len(seal_calls), 2)
                self.assertFalse(seal_calls[0][0])
                self.assertTrue(seal_calls[1][0])
                self.assertIn("override", seal_calls[1][1] or {})
                if fix_on_repair:
                    self.assertEqual(res["phase"], "completed", res.get("reason"))
                    self.assertEqual(res["deliberate"]["seal_status"], "seal")
                else:
                    self.assertEqual(res["phase"], "blocked")
                    self.assertEqual(res["block_category"], "technical")
                    self.assertNotIn("result", res["jobs"]["seal"])

    def test_e1_e2_e3_clause_aware_gate_b_and_pass_sanitization(self):
        # E3: _strip_subjective_clauses filters _NON_EVIDENCE_FILLER_CLAUSES when subjective clauses are removed.
        self.assertEqual(
            delib._strip_subjective_clauses("该方案评分太低，不建议采纳"),
            ("", ["该方案评分太低", "不建议采纳"]),
        )
        self.assertEqual(
            delib._strip_subjective_clauses("该方案评分太低，且回滚超时未覆盖，不建议采纳"),
            ("回滚超时未覆盖", ["该方案评分太低", "不建议采纳"]),
        )
        self.assertEqual(
            delib._strip_subjective_clauses("The score is too low, and Do Not Adopt"),
            ("", ["The score is too low", "and Do Not Adopt"]),
        )
        self.assertEqual(
            delib._strip_subjective_clauses("不建议采纳，缺少回滚步骤"),
            ("不建议采纳，缺少回滚步骤", []),
        )

        sha = delib.digest("# ADR E1-E3\n\n条款级核验与 pass 理由净化。\n")

        # E3 + _validate_gate_b_review: filler clause stripped -> synthesizes grounded V2 objective reason
        res_e3 = delib.accept_deliberate(
            "review",
            json.dumps({
                "verdict": "revise",
                "sha256": sha,
                "reason": "该方案评分太低，不建议采纳",
                "gate_b": {**make_gate_b(), "V2": {"status": "fail", "evidence": "缺少具体回滚演练记录"}},
                "finding": {"issue": "该方案评分太低，不建议采纳", "change": "补充回滚演练记录"},
            }, ensure_ascii=False),
            {"sha256": sha, "mode": "deliberate"},
        )
        self.assertEqual(res_e3["verdict"], "revise")
        self.assertIn("V2", res_e3["reason"])
        self.assertIn("缺少具体回滚演练记录", res_e3["reason"])
        self.assertNotIn("评分太低", res_e3["reason"])
        self.assertNotIn("不建议采纳", res_e3["reason"])
        self.assertIn("V2", res_e3["finding"]["issue"])
        self.assertIn("不建议采纳", res_e3["subjective_objection"])

        # E1: Mixed gate_b.V2.evidence keeps fail status and preserves objective clause while stripping subjective part
        for verd in ("revise", "block"):
            with self.subTest(verdict=verd):
                res_e1 = delib.accept_deliberate(
                    "review",
                    json.dumps({
                        "verdict": verd,
                        "sha256": sha,
                        "reason": "该方案评分太低，且回滚超时未覆盖",
                        "gate_b": {
                            **make_gate_b(),
                            "V1": {"status": "unverified", "evidence": "该方案评分太低，且压测待核验"},
                            "V2": {"status": "fail", "evidence": "该方案评分太低，且回滚超时未覆盖"},
                        },
                        "finding": {"issue": "回滚超时未覆盖", "change": "补充超时测试"},
                    }, ensure_ascii=False),
                    {"sha256": sha, "mode": "deliberate"},
                )
                self.assertEqual(res_e1["verdict"], verd)
                self.assertNotIn("subjective_downgrade", res_e1)
                self.assertEqual(res_e1["gate_b"]["V2"]["status"], "fail")
                self.assertEqual(res_e1["gate_b"]["V2"]["evidence"], "回滚超时未覆盖")
                self.assertEqual(res_e1["gate_b"]["V1"]["status"], "unverified")
                self.assertEqual(res_e1["gate_b"]["V1"]["evidence"], "压测待核验")
                self.assertEqual(res_e1["reason"], "回滚超时未覆盖")
                self.assertIn("V2: 该方案评分太低", res_e1["subjective_objection"])
                self.assertIn("V1: 该方案评分太低", res_e1["subjective_objection"])

        # E2: verdict == "pass" (and review_substitute) sanitizes subjective reason and finding/findings cleanly
        for stage_name in ("review", "review_substitute"):
            for raw_reason in ("该方案评分太低", "虽然该方案评分偏低但核验通过"):
                with self.subTest(stage=stage_name, raw_reason=raw_reason):
                    res_e2 = delib.accept_deliberate(
                        stage_name,
                        json.dumps({
                            "verdict": "pass",
                            "sha256": sha,
                            "reason": raw_reason,
                            "gate_b": make_gate_b(),
                            "finding": {"issue": "该方案评分太低", "change": "换用 P2"},
                        }, ensure_ascii=False),
                        {"sha256": sha, "mode": "deliberate"},
                    )
                    self.assertEqual(res_e2["verdict"], "pass")
                    self.assertEqual(res_e2["reason"], "Gate B V1–V5 客观条款核验通过")
                    self.assertNotIn("finding", res_e2)
                    self.assertIn(raw_reason, res_e2["subjective_objection"])
                    self.assertIn("finding.issue: 该方案评分太低", res_e2["subjective_objection"])

        # E1 & E2 full CLI runs: E1 triggers review/2 + records OD-SUBJ-1; E2 records OD-SUBJ-1 & seals cleanly
        for scenario in ("e1_mixed_revise", "e2_pass_subjective_reason"):
            with self.subTest(cli_scenario=scenario):
                cfg = dict(self.base_cfg, gate="one_way", budget_calls=18)

                def e_cli_client(member, prompt, **kwargs):
                    p = json.loads(prompt.splitlines()[-1])
                    st = p["stage"]
                    if st == "proposal":
                        return {"text": json.dumps(make_proposal(member, mech=f"{member} 独特方案"), ensure_ascii=False),
                                "session": member, "transport": "test"}
                    if st == "baseline_proposal":
                        return {"text": json.dumps({"assessment": "a", "checks": ["c"], "has_executable_route": False}),
                                "session": member, "transport": "test"}
                    if st == "blind_review":
                        return {"text": json.dumps(self._std_reviews(p), ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "premortem":
                        chains = [{"chain": f"链{i}", "trigger_condition": "t", "severity": "high",
                                   "early_signal": "s", "stop_loss_action": "a"} for i in range(1, 4)]
                        return {"text": json.dumps({"target_proposal_id": p["target_id"], "failure_chains": chains}, ensure_ascii=False),
                                "session": member, "transport": "test"}
                    if st == "synthesize":
                        top1 = p["stage4_analysis"]["top1"]
                        other = [k for k in p["proposals"] if k != top1][0]
                        return {"text": json.dumps({
                            "chosen_route": top1, "seal_intent": "seal",
                            "rejected_alternatives": [{"route": other, "rejection_reason": "不如首选"}],
                            "open_disagreements": p["open_disagreements"],
                            "rollback_plan": "立即回滚", "revisit_triggers": ["R1"],
                            "adr_markdown": f"# ADR {scenario} R{p['round']}\n\n正文。\n",
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "review":
                        if scenario == "e1_mixed_revise" and p["round"] == 1:
                            return {"text": json.dumps({
                                "verdict": "revise",
                                "sha256": p["sha256"],
                                "reason": "该方案评分太低，且回滚超时未覆盖",
                                "gate_b": {**make_gate_b(), "V2": {"status": "fail", "evidence": "该方案评分太低，且回滚超时未覆盖"}},
                                "finding": {"issue": "回滚超时未覆盖", "change": "补充超时测试"},
                            }, ensure_ascii=False), "session": member, "transport": "test"}
                        return {"text": json.dumps({
                            "verdict": "pass",
                            "sha256": p["sha256"],
                            "reason": "虽然该方案评分偏低但核验通过" if scenario == "e2_pass_subjective_reason" else "V1–V5 全部通过",
                            "gate_b": make_gate_b(),
                        }, ensure_ascii=False), "session": member, "transport": "test"}
                    if st == "seal":
                        return {"text": json.dumps({"publish": True, "sha256": p["sha256"], "seal_type": p["seal_type"]}),
                                "session": member, "transport": "test"}
                    raise AssertionError(st)

                tmp_sc = tempfile.TemporaryDirectory()
                self.addCleanup(tmp_sc.cleanup)
                d_sc = Path(tmp_sc.name)
                (d_sc / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                with patch.object(engine, "call", e_cli_client):
                    res = engine.run_team(d_sc)
                self.assertEqual(res["phase"], "completed", res.get("reason"))
                self.assertEqual(res["deliberate"]["seal_status"], "seal")
                od_ids = [item.get("id") for item in res["deliberate"]["open_disagreements"] if isinstance(item, dict)]
                self.assertIn("OD-SUBJ-1", od_ids)
                if scenario == "e1_mixed_revise":
                    self.assertIn("review/2", res["jobs"])
                    r1 = res["jobs"]["review/1"]["result"]["value"]
                    self.assertEqual(r1["verdict"], "revise")
                    self.assertEqual(r1["gate_b"]["V2"]["status"], "fail")
                    self.assertEqual(r1["gate_b"]["V2"]["evidence"], "回滚超时未覆盖")
                else:
                    self.assertNotIn("review/2", res["jobs"])
                    self.assertEqual(res["review"]["reason"], "Gate B V1–V5 客观条款核验通过")


if __name__ == "__main__":
    unittest.main()
