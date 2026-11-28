#!/usr/bin/env python3
"""Opaque-box 4-tier E2E test suite & deterministic V2 Quality Checklist Evaluator.

Standalone CLI usage (Quality Checklist Evaluator):
    python3 Scripts/agent-hud-workflow/test_v2_e2e.py --eval <run_dir>

Test suite usage:
    python3 -m unittest Scripts/agent-hud-workflow/test_v2_e2e.py -v
    TEAM_REQUIRE_V2_E2E=1 python3 -m unittest Scripts/agent-hud-workflow/test_v2_e2e.py -v
    TEAM_RUN_LIVE_E2E=1 python3 -m unittest Scripts/agent-hud-workflow/test_v2_e2e.py -v
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import copy
from datetime import datetime
from difflib import SequenceMatcher
import hashlib
import importlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

WORKFLOW_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(WORKFLOW_DIR) not in sys.path:
    sys.path.insert(0, str(WORKFLOW_DIR))

import team  # noqa: E402
import team_engine  # noqa: E402

HISTORICAL_6FC_DIR = Path.home() / "Library/Application Support/Agent HUD Workflow/teams/6fc351efa623"
V_CODES = ("V1", "V2", "V3", "V4", "V5")
SUBJECTIVE_VETO_PATTERNS = (
    "分低",
    "分数低",
    "排名不如",
    "排名靠后",
    "分数比",
    "得分不如",
    "得分不及",
    "得分较低",
    "得分太低",
    "得分偏低",
    "得分不高",
    "分数较低",
    "分数太低",
    "分数偏低",
    "分数不高",
    "分数不如",
    "分数不及",
    "评分太低",
    "评分较低",
    "评分偏低",
    "评分不高",
    "评分不如",
    "评分不及",
    "总分较低",
    "总分太低",
    "总分偏低",
    "总分不高",
    "总分不如",
    "总分不及",
    "分数不够高",
    "得分不够高",
    "评分不够高",
    "总分不够高",
    "整体不如",
    "综合不如",
    "不如p",
    "不如 p",
    "不及p",
    "不及 p",
    "score is too low",
    "score too low",
    "score lower than",
    "lower score than",
    "scored lower",
    "lower score",
    "low score",
    "score is low",
    "scores lower",
)
_SUBJECTIVE_VETO_REGEXES = (
    re.compile(r"(?:评分|得分|分数|总分|加权分|排名).{0,8}(?:较低|太低|偏低|不高|不够|不如|不及|低于|垫底|靠后)"),
    re.compile(r"(?:weighted\s+)?scores?\s+(?:is|are|was|were)?\s*(?:too\s+)?low(?:er)?(?:\s+than)?"),
    re.compile(r"scored?\s+(?:below|under|lower)"),
    re.compile(r"ranked?\s+(?:too\s+)?low(?:er)?(?:\s+than)?"),
)
_TRIVIAL_EVIDENCE_MARKERS = frozenset({"", "fail", "failed", "unverified", "none", "n/a", "null", "无", "不通过", "不合格", "-"})
_NO_COUNTEREXAMPLE_MARKERS = frozenset({"", "无", "none", "n/a", "null", "暂无", "无反例", "-"})
LIMITED_PILOT_FIELDS = (
    "unreviewed_notice",
    "v1_v5_passed",
    "pilot_scope",
    "stop_loss_signal",
    "rollback_condition",
    "deviation_rationale",
    "revisit_trigger",
)
CHECKLIST_IDS = (
    "CHK-00-MODE",
    "CHK-01-BUDGET",
    "CHK-02-WALLCLOCK",
    "CHK-11-INDEPENDENCE",
    "CHK-12-ALTERNATIVES",
    "CHK-13-ANONYMIZATION",
    "CHK-21-NONOWN-REVIEW",
    "CHK-22-STEELMAN-ANCHOR-FLIP",
    "CHK-23-DISPERSION-OPEN",
    "CHK-31-STAGE3-PATH",
    "CHK-32-V2-LINEAGE",
    "CHK-33-PREMORTEM",
    "CHK-41-MATRIX-SENSITIVITY",
    "CHK-42-GATE-B",
    "CHK-43-RECUSAL-FALLBACK",
    "CHK-44-GATE-A-ADR",
    "CHK-45-SHA256",
)


# ---------------------------------------------------------------------------
# Capability Probes (No top-level import of team_deliberate)
# ---------------------------------------------------------------------------

def _has_m1() -> bool:
    """Return True when M1 (SchemaError, R2 repair, review visibility, budget) is present."""
    if not hasattr(team_engine, "SchemaError"):
        return False
    return hasattr(team_engine.Team, "remaining_wall_clock") or hasattr(team_engine.Team, "remaining_call_budget")


def _has_v2() -> bool:
    """Return True when M2 (team_deliberate + CLI V2 flags + RUNTIME_FILES) is present."""
    if not _has_m1():
        return False
    if importlib.util.find_spec("team_deliberate") is None:
        return False
    if "team_deliberate.py" not in getattr(team, "RUNTIME_FILES", ()):
        return False
    return True


def _load_deliberate():
    return importlib.import_module("team_deliberate")


class TestV2CapabilityGate(unittest.TestCase):
    def test_v2_required_when_enforced(self):
        if os.environ.get("TEAM_REQUIRE_V2_E2E") == "1":
            self.assertTrue(_has_m1(), "M1 capability probe failed while TEAM_REQUIRE_V2_E2E=1")
            self.assertTrue(_has_v2(), "M2 V2-Core capability probe failed while TEAM_REQUIRE_V2_E2E=1")


# ---------------------------------------------------------------------------
# Standalone Deterministic V2 Quality Checklist Evaluator
# ---------------------------------------------------------------------------

def _read_json_safe(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_events_with_integrity(run_dir: Path, state: dict | None) -> tuple[list[dict], bool, str]:
    events_path = run_dir / "events.jsonl"
    if events_path.is_file():
        items: list[dict] = []
        corrupt = False
        corrupt_detail = ""
        try:
            for lineno, raw_line in enumerate(events_path.read_text(encoding="utf-8").splitlines(), start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError as exc:
                    corrupt = True
                    corrupt_detail = f"events.jsonl 第 {lineno} 行 JSON 解析失败: {exc}"
                    continue
                if not isinstance(obj, dict):
                    corrupt = True
                    corrupt_detail = f"events.jsonl 第 {lineno} 行非 JSON 对象"
                    continue
                items.append(obj)
            return items, corrupt, corrupt_detail
        except OSError as exc:
            return [], True, f"events.jsonl 读取失败: {exc}"
    raw = state.get("events") if isinstance(state, dict) else None
    items = [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []
    return items, False, ""


def _read_events_safe(run_dir: Path, state: dict | None) -> list[dict]:
    items, _, _ = _read_events_with_integrity(run_dir, state)
    return items


def _nonempty(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        return len(value) > 0 and all(_nonempty(item) for item in value)
    if isinstance(value, dict):
        return len(value) > 0 and any(_nonempty(v) for v in value.values())
    return value is not None


def _is_finite_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _contains_member_value(obj, target: str) -> bool:
    if isinstance(obj, str):
        return obj == target
    if isinstance(obj, dict):
        return any(k == target or _contains_member_value(v, target) for k, v in obj.items())
    if isinstance(obj, (list, tuple, set)):
        return any(_contains_member_value(item, target) for item in obj)
    return False


_CONCRETE_OBJECTIVE_TERMS = ("缺少", "未提供", "未说明", "无证据", "锚点", "触发器", "淘汰", "敷衍", "v1", "v2", "v3", "v4", "v5")
_NON_EVIDENCE_FILLER_CLAUSES = frozenset({"不建议采纳", "不推荐", "不建议通过", "不予通过", "不采纳", "not recommended", "do not adopt"})


def _is_subjective_clause(clause: str) -> bool:
    low = clause.casefold()
    matched = any(pat in low for pat in SUBJECTIVE_VETO_PATTERNS) or any(rx.search(low) for rx in _SUBJECTIVE_VETO_REGEXES)
    if not matched:
        return False
    return not any(t in low for t in _CONCRETE_OBJECTIVE_TERMS)


def _matches_subjective_veto(text: object) -> bool:
    if text is None:
        return False
    stripped = str(text).strip()
    if not stripped:
        return False
    parts = [p.strip() for p in re.split(r"[，,；;。]+", stripped) if p.strip()]
    if len(parts) <= 1:
        return _is_subjective_clause(stripped)
    if not any(_is_subjective_clause(p) for p in parts):
        return False
    substantive = []
    for part in parts:
        cleaned = re.sub(r"^(?:且|并且|并|以及|同时|and\s+|but\s+)", "", part, flags=re.IGNORECASE).strip() or part
        if cleaned.casefold() in _NON_EVIDENCE_FILLER_CLAUSES:
            continue
        substantive.append(cleaned)
    if not substantive:
        return True
    return all(_is_subjective_clause(p) for p in substantive)


def _has_factual_evidence(text: object) -> bool:
    if not isinstance(text, str):
        return _nonempty(text) and not _matches_subjective_veto(text)
    cleaned = text.strip()
    if not cleaned or cleaned.casefold() in _TRIVIAL_EVIDENCE_MARKERS:
        return False
    if _matches_subjective_veto(cleaned):
        return False
    return len(cleaned) >= 2


def _strip_hybrid_prefix(job_key: str) -> str:
    return job_key[7:] if job_key.startswith("hybrid/") else job_key


def _extract_proposals(delib: dict, jobs: dict) -> dict[str, dict]:
    proposals = {}
    if isinstance(delib.get("proposals"), dict):
        for key, val in delib["proposals"].items():
            if isinstance(val, dict):
                proposals[str(key)] = val
    if not proposals and isinstance(jobs, dict):
        for jkey, job in jobs.items():
            if not isinstance(job, dict):
                continue
            stage = job.get("stage", "")
            norm_jk = _strip_hybrid_prefix(str(jkey))
            if stage in ("propose", "proposal", "stage1_propose") or norm_jk.startswith(("propose/", "proposal/")):
                res = job.get("result") if isinstance(job.get("result"), dict) else {}
                val = res.get("value")
                if isinstance(val, dict):
                    member = res.get("member") or norm_jk.split("/", 1)[-1]
                    proposals[member] = val
    return proposals


def _extract_stage2_reviews(delib: dict, jobs: dict) -> list[dict]:
    reviews: list[dict] = []
    raw_s2 = delib.get("stage2_reviews")
    if isinstance(raw_s2, list):
        reviews.extend(item for item in raw_s2 if isinstance(item, dict))
    elif isinstance(raw_s2, dict):
        for reviewer, payload in raw_s2.items():
            if isinstance(payload, dict) and isinstance(payload.get("evaluations"), list):
                for ev in payload["evaluations"]:
                    if isinstance(ev, dict):
                        row = dict(ev)
                        row.setdefault("reviewer", reviewer)
                        reviews.append(row)
            elif isinstance(payload, dict):
                for target_id, ev in payload.items():
                    if isinstance(ev, dict):
                        row = dict(ev)
                        row.setdefault("reviewer", reviewer)
                        row.setdefault("candidate_id", target_id)
                        reviews.append(row)
    if not reviews and isinstance(jobs, dict):
        for jkey, job in jobs.items():
            if not isinstance(job, dict):
                continue
            stage = job.get("stage", "")
            norm_jk = _strip_hybrid_prefix(str(jkey))
            if stage in ("blind_review", "stage2_review", "peer_review") or norm_jk.startswith(("blind_review/", "stage2_review/")):
                res = job.get("result") if isinstance(job.get("result"), dict) else {}
                reviewer = res.get("member")
                val = res.get("value")
                if isinstance(val, dict):
                    evals = val.get("evaluations") or val.get("reviews")
                    if isinstance(evals, list):
                        for ev in evals:
                            if isinstance(ev, dict):
                                row = dict(ev)
                                row.setdefault("reviewer", reviewer)
                                reviews.append(row)
                    elif isinstance(evals, dict):
                        for cid, ev in evals.items():
                            if isinstance(ev, dict):
                                row = dict(ev)
                                row.setdefault("reviewer", reviewer)
                                row.setdefault("candidate_id", cid)
                                reviews.append(row)
    return reviews


def evaluate_v2_run(run_dir: Path | str) -> dict:
    """Deterministically evaluate a team.py run directory against the V2 Quality Checklist."""
    run_path = Path(run_dir)
    resolved = str(run_path.resolve()) if run_path.exists() else str(run_path)
    raw_state = _read_json_safe(run_path / "status.json")
    raw_state_non_dict = raw_state is not None and not isinstance(raw_state, dict)
    state = raw_state if isinstance(raw_state, dict) else None

    raw_req = _read_json_safe(run_path / "request.json")
    raw_req_non_dict = raw_req is not None and not isinstance(raw_req, dict)
    req = raw_req if isinstance(raw_req, dict) else {}

    events, events_corrupt, events_corrupt_detail = _read_events_with_integrity(run_path, state)

    raw_delib = state.get("deliberate") if isinstance(state, dict) else None
    raw_delib_non_dict = raw_delib is not None and not isinstance(raw_delib, dict)
    delib = raw_delib if isinstance(raw_delib, dict) else None
    jobs = state.get("jobs") if isinstance(state, dict) and isinstance(state.get("jobs"), dict) else {}

    mode_detected = "unknown"
    if delib and isinstance(delib.get("mode"), str):
        mode_detected = delib["mode"]
    elif isinstance(req.get("mode"), str):
        mode_detected = req["mode"]
    elif isinstance(state, dict) and (jobs or "roundtable" in state or "baseline" in state):
        mode_detected = "split"

    phase = str(state.get("phase")) if isinstance(state, dict) and state.get("phase") else "unknown"
    gate = (delib or {}).get("gate") or req.get("gate")
    state_budget = state.get("budget") if isinstance(state, dict) and isinstance(state.get("budget"), dict) else {}
    delib_budget = delib.get("budget") if isinstance(delib, dict) and isinstance(delib.get("budget"), dict) else {}
    budget = {**state_budget, **delib_budget}

    dispatched_calls = sum(
        1 for e in events
        if e.get("type") == "dispatched" and e.get("transport") != "host"
    )
    raw_budget_limit = (
        budget.get("budget_calls")
        if budget.get("budget_calls") is not None
        else budget.get("calls_limit", req.get("budget_calls", 14))
    )
    budget_limit = (
        int(raw_budget_limit)
        if isinstance(raw_budget_limit, (int, float)) and not isinstance(raw_budget_limit, bool)
        else 14
    )
    raw_wall_limit = (
        budget.get("wall_clock_seconds")
        if budget.get("wall_clock_seconds") is not None
        else budget.get("wall_clock_limit", req.get("wall_clock_seconds", 720.0))
    )
    wall_clock_limit = (
        float(raw_wall_limit)
        if isinstance(raw_wall_limit, (int, float)) and not isinstance(raw_wall_limit, bool)
        else 720.0
    )

    elapsed_seconds = None
    if events:
        try:
            t0 = datetime.fromisoformat(str(events[0]["time"]))
            t1 = datetime.fromisoformat(str(events[-1]["time"]))
            elapsed_seconds = round((t1 - t0).total_seconds(), 3)
        except (KeyError, ValueError, TypeError):
            elapsed_seconds = None

    proposals = _extract_proposals(delib or {}, jobs)
    s2_reviews = _extract_stage2_reviews(delib or {}, jobs)
    stage3 = (delib or {}).get("stage3") if isinstance((delib or {}).get("stage3"), dict) else {}
    premortem = stage3.get("premortem") if isinstance(stage3.get("premortem"), dict) else {}
    if not premortem and isinstance(jobs, dict):
        pm_job = jobs.get("premortem") or jobs.get("stage3_premortem") or {}
        if isinstance(pm_job, dict):
            pm_res = pm_job.get("result")
            if isinstance(pm_res, dict) and isinstance(pm_res.get("value"), dict):
                premortem = pm_res["value"]
    pm_chains = premortem.get("failure_chains") or premortem.get("chains") or premortem.get("failures") or []
    pm_chain_count = len(pm_chains) if isinstance(pm_chains, list) else 0

    checks: list[dict] = []

    def add_check(cid: str, stage: str, passed: bool, detail: str) -> None:
        checks.append({"id": cid, "stage": stage, "passed": bool(passed), "detail": detail})

    # CHK-00-MODE
    if state is None or raw_state_non_dict or raw_req_non_dict or raw_delib_non_dict:
        reason_bits = []
        if raw_state_non_dict or state is None:
            reason_bits.append("status.json 缺失或非 JSON 对象")
        if raw_req_non_dict:
            reason_bits.append("request.json 非 JSON 对象")
        if raw_delib_non_dict:
            reason_bits.append("status.deliberate 非 JSON 对象")
        add_check("CHK-00-MODE", "meta", False, "；".join(reason_bits))
    else:
        ok_mode = (
            isinstance(delib, dict)
            and delib.get("mode") in ("deliberate", "hybrid")
            and delib.get("gate") in ("one_way", "two_way")
            and phase == "completed"
            and state.get("block_category") != "technical"
        )
        add_check(
            "CHK-00-MODE",
            "meta",
            ok_mode,
            f"mode={mode_detected}, gate={gate}, phase={phase}, block_category={state.get('block_category')}",
        )

    # CHK-01-BUDGET
    recorded_candidates = []
    for k in ("total_calls", "calls_used"):
        if k in budget and budget[k] is not None:
            recorded_candidates.append(budget[k])
    recorded_ok = all(
        isinstance(v, int) and not isinstance(v, bool) and v <= 14 and v == dispatched_calls
        for v in recorded_candidates
    )
    ok_budget = (
        not events_corrupt
        and 1 <= dispatched_calls <= 14
        and dispatched_calls <= budget_limit
        and recorded_ok
    )
    budget_detail = f"dispatched_calls={dispatched_calls}, recorded={recorded_candidates or None}, limit={budget_limit}"
    if events_corrupt:
        budget_detail += f", {events_corrupt_detail}"
    add_check("CHK-01-BUDGET", "budget", ok_budget, budget_detail)

    # CHK-02-WALLCLOCK
    accumulated_active = budget.get("accumulated_active_seconds")
    if accumulated_active is not None:
        active_valid = isinstance(accumulated_active, (int, float)) and not isinstance(accumulated_active, bool)
        active_val = float(accumulated_active) if active_valid else None
        ok_wall = (
            active_val is not None
            and 0.0 <= active_val <= 720.0
            and wall_clock_limit <= 720.0
            and active_val <= wall_clock_limit
        )
        wall_detail = f"accumulated_active_seconds={active_val}, elapsed_seconds={elapsed_seconds}, wall_clock_limit={wall_clock_limit}"
    else:
        ok_wall = (
            elapsed_seconds is not None
            and 0.0 <= elapsed_seconds <= 720.0
            and wall_clock_limit <= 720.0
            and elapsed_seconds <= wall_clock_limit
        )
        wall_detail = f"elapsed_seconds={elapsed_seconds}, wall_clock_limit={wall_clock_limit}"
    add_check("CHK-02-WALLCLOCK", "budget", ok_wall, wall_detail)

    if not isinstance(delib, dict):
        for cid, stage in (
            ("CHK-11-INDEPENDENCE", "stage1"),
            ("CHK-12-ALTERNATIVES", "stage1"),
            ("CHK-13-ANONYMIZATION", "stage1"),
            ("CHK-21-NONOWN-REVIEW", "stage2"),
            ("CHK-22-STEELMAN-ANCHOR-FLIP", "stage2"),
            ("CHK-23-DISPERSION-OPEN", "stage2"),
            ("CHK-31-STAGE3-PATH", "stage3"),
            ("CHK-32-V2-LINEAGE", "stage3"),
            ("CHK-33-PREMORTEM", "stage3"),
            ("CHK-41-MATRIX-SENSITIVITY", "stage4"),
            ("CHK-42-GATE-B", "stage4"),
            ("CHK-43-RECUSAL-FALLBACK", "stage4"),
            ("CHK-44-GATE-A-ADR", "stage4"),
        ):
            add_check(cid, stage, False, "缺少有效 status.json['deliberate'] V2 状态")
    else:
        initiator = req.get("initiator")
        reviewer = req.get("reviewer") or "claude"
        req_members = req.get("members") if isinstance(req.get("members"), list) else []
        host_driver = (
            initiator
            if (req.get("host_initiator") or initiator == "antigravity")
            else ("antigravity" if "antigravity" in req_members else None)
        )

        # CHK-11-INDEPENDENCE
        anon = delib.get("anonymization")
        lineage = delib.get("lineage")
        s2_matrix = delib.get("stage2_matrix")
        s2_cands_map = s2_matrix.get("candidates") if isinstance(s2_matrix, dict) and isinstance(s2_matrix.get("candidates"), dict) else s2_matrix
        author_proposals = {}
        for k, v in proposals.items():
            if k == reviewer:
                continue
            lin_k = lineage.get(k) if isinstance(lineage, dict) and isinstance(lineage.get(k), dict) else None
            if lin_k is not None:
                if lin_k.get("derived_from"):
                    continue
                if lin_k.get("root_authors") == [reviewer]:
                    continue
            author_proposals[k] = v
        driver_authored = host_driver is not None and (
            host_driver in proposals
            or any(isinstance(r, dict) and r.get("reviewer") == host_driver for r in s2_reviews)
            or _contains_member_value(anon, host_driver)
            or _contains_member_value(lineage, host_driver)
            or _contains_member_value(s2_matrix, host_driver)
        )
        peer_leak_in_stage1 = False
        for jkey, job in jobs.items():
            if not isinstance(job, dict):
                continue
            if job.get("stage") in ("propose", "proposal", "stage1_propose") or _strip_hybrid_prefix(str(jkey)).startswith(("propose/", "proposal/")):
                pending = job.get("pending") if isinstance(job.get("pending"), dict) else {}
                if any(k in pending for k in ("peer_proposals", "other_proposals", "baseline_proposal")):
                    peer_leak_in_stage1 = True
        ok_11 = len(author_proposals) >= 3 and not driver_authored and not peer_leak_in_stage1
        add_check(
            "CHK-11-INDEPENDENCE",
            "stage1",
            ok_11,
            f"author_proposals={len(author_proposals)}, driver_authored={driver_authored}, peer_leak={peer_leak_in_stage1}",
        )

        # CHK-12-ALTERNATIVES
        missing_alts = []
        for author, prop in author_proposals.items():
            alts = prop.get("alternatives_considered") or prop.get("rejected_alternatives") or prop.get("alternatives") or []
            if not isinstance(alts, list) or len(alts) < 1:
                missing_alts.append(author)
                continue
            has_reason = any(
                isinstance(a, dict) and _nonempty(a.get("reason") or a.get("rejection_reason") or a.get("rationale"))
                for a in alts
            )
            if not has_reason:
                missing_alts.append(author)
        ok_12 = len(author_proposals) >= 1 and not missing_alts
        add_check(
            "CHK-12-ALTERNATIVES",
            "stage1",
            ok_12,
            f"missing_or_unreasoned_alternatives={missing_alts}",
        )

        # CHK-13-ANONYMIZATION
        p_keys = [k for k in (anon or {}) if isinstance(k, str) and re.fullmatch(r"P[1-9]\d*", k)] if isinstance(anon, dict) else []
        s2_identity_leak = False
        for jkey, job in jobs.items():
            if not isinstance(job, dict):
                continue
            if job.get("stage") in ("blind_review", "stage2_review", "peer_review") or _strip_hybrid_prefix(str(jkey)).startswith(("blind_review/", "stage2_review/")):
                pending = job.get("pending") if isinstance(job.get("pending"), dict) else {}
                cands = pending.get("candidates") or pending.get("proposals") or []
                if isinstance(cands, dict):
                    cands = list(cands.values())
                if isinstance(cands, list):
                    for cand in cands:
                        if isinstance(cand, dict) and any(k in cand and cand[k] for k in ("author", "member", "root_authors", "session")):
                            s2_identity_leak = True
        ok_13 = (
            isinstance(anon, dict)
            and len(p_keys) >= 3
            and isinstance(lineage, dict)
            and all(pk in lineage for pk in p_keys)
            and not s2_identity_leak
        )
        add_check(
            "CHK-13-ANONYMIZATION",
            "stage1",
            ok_13,
            f"anon_labels={sorted(p_keys)}, identity_leak={s2_identity_leak}",
        )

        # CHK-21-NONOWN-REVIEW
        raw_s2_val = delib.get("stage2_reviews")
        s2_entries_corrupt = isinstance(raw_s2_val, list) and any(not isinstance(item, dict) for item in raw_s2_val)
        corrupt_root_authors = False
        if isinstance(lineage, dict):
            for lval in lineage.values():
                if isinstance(lval, dict) and "root_authors" in lval and lval["root_authors"] is not None:
                    ra = lval["root_authors"]
                    if not isinstance(ra, list) or not all(isinstance(x, str) for x in ra):
                        corrupt_root_authors = True
        self_reviews = []
        reviewers_seen: set[str] = set()
        reviewed_by: dict[str, set[str]] = {}
        all_reviewed_cids: set[str] = set()

        def _owners_of(cid: str) -> set[str]:
            owners: set[str] = set()
            if isinstance(lineage, dict) and isinstance(cid, str) and cid in lineage and isinstance(lineage[cid], dict):
                roots = lineage[cid].get("root_authors")
                if isinstance(roots, list):
                    owners.update(x for x in roots if isinstance(x, str) and x)
            if isinstance(anon, dict) and isinstance(cid, str) and cid in anon and isinstance(anon[cid], str):
                owners.add(anon[cid])
            return owners

        for rev in s2_reviews:
            if not isinstance(rev, dict):
                s2_entries_corrupt = True
                continue
            r_member = rev.get("reviewer")
            cid = rev.get("candidate_id") or rev.get("candidate") or rev.get("proposal_id")
            if r_member is not None and not isinstance(r_member, str):
                s2_entries_corrupt = True
                continue
            if cid is not None and not isinstance(cid, str):
                s2_entries_corrupt = True
                continue
            if isinstance(r_member, str) and r_member.strip():
                reviewers_seen.add(r_member)
            if isinstance(r_member, str) and r_member.strip() and isinstance(cid, str) and cid.strip():
                reviewed_by.setdefault(r_member, set()).add(cid)
            if isinstance(cid, str) and cid.strip():
                all_reviewed_cids.add(cid)
            if isinstance(r_member, str) and isinstance(cid, str) and r_member in _owners_of(cid):
                self_reviews.append((r_member, cid))

        expected_s2_reviewers: set[str] = set()
        for k in author_proposals:
            lin_k = lineage.get(k) if isinstance(lineage, dict) and isinstance(lineage.get(k), dict) else None
            if lin_k is not None and isinstance(lin_k.get("root_authors"), list):
                expected_s2_reviewers.update(x for x in lin_k["root_authors"] if isinstance(x, str) and x)
            else:
                expected_s2_reviewers.add(k)
        if isinstance(reviewer, str) and reviewer and (reviewer in req_members or not req_members):
            expected_s2_reviewers.add(reviewer)

        expected_candidates: set[str] = set()
        for pk in p_keys:
            owner = anon.get(pk) if isinstance(anon, dict) else None
            if (
                (isinstance(owner, str) and (owner in author_proposals or owner in proposals))
                or (isinstance(s2_cands_map, dict) and pk in s2_cands_map)
            ):
                expected_candidates.add(pk)
        if not expected_candidates:
            expected_candidates = set(p_keys)

        missing_pairs = []
        for r_member in sorted(expected_s2_reviewers):
            got = reviewed_by.get(r_member, set())
            for cid in sorted(expected_candidates):
                if r_member in _owners_of(cid):
                    continue
                if cid not in got:
                    missing_pairs.append(f"{r_member}->{cid}")
        zero_review_cands = sorted(cid for cid in expected_candidates if cid not in all_reviewed_cids)

        ok_21 = (
            not s2_entries_corrupt
            and not corrupt_root_authors
            and len(s2_reviews) >= 3
            and len(expected_candidates) >= 3
            and not self_reviews
            and (not expected_s2_reviewers or expected_s2_reviewers <= reviewers_seen)
            and not missing_pairs
            and not zero_review_cands
        )
        add_check(
            "CHK-21-NONOWN-REVIEW",
            "stage2",
            ok_21,
            f"reviews={len(s2_reviews)}, reviewers={sorted(reviewers_seen)}, self_reviews={self_reviews}, missing_pairs={missing_pairs}, zero_review_cands={zero_review_cands}, s2_corrupt={s2_entries_corrupt}, root_authors_corrupt={corrupt_root_authors}",
        )

        # CHK-22-STEELMAN-ANCHOR-FLIP
        missing_s2_gates = []
        for idx, rev in enumerate(s2_reviews):
            steelman = rev.get("steelman") or rev.get("steelman_restatement")
            anchors = rev.get("evidence_anchors") or rev.get("evidence") or rev.get("anchors")
            if not _nonempty(anchors):
                ds = rev.get("dim_scores")
                if isinstance(ds, dict) and ds and all(
                    isinstance(dv, dict) and _nonempty(dv.get("evidence_anchor"))
                    for dv in ds.values()
                ):
                    anchors = [dv["evidence_anchor"] for dv in ds.values()]
            flip = rev.get("flip_condition") or rev.get("flip_conditions") or rev.get("reconsider_if")
            if not (_nonempty(steelman) and _nonempty(anchors) and _nonempty(flip)):
                cid_lbl = rev.get("candidate_id") or rev.get("proposal_id") or idx
                missing_s2_gates.append(f"{rev.get('reviewer','?')}:{cid_lbl}")
        ok_22 = len(s2_reviews) >= 1 and not missing_s2_gates
        add_check(
            "CHK-22-STEELMAN-ANCHOR-FLIP",
            "stage2",
            ok_22,
            f"missing_steelman_anchor_or_flip={missing_s2_gates}",
        )

        # CHK-23-DISPERSION-OPEN
        open_disagreements = delib.get("open_disagreements")
        raw_delib_sel = delib.get("selected_disagreements")
        raw_s3_sel = stage3.get("selected_disagreements")
        selected = raw_delib_sel if raw_delib_sel is not None else raw_s3_sel
        selected_type_ok = (
            (raw_delib_sel is None or isinstance(raw_delib_sel, list))
            and (raw_s3_sel is None or isinstance(raw_s3_sel, list))
        )
        selected_count = len(selected) if isinstance(selected, list) else 0
        has_dispersion_metrics = False
        high_disp_items: list[tuple[str, str]] = []
        if isinstance(s2_cands_map, dict) and s2_cands_map:
            for cid, row in s2_cands_map.items():
                if not isinstance(row, dict):
                    continue
                dims = row.get("dimensions") or row.get("dims") or row
                if isinstance(dims, dict):
                    for dname, dinfo in dims.items():
                        if isinstance(dinfo, dict) and ("dispersion" in dinfo or "spread" in dinfo or "std" in dinfo or "stdev" in dinfo):
                            has_dispersion_metrics = True
                            disp_val = dinfo.get("spread") if dinfo.get("spread") is not None else dinfo.get("dispersion")
                            if dinfo.get("high_dispersion") is True or (
                                _is_finite_num(disp_val) and float(disp_val) >= 3.0
                            ):
                                high_disp_items.append((str(cid), str(dname)))
                if "dispersion" in row or "max_dispersion" in row or "overall_spread" in row:
                    has_dispersion_metrics = True
        # Independently check per-(candidate, dimension) score spread in stage2_reviews
        s2_dim_scores: dict[tuple[str, str], list[float]] = {}
        for rev in s2_reviews:
            if not isinstance(rev, dict):
                continue
            cid = rev.get("candidate_id") or rev.get("candidate") or rev.get("proposal_id")
            sc = rev.get("scores")
            ds = rev.get("dim_scores")
            if isinstance(cid, str) and cid.strip():
                if isinstance(sc, dict):
                    for dname, sval in sc.items():
                        if _is_finite_num(sval):
                            s2_dim_scores.setdefault((cid, str(dname)), []).append(float(sval))
                elif isinstance(ds, dict):
                    for dname, dentry in ds.items():
                        sval = dentry.get("score") if isinstance(dentry, dict) else dentry
                        if _is_finite_num(sval):
                            s2_dim_scores.setdefault((cid, str(dname)), []).append(float(sval))
        for (cid, dname), vals in s2_dim_scores.items():
            if len(vals) >= 2 and (max(vals) - min(vals)) >= 3.0:
                if (cid, dname) not in high_disp_items:
                    high_disp_items.append((cid, dname))

        open_valid = isinstance(open_disagreements, list) and all(
            isinstance(d, dict)
            and _nonempty(d.get("claim") or d.get("disputed_claim") or d.get("summary"))
            and _nonempty(d.get("missing_evidence"))
            and _nonempty(d.get("affected_decision"))
            and _nonempty(d.get("revisit_trigger"))
            for d in open_disagreements
        )
        high_disp_covered = (not high_disp_items) or (isinstance(open_disagreements, list) and len(open_disagreements) >= 1)
        ok_23 = has_dispersion_metrics and open_valid and high_disp_covered and selected_type_ok and selected_count <= 2
        add_check(
            "CHK-23-DISPERSION-OPEN",
            "stage2",
            ok_23,
            f"has_dispersion={has_dispersion_metrics}, open_valid={open_valid}, high_disp_covered={high_disp_covered}, selected_type_ok={selected_type_ok}, selected_count={selected_count}",
        )

        # CHK-31-STAGE3-PATH
        s3_path = stage3.get("path") or stage3.get("branch")
        triggers = stage3.get("triggers") if isinstance(stage3.get("triggers"), dict) else {}
        triggers_premature = bool(
            triggers.get("premature_convergence")
            or triggers.get("identical_mechanisms")
            or (_is_finite_num(triggers.get("max_similarity")) and float(triggers["max_similarity"]) >= 0.78)
            or triggers.get("counterexample_count") == 0
            or triggers.get("zero_substantive_counterexamples")
            or triggers.get("low_score_spread")
            or (_is_finite_num(triggers.get("score_spread")) and float(triggers["score_spread"]) <= 0.5)
        )

        # Independently recompute convergence / counterexample / spread signals from Stage 1 + Stage 2
        prop_texts = [
            str(p.get("proposal") or p.get("text") or p.get("summary") or "").strip()
            for p in author_proposals.values()
            if isinstance(p, dict) and str(p.get("proposal") or p.get("text") or p.get("summary") or "").strip()
        ]
        recomputed_max_sim = 0.0
        if len(prop_texts) >= 2:
            recomputed_max_sim = max(
                SequenceMatcher(None, prop_texts[i], prop_texts[j]).ratio()
                for i in range(len(prop_texts))
                for j in range(i + 1, len(prop_texts))
            )
        mech_tags = []
        for p in author_proposals.values():
            if not isinstance(p, dict):
                continue
            raw_m = p.get("mechanism") or p.get("core_mechanism") or p.get("mechanism_tags")
            if isinstance(raw_m, list):
                cleaned_m = tuple(sorted(str(x).strip() for x in raw_m if _nonempty(x)))
                if cleaned_m:
                    mech_tags.append(cleaned_m)
            elif isinstance(raw_m, str) and raw_m.strip():
                mech_tags.append(raw_m.strip())
        recomputed_identical_mechs = (
            len(mech_tags) >= 2
            and len(mech_tags) == len(author_proposals)
            and len(set(mech_tags)) == 1
        )
        ce_count = 0
        for rev in s2_reviews:
            ce = (
                rev.get("counterexample")
                if rev.get("counterexample") is not None
                else (rev.get("counterexamples") if rev.get("counterexamples") is not None else rev.get("counterexamples_or_gaps"))
            )
            if isinstance(ce, list):
                ce_count += sum(
                    1 for item in ce
                    if (isinstance(item, str) and item.strip().casefold() not in _NO_COUNTEREXAMPLE_MARKERS)
                    or (isinstance(item, dict) and _nonempty(item))
                )
            elif isinstance(ce, str) and ce.strip().casefold() not in _NO_COUNTEREXAMPLE_MARKERS:
                ce_count += 1
            elif isinstance(ce, dict) and _nonempty(ce):
                ce_count += 1
        recomputed_zero_ce = len(s2_reviews) >= 1 and ce_count == 0

        cand_scores: list[float] = []
        if isinstance(s2_cands_map, dict):
            for row in s2_cands_map.values():
                if isinstance(row, dict) and _is_finite_num(row.get("weighted_score")):
                    cand_scores.append(float(row["weighted_score"]))
        if len(cand_scores) < 2 and s2_reviews:
            by_cand: dict[str, list[float]] = {}
            for rev in s2_reviews:
                cid = rev.get("candidate_id") or rev.get("candidate") or rev.get("proposal_id")
                sc = rev.get("scores")
                ds = rev.get("dim_scores")
                if isinstance(cid, str) and cid:
                    vals = []
                    if isinstance(sc, dict) and sc:
                        vals = [float(v) for v in sc.values() if _is_finite_num(v)]
                    elif isinstance(ds, dict) and ds:
                        vals = [float(v["score"]) for v in ds.values() if isinstance(v, dict) and _is_finite_num(v.get("score"))]
                    if vals:
                        by_cand.setdefault(cid, []).append(sum(vals) / len(vals))
            cand_scores = [sum(v) / len(v) for v in by_cand.values() if v]
        recomputed_low_spread = len(cand_scores) >= 2 and (max(cand_scores) - min(cand_scores)) <= 0.5

        premature_conv = (
            triggers_premature
            or recomputed_max_sim >= 0.78
            or recomputed_identical_mechs
            or recomputed_zero_ce
            or recomputed_low_spread
        )
        ok_31 = s3_path in ("full_refactor", "premortem_only", "skip")
        if s3_path == "skip" and (gate == "one_way" or premature_conv or selected_count > 0):
            ok_31 = False
        add_check(
            "CHK-31-STAGE3-PATH",
            "stage3",
            ok_31,
            f"path={s3_path}, gate={gate}, premature_conv={premature_conv}, max_sim={round(recomputed_max_sim, 3)}, ce_count={ce_count}, low_spread={recomputed_low_spread}",
        )

        # CHK-32-V2-LINEAGE
        v2_accepted = stage3["v2_accepted"] if "v2_accepted" in stage3 else stage3.get("v2_retained", True)
        v2_id = stage3.get("v2_id") or ("V2" if "V2" in proposals else "v2")
        if s3_path == "full_refactor":
            if v2_accepted:
                v2_obj: dict = {}
                if isinstance(proposals.get(v2_id), dict):
                    v2_obj.update(proposals[v2_id])
                if isinstance(jobs, dict):
                    v2_job = jobs.get("v2_refactor")
                    if isinstance(v2_job, dict) and isinstance(v2_job.get("result"), dict) and isinstance(v2_job["result"].get("value"), dict):
                        v2_obj.update(v2_job["result"]["value"])
                if isinstance(stage3.get("v2"), dict):
                    v2_obj.update(stage3["v2"])
                v2_fields_ok = all(
                    k in v2_obj for k in ("inherited_mechanisms", "replaced_mechanisms", "discarded_mechanisms", "remaining_issues")
                )
                rep_mechs = v2_obj.get("replaced_mechanisms")
                disc_mechs = v2_obj.get("discarded_mechanisms")
                v2_mech_change_ok = (
                    (isinstance(rep_mechs, list) and any(_nonempty(x) for x in rep_mechs))
                    or (isinstance(disc_mechs, list) and any(_nonempty(x) for x in disc_mechs))
                )
                s3_lin = stage3.get("lineage") if isinstance(stage3.get("lineage"), dict) else (
                    lineage.get(v2_id) if isinstance(lineage, dict) and isinstance(lineage.get(v2_id), dict) else (
                        lineage.get("v2") if isinstance(lineage, dict) and isinstance(lineage.get("v2"), dict) else {}
                    )
                )
                ref_a = s3_lin.get("refactor_author") or stage3.get("refactor_author")
                pm_a = s3_lin.get("premortem_author") or stage3.get("premortem_author")
                rr_a = s3_lin.get("rereview_author") or stage3.get("rereview_author")
                explicit_top1_a = stage3.get("stage2_top1_author") or s3_lin.get("stage2_top1_author")

                derived_top1_a = None
                if isinstance(s2_cands_map, dict):
                    scored_cands = []
                    for cid, row in s2_cands_map.items():
                        if isinstance(row, dict) and _is_finite_num(row.get("weighted_score")):
                            scored_cands.append((float(row["weighted_score"]), str(cid)))
                    if scored_cands:
                        scored_cands.sort(key=lambda item: (-item[0], item[1]))
                        top_cid = scored_cands[0][1]
                        if isinstance(anon, dict) and isinstance(anon.get(top_cid), str) and "+" not in anon[top_cid]:
                            derived_top1_a = anon[top_cid]
                        elif isinstance(lineage, dict) and isinstance(lineage.get(top_cid), dict):
                            roots = lineage[top_cid].get("root_authors")
                            if isinstance(roots, list) and len(roots) == 1 and isinstance(roots[0], str):
                                derived_top1_a = roots[0]

                top1_authors = {a for a in (explicit_top1_a, derived_top1_a) if isinstance(a, str) and _nonempty(a)}
                s3_roots = s3_lin.get("root_authors")
                driver_in_s3 = host_driver is not None and (
                    ref_a == host_driver
                    or pm_a == host_driver
                    or rr_a == host_driver
                    or (isinstance(s3_roots, list) and host_driver in s3_roots)
                )
                isolated = (
                    isinstance(ref_a, str)
                    and isinstance(pm_a, str)
                    and _nonempty(ref_a)
                    and _nonempty(pm_a)
                    and ref_a != pm_a
                    and ref_a not in top1_authors
                    and (not rr_a or (isinstance(rr_a, str) and rr_a != ref_a and rr_a != pm_a))
                    and not driver_in_s3
                )
                sim = stage3.get("similarity") if stage3.get("similarity") is not None else stage3.get("substantive_similarity")
                if sim is None:
                    sim_ok = True
                elif isinstance(sim, bool):
                    sim_ok = False
                else:
                    try:
                        sim_val = float(sim)
                        sim_ok = math.isfinite(sim_val) and 0.0 <= sim_val < 0.90
                    except (TypeError, ValueError):
                        sim_ok = False

                v2_prop_text = str(v2_obj.get("proposal") or v2_obj.get("text") or v2_obj.get("summary") or "").strip()
                v2_mech_text = str(v2_obj.get("mechanism") or v2_obj.get("core_mechanism") or "").strip()
                compare_pool: list[tuple[str, str]] = []
                for pk, p in proposals.items():
                    if str(pk) == v2_id or str(pk).casefold() == "v2":
                        continue
                    if isinstance(p, dict):
                        compare_pool.append((
                            str(p.get("proposal") or p.get("text") or p.get("summary") or "").strip(),
                            str(p.get("mechanism") or p.get("core_mechanism") or "").strip(),
                        ))
                base_job = jobs.get("baseline") if isinstance(jobs, dict) else None
                if isinstance(base_job, dict) and isinstance(base_job.get("result"), dict):
                    base_val = base_job["result"].get("value")
                    if isinstance(base_val, dict) and isinstance(base_val.get("executable_proposal"), dict):
                        ep = base_val["executable_proposal"]
                        compare_pool.append((
                            str(ep.get("proposal") or ep.get("text") or ep.get("summary") or "").strip(),
                            str(ep.get("mechanism") or ep.get("core_mechanism") or "").strip(),
                        ))
                recomputed_v2_sim = 0.0
                for p_prop, p_mech in compare_pool:
                    if v2_prop_text and p_prop:
                        recomputed_v2_sim = max(recomputed_v2_sim, SequenceMatcher(None, v2_prop_text, p_prop).ratio())
                    if (v2_prop_text or v2_mech_text) and (p_prop or p_mech):
                        v2_comb = f"{v2_prop_text}\n{v2_mech_text}".strip()
                        p_comb = f"{p_prop}\n{p_mech}".strip()
                        if v2_comb and p_comb:
                            recomputed_v2_sim = max(recomputed_v2_sim, SequenceMatcher(None, v2_comb, p_comb).ratio())
                if recomputed_v2_sim >= 0.90:
                    sim_ok = False

                baseline_ok = True
                if s3_lin.get("derived_from_baseline"):
                    baseline_ok = (rr_a != reviewer) and _nonempty(s3_lin.get("conflict_disclosure") or stage3.get("conflict_disclosure"))
                ok_32 = v2_fields_ok and v2_mech_change_ok and isolated and sim_ok and baseline_ok
                detail_32 = f"v2_fields={v2_fields_ok}, mech_change={v2_mech_change_ok}, isolated={isolated}, driver_in_s3={driver_in_s3}, ref={ref_a}, top1={sorted(top1_authors)}, sim={sim}, recomputed_sim={round(recomputed_v2_sim, 3)}, baseline_ok={baseline_ok}"
            else:
                ok_32 = _nonempty(stage3.get("v2_discarded_reason") or stage3.get("discard_reason"))
                detail_32 = f"v2_discarded={stage3.get('v2_discarded_reason') or stage3.get('discard_reason')}"
        else:
            ok_32 = s3_path in ("premortem_only", "skip")
            detail_32 = f"not applicable for path={s3_path}"
        add_check("CHK-32-V2-LINEAGE", "stage3", ok_32, detail_32)

        # CHK-33-PREMORTEM
        if s3_path in ("full_refactor", "premortem_only"):
            chains_ok = (
                isinstance(pm_chains, list)
                and len(pm_chains) >= 3
                and all(
                    isinstance(c, dict)
                    and _nonempty(c.get("trigger") or c.get("trigger_condition"))
                    and _nonempty(c.get("severity"))
                    and _nonempty(c.get("early_signal"))
                    and _nonempty(c.get("stop_loss") or c.get("stop_loss_action"))
                    for c in pm_chains
                )
            )
            add_check("CHK-33-PREMORTEM", "stage3", chains_ok, f"failure_chains={pm_chain_count}")
        else:
            add_check("CHK-33-PREMORTEM", "stage3", s3_path == "skip" and gate == "two_way", f"skipped on path={s3_path}, gate={gate}")

        # CHK-41-MATRIX-SENSITIVITY
        adr = delib.get("adr") if isinstance(delib.get("adr"), dict) else {}
        s4_analysis = delib.get("stage4_analysis") if isinstance(delib.get("stage4_analysis"), dict) else {}
        frozen_obj = delib.get("frozen") if isinstance(delib.get("frozen"), dict) else {}
        s4_matrix = delib.get("stage4_matrix") or s4_analysis.get("matrix") or adr.get("weighted_matrix") or s2_cands_map
        hc = delib.get("hard_constraints_check") or s4_analysis.get("hard_constraint_screen") or adr.get("hard_constraints_check")
        sens = delib.get("weight_sensitivity") or s4_analysis.get("sensitivity") or adr.get("weight_sensitivity")
        missing_ev = (
            delib.get("missing_evidence")
            if "missing_evidence" in delib
            else (s4_analysis.get("missing_evidence") if "missing_evidence" in s4_analysis else adr.get("missing_evidence"))
        )
        weights = (
            adr.get("weights")
            or adr.get("frozen_weights")
            or delib.get("weights")
            or s4_analysis.get("weights")
            or frozen_obj.get("weights")
        )

        matrix_math_ok = True
        matrix_math_err = ""
        weights_finite_ok = True
        for w_src in (
            adr.get("weights"),
            adr.get("frozen_weights"),
            delib.get("weights"),
            s4_analysis.get("weights"),
            frozen_obj.get("weights"),
        ):
            if w_src is None:
                continue
            if not isinstance(w_src, dict) or not w_src or not all(_is_finite_num(wv) and float(wv) > 0 for wv in w_src.values()):
                weights_finite_ok = False
                matrix_math_err = "weights 包含非有限、非正或非数值权重"
                break
        if weights_finite_ok and isinstance(s4_matrix, dict):
            for cid, row in s4_matrix.items():
                if isinstance(row, dict) and row.get("weights") is not None:
                    rw = row["weights"]
                    if not isinstance(rw, dict) or not rw or not all(_is_finite_num(wv) and float(wv) > 0 for wv in rw.values()):
                        weights_finite_ok = False
                        matrix_math_err = f"{cid}.weights 包含非有限、非正或非数值权重"
                        break

        def _dim_allows_none_mean(dinfo: dict) -> bool:
            src = str(dinfo.get("source", ""))
            return dinfo.get("rater_count", 0) == 0 and (
                src in ("missing_rereview", "hybrid_budget_skipped") or src.startswith("inherited:")
            )

        matrix_cols_ok = isinstance(s4_matrix, dict) and bool(s4_matrix) and all(
            isinstance(row, dict)
            and isinstance(row.get("dimensions") or row.get("dims"), dict)
            and len(row.get("dimensions") or row.get("dims")) > 0
            and (
                ("rater_count" in row and "missing_raters" in row)
                or all(
                    isinstance(dinfo, dict) and "rater_count" in dinfo and "missing_raters" in dinfo
                    for dinfo in (row.get("dimensions") or row.get("dims")).values()
                )
            )
            for row in s4_matrix.values()
        )
        if matrix_cols_ok:
            for cid, row in s4_matrix.items():
                actual_ws = row.get("weighted_score")
                if not _is_finite_num(actual_ws):
                    matrix_math_ok = False
                    matrix_math_err = f"{cid}.weighted_score={actual_ws!r} 非有限数值"
                    break
                dims = row.get("dimensions") or row.get("dims")
                if not isinstance(dims, dict) or not dims:
                    matrix_math_ok = False
                    matrix_math_err = f"{cid} 缺少非空 dimensions"
                    break
                avail_num = 0.0
                avail_w = 0.0
                for dname, dinfo in dims.items():
                    if not isinstance(dinfo, dict):
                        matrix_math_ok = False
                        matrix_math_err = f"{cid}.{dname} 维度对象无效"
                        break
                    src = str(dinfo.get("source", "")).casefold()
                    if "imput" in src or dinfo.get("imputed") is True:
                        matrix_math_ok = False
                        matrix_math_err = f"{cid}.{dname} 使用了禁止的均值插补 ({dinfo.get('source')})"
                        break
                    mean_val = dinfo.get("mean") if "mean" in dinfo else dinfo.get("score")
                    if mean_val is None:
                        if not _dim_allows_none_mean(dinfo):
                            matrix_math_ok = False
                            matrix_math_err = f"{cid}.{dname}.mean=None 非法缺失"
                            break
                    elif not _is_finite_num(mean_val):
                        matrix_math_ok = False
                        matrix_math_err = f"{cid}.{dname}.mean={mean_val!r} 非有限数值"
                        break
                    if isinstance(weights, dict) and dname in weights:
                        w_raw = weights[dname]
                        if not (_is_finite_num(w_raw) and float(w_raw) > 0):
                            weights_finite_ok = False
                            matrix_math_err = matrix_math_err or f"weights[{dname!r}]={w_raw!r} 非有限正数"
                            break
                        if mean_val is not None:
                            w = float(w_raw)
                            avail_num += float(mean_val) * w
                            avail_w += w
                if not matrix_math_ok or not weights_finite_ok:
                    break
                if avail_w > 0:
                    expected_ws = avail_num / avail_w
                    if not _is_finite_num(expected_ws) or abs(float(actual_ws) - expected_ws) > 0.05:
                        matrix_math_ok = False
                        matrix_math_err = f"{cid}.weighted_score={actual_ws} 与按维加权均值 {expected_ws:.4f} 不一致"
                        break
                elif isinstance(weights, dict) and weights and not all(_dim_allows_none_mean(dinfo) for dinfo in dims.values() if isinstance(dinfo, dict)):
                    matrix_math_ok = False
                    matrix_math_err = f"{cid} 没有任何匹配权重的有效维度"
                    break

        ok_41 = _nonempty(hc) and matrix_cols_ok and matrix_math_ok and weights_finite_ok and _nonempty(sens) and isinstance(missing_ev, list)
        add_check(
            "CHK-41-MATRIX-SENSITIVITY",
            "stage4",
            ok_41,
            f"hc={_nonempty(hc)}, matrix_cols={matrix_cols_ok}, matrix_math={matrix_math_ok}, weights_finite={weights_finite_ok} ({matrix_math_err}), sensitivity={_nonempty(sens)}, missing_ev_list={isinstance(missing_ev, list)}",
        )

        # Shared Stage 4 review / substitute job extraction
        raw_review = state.get("review")
        review_type_ok = raw_review is None or isinstance(raw_review, dict)
        review_obj = raw_review if isinstance(raw_review, dict) else {}
        seal_status = delib.get("seal_status") or ("seal" if isinstance(state.get("seal"), dict) and state.get("seal") else None)

        review_job_results: list[tuple[str, str | None, dict]] = []
        # (round_no, route_hint, member, value)
        sub_job_results: list[tuple[int | None, str | None, str | None, dict | None]] = []
        for jk, job in jobs.items():
            if not isinstance(job, dict):
                continue
            res = job.get("result")
            if not isinstance(res, dict):
                continue
            mem = res.get("member") if isinstance(res.get("member"), str) else None
            val = res.get("value") if isinstance(res.get("value"), dict) else None
            norm_jk = _strip_hybrid_prefix(str(jk))
            if job.get("stage") == "review" or norm_jk == "review" or re.fullmatch(r"review/\d+", norm_jk):
                if val is not None:
                    review_job_results.append((norm_jk, mem, val))
            elif job.get("stage") == "review_substitute" or norm_jk.startswith("review_substitute"):
                raw_suffix = norm_jk.split("/", 1)[1] if "/" in norm_jk else None
                if raw_suffix is not None and raw_suffix.isdigit():
                    round_no = int(raw_suffix)
                    route_hint = None
                else:
                    round_no = None
                    route_hint = raw_suffix
                if mem or val is not None:
                    sub_job_results.append((round_no, route_hint, mem, val))

        raw_rev_rnd = review_obj.get("round")
        final_rnd = raw_rev_rnd if isinstance(raw_rev_rnd, int) and not isinstance(raw_rev_rnd, bool) else None
        has_numbered_sub_rounds = any(rno is not None for rno, _, _, _ in sub_job_results)
        if final_rnd is not None and has_numbered_sub_rounds:
            final_sub_job_results = [
                (rno, rh, mem, val)
                for rno, rh, mem, val in sub_job_results
                if rno is None or rno == final_rnd
            ]
        else:
            final_sub_job_results = list(sub_job_results)

        has_executed_review = (
            isinstance(raw_review, dict)
            or bool(review_job_results)
            or any(val is not None for _, _, _, val in final_sub_job_results)
        )

        # CHK-42-GATE-B
        gate_b = delib.get("gate_b") or review_obj.get("gate_b")
        if gate_b is None and review_job_results:
            gate_b = review_job_results[-1][2].get("gate_b")
        overridden = delib.get("overridden_v_codes") or []

        def _check_review_payload_veto(payload_obj: dict) -> bool:
            if payload_obj.get("subjective_downgrade") is True and payload_obj.get("verdict") == "pass":
                return False
            if _matches_subjective_veto(payload_obj.get("reason")):
                return True
            f_obj = payload_obj.get("finding")
            if isinstance(f_obj, dict):
                if _matches_subjective_veto(f_obj.get("issue")) or _matches_subjective_veto(f_obj.get("change")):
                    return True
            f_list = payload_obj.get("findings")
            if isinstance(f_list, list):
                for fi in f_list:
                    if isinstance(fi, dict) and (_matches_subjective_veto(fi.get("issue")) or _matches_subjective_veto(fi.get("change"))):
                        return True
            return False

        subjective_veto = _check_review_payload_veto(review_obj)
        for _, _, rval in review_job_results:
            if _check_review_payload_veto(rval):
                subjective_veto = True
        for _, _, _, sval in sub_job_results:
            if isinstance(sval, dict) and _check_review_payload_veto(sval):
                subjective_veto = True

        def _inspect_gate_b(gb_obj, *, allow_downgraded_pass: bool = False) -> tuple[bool, list[str], list[str], bool]:
            if not isinstance(gb_obj, dict):
                return False, [], [], False
            m_anchors: list[str] = []
            f_codes: list[str] = []
            subj = False
            for vc in V_CODES:
                entry = gb_obj.get(vc)
                if isinstance(entry, dict):
                    ev = entry.get("evidence", "")
                    if _matches_subjective_veto(ev):
                        if entry.get("status") == "fail" or not allow_downgraded_pass:
                            subj = True
                    if entry.get("status") == "fail":
                        f_codes.append(vc)
                        if not _has_factual_evidence(ev):
                            m_anchors.append(vc)
            complete = (
                all(
                    isinstance(gb_obj.get(vc), dict)
                    and gb_obj[vc].get("status") in ("pass", "fail", "unverified")
                    and _nonempty(gb_obj[vc].get("evidence"))
                    for vc in V_CODES
                )
                and not m_anchors
            )
            return complete, f_codes, m_anchors, subj

        final_downgraded = (
            (review_obj.get("subjective_downgrade") is True and review_obj.get("verdict") == "pass")
            or any(
                isinstance(sval, dict) and sval.get("subjective_downgrade") is True and sval.get("verdict") == "pass"
                for _, _, _, sval in final_sub_job_results
            )
            or (
                bool(review_job_results)
                and review_job_results[-1][2].get("subjective_downgrade") is True
                and review_job_results[-1][2].get("verdict") == "pass"
            )
        )
        gate_b_complete, failed_vcodes, _, gb_subj = _inspect_gate_b(gate_b, allow_downgraded_pass=final_downgraded)
        if gb_subj:
            subjective_veto = True

        override_ok = (
            isinstance(overridden, list)
            and all(isinstance(vc, str) and vc in V_CODES for vc in overridden)
            and len(overridden) <= 1
            and len(set(overridden)) == len(overridden)
        )
        overridden_set = set(overridden) if (isinstance(overridden, list) and all(isinstance(vc, str) for vc in overridden)) else set()
        if overridden:
            if seal_status == "seal" or (phase == "completed" and seal_status != "conditional_seal"):
                override_ok = False
            if not all(_nonempty(adr.get(k) or delib.get(k)) for k in ("residual_risk", "owner", "reopen_trigger")):
                override_ok = False
        if seal_status == "conditional_seal":
            override_ok = override_ok and len(overridden) == 1 and all(
                _nonempty(adr.get(k) or delib.get(k))
                for k in ("residual_risk", "owner", "reopen_trigger")
            )

        consistency_ok = True
        rev_own_gb = review_obj.get("gate_b")
        if isinstance(rev_own_gb, dict):
            rev_own_dg = review_obj.get("subjective_downgrade") is True and review_obj.get("verdict") == "pass"
            _, rev_own_fails, _, _ = _inspect_gate_b(rev_own_gb, allow_downgraded_pass=rev_own_dg)
        else:
            rev_own_fails = failed_vcodes
        if rev_own_fails and review_obj.get("verdict") == "pass":
            consistency_ok = False
        if failed_vcodes:
            if seal_status in ("seal", "limited_pilot"):
                consistency_ok = False
            if phase == "completed" and seal_status == "conditional_seal" and not (set(failed_vcodes) <= overridden_set):
                consistency_ok = False

        # Cross-check baseline shortlist/chosen route's review_substitute verdict & gate_b
        raw_shortlist_for_42 = delib.get("shortlist")
        shortlist_42 = raw_shortlist_for_42 if isinstance(raw_shortlist_for_42, list) else (list(s4_matrix.keys()) if isinstance(s4_matrix, dict) else [])
        raw_chosen_for_42 = adr.get("chosen_id") or adr.get("chosen_route")
        chosen_for_42 = raw_chosen_for_42 if isinstance(raw_chosen_for_42, str) else None
        baseline_42 = {
            cid for cid in shortlist_42
            if isinstance(cid, str) and isinstance(lineage, dict) and isinstance(lineage.get(cid), dict) and lineage[cid].get("derived_from_baseline")
        }
        if chosen_for_42 and isinstance(lineage, dict) and isinstance(lineage.get(chosen_for_42), dict) and lineage[chosen_for_42].get("derived_from_baseline"):
            baseline_42.add(chosen_for_42)

        for _, _, _, sval in sub_job_results:
            if isinstance(sval, dict):
                s_dg = sval.get("subjective_downgrade") is True and sval.get("verdict") == "pass"
                _, _, _, s_subj_all = _inspect_gate_b(sval.get("gate_b"), allow_downgraded_pass=s_dg)
                if s_subj_all:
                    subjective_veto = True

        # Detect 2nd consecutive override / repeated same V-code failure override
        repeat_override_violation = False
        override_hist = delib.get("override_history")
        if isinstance(override_hist, list):
            hist_codes = []
            for item in override_hist:
                if isinstance(item, str):
                    hist_codes.append(item)
                elif isinstance(item, dict):
                    vc = item.get("v_code") or item.get("code")
                    if isinstance(vc, str):
                        hist_codes.append(vc)
            if len(hist_codes) > 1 or any(hist_codes.count(vc) >= 2 for vc in set(hist_codes)):
                repeat_override_violation = True

        s4_outcomes = delib.get("stage4_round_outcomes") if isinstance(delib.get("stage4_round_outcomes"), dict) else {}
        synth_by_round: dict[int, dict] = {}
        round_fails: dict[int, set[str]] = {}
        for jkey, job in jobs.items():
            if not isinstance(job, dict):
                continue
            norm_jk = _strip_hybrid_prefix(str(jkey))
            sm = re.fullmatch(r"synthesize/(\d+)", norm_jk)
            if sm and isinstance(job.get("result"), dict) and isinstance(job["result"].get("value"), dict):
                synth_by_round[int(sm.group(1))] = job["result"]["value"]
                continue
            m = re.fullmatch(r"(review|review_substitute)/(\d+)", norm_jk)
            if not m:
                continue
            if job.get("skipped"):
                continue
            rnd = int(m.group(2))
            res = job.get("result")
            if isinstance(res, dict) and isinstance(res.get("value"), dict):
                val = res["value"]
                raw_gb = val.get("gate_b")
                if not isinstance(raw_gb, dict) or not raw_gb:
                    gate_b_complete = False
                    round_fails.setdefault(rnd, set())
                else:
                    rnd_dg = val.get("subjective_downgrade") is True and val.get("verdict") == "pass"
                    rnd_comp, rnd_fails, _, _ = _inspect_gate_b(raw_gb, allow_downgraded_pass=rnd_dg)
                    if not rnd_comp:
                        gate_b_complete = False
                    round_fails.setdefault(rnd, set()).update(rnd_fails)
            else:
                gate_b_complete = False

        for rnd_no, route_hint, _, sval in final_sub_job_results:
            if not isinstance(sval, dict):
                continue
            s_dg = sval.get("subjective_downgrade") is True and sval.get("verdict") == "pass"
            s_comp, s_fails, _, _ = _inspect_gate_b(sval.get("gate_b"), allow_downgraded_pass=s_dg)
            resolved_hint = route_hint
            if resolved_hint is None and rnd_no is not None:
                s_val = synth_by_round.get(rnd_no)
                if isinstance(s_val, dict):
                    rc = s_val.get("chosen_route") or s_val.get("chosen_id")
                    if isinstance(rc, str) and rc.strip():
                        resolved_hint = rc.strip()
            applies_to_chosen = (
                chosen_for_42 in baseline_42
                and (resolved_hint == chosen_for_42 or resolved_hint is None)
            )
            if applies_to_chosen:
                if "gate_b" in sval and not s_comp:
                    gate_b_complete = False
                s_verdict = sval.get("verdict")
                if s_fails and s_verdict == "pass":
                    consistency_ok = False
                if (s_fails or s_verdict in ("block", "revise")) and seal_status == "seal":
                    consistency_ok = False
                if s_fails and seal_status == "limited_pilot":
                    consistency_ok = False
                if phase == "completed" and seal_status == "conditional_seal":
                    if s_fails and not (set(s_fails) <= overridden_set):
                        consistency_ok = False
                    if s_verdict == "block" and not s_fails:
                        consistency_ok = False

        def _is_plain_revise_without_override(r_prev: int) -> bool:
            s_val = synth_by_round.get(r_prev)
            if s_val is None:
                return False
            s_intent = s_val.get("seal_intent")
            s_override = s_val.get("override") is True
            s_ov_codes = s_val.get("override_v_codes")
            has_ov_codes = (
                bool([x for x in s_ov_codes if isinstance(x, str) and x.strip()])
                if isinstance(s_ov_codes, list)
                else bool(s_ov_codes)
            )
            if s_intent == "conditional_seal" or s_override or s_intent != "seal" or has_ov_codes:
                return False
            out_entry = s4_outcomes.get(str(r_prev)) if isinstance(s4_outcomes.get(str(r_prev)), dict) else None
            if out_entry is not None and out_entry.get("action") != "revise":
                return False
            return True

        def _round_override_codes(rnd_no: int) -> set[str]:
            s_val = synth_by_round.get(rnd_no)
            if not isinstance(s_val, dict):
                return set()
            s_ov = s_val.get("override_v_codes")
            if isinstance(s_ov, list):
                return {x for x in s_ov if isinstance(x, str) and x.strip()}
            return set()

        sorted_rounds = sorted(round_fails.items(), key=lambda x: x[0])
        for i in range(1, len(sorted_rounds)):
            r_prev, fails_prev = sorted_rounds[i - 1]
            r_curr, fails_curr = sorted_rounds[i]
            repeated = fails_prev & fails_curr
            if not repeated:
                continue
            if seal_status == "deferred" and not (overridden_set & repeated):
                continue
            if not (seal_status in ("seal", "conditional_seal") or bool(overridden_set & repeated)):
                continue
            if _is_plain_revise_without_override(r_prev):
                continue
            prev_ov = _round_override_codes(r_prev)
            if (
                synth_by_round.get(r_prev) is not None
                and not (repeated & prev_ov)
                and not (repeated & overridden_set)
                and _is_plain_revise_without_override(r_curr)
            ):
                continue
            repeat_override_violation = True

        review_executed_ok = (seal_status == "deferred") or has_executed_review
        ok_42 = (
            review_type_ok
            and review_executed_ok
            and gate_b_complete
            and not subjective_veto
            and override_ok
            and consistency_ok
            and not repeat_override_violation
        )
        add_check(
            "CHK-42-GATE-B",
            "stage4",
            ok_42,
            f"review_type_ok={review_type_ok}, review_executed={has_executed_review}, gate_b_complete={gate_b_complete}, subjective_veto={subjective_veto}, override_ok={override_ok}, consistency_ok={consistency_ok}, repeat_override={repeat_override_violation}, overridden={overridden}, seal_status={seal_status}",
        )

        # CHK-43-RECUSAL-FALLBACK
        raw_recused = delib.get("recused_routes")
        recused_type_ok = raw_recused is None or isinstance(raw_recused, list)
        recused = raw_recused if isinstance(raw_recused, list) else []
        raw_shortlisted = delib.get("shortlist")
        shortlist_type_ok = raw_shortlisted is None or isinstance(raw_shortlisted, list)
        shortlisted = raw_shortlisted if isinstance(raw_shortlisted, list) else (list(s4_matrix.keys()) if isinstance(s4_matrix, dict) else [])
        raw_chosen_id = adr.get("chosen_id") or adr.get("chosen_route")
        chosen_id_type_ok = raw_chosen_id is None or isinstance(raw_chosen_id, str)
        chosen_id = raw_chosen_id if isinstance(raw_chosen_id, str) else None
        baseline_routes = [
            cid for cid in shortlisted
            if isinstance(cid, str) and isinstance(lineage, dict) and isinstance(lineage.get(cid), dict) and lineage[cid].get("derived_from_baseline")
        ]
        if chosen_id and isinstance(lineage, dict) and isinstance(lineage.get(chosen_id), dict) and lineage[chosen_id].get("derived_from_baseline"):
            if chosen_id not in baseline_routes:
                baseline_routes.append(chosen_id)
        recusal_ok = recused_type_ok and shortlist_type_ok and chosen_id_type_ok and all(r in recused for r in baseline_routes)

        has_unverified_v = isinstance(gate_b, dict) and any(
            isinstance(gate_b.get(vc), dict) and gate_b[vc].get("status") == "unverified" for vc in V_CODES
        )

        corrupt_sub_lineage = False

        def _forbidden_sub_members(route_id: str | None) -> set[str]:
            nonlocal corrupt_sub_lineage
            bad: set[str] = set()
            if isinstance(reviewer, str) and reviewer:
                bad.add(reviewer)
            if isinstance(host_driver, str) and host_driver:
                bad.add(host_driver)
            if route_id and isinstance(lineage, dict) and isinstance(lineage.get(route_id), dict):
                rlin = lineage[route_id]
                roots = rlin.get("root_authors")
                if isinstance(roots, list):
                    bad.update(x for x in roots if isinstance(x, str) and x)
                elif roots is not None:
                    corrupt_sub_lineage = True
                for k in ("refactor_author", "premortem_author"):
                    val = rlin.get(k)
                    if isinstance(val, str) and _nonempty(val):
                        bad.add(val)
                    elif val is not None:
                        corrupt_sub_lineage = True
                if rlin.get("derived_from_baseline"):
                    bad.add("claude")
            elif route_id in baseline_routes:
                bad.add("claude")
            return {x for x in bad if x}

        def _resolve_sub_route(rnd_no: int | None, r_hint: str | None) -> str | None:
            if r_hint:
                return r_hint
            if rnd_no is not None:
                s_val = synth_by_round.get(rnd_no)
                if isinstance(s_val, dict):
                    r_chosen = s_val.get("chosen_route") or s_val.get("chosen_id")
                    if isinstance(r_chosen, str) and r_chosen.strip():
                        return r_chosen.strip()
            return chosen_id

        all_sub_entries: list[tuple[str | None, str, dict | None]] = []
        for rnd_no, route_hint, mem, sval in sub_job_results:
            if mem:
                all_sub_entries.append((_resolve_sub_route(rnd_no, route_hint), mem, sval))

        sub_entries: list[tuple[str | None, str, dict | None]] = []
        for rnd_no, route_hint, mem, sval in final_sub_job_results:
            if mem:
                sub_entries.append((_resolve_sub_route(rnd_no, route_hint), mem, sval))
        missing_final_numbered_sub = (
            final_rnd is not None
            and has_numbered_sub_rounds
            and not any(rno == final_rnd for rno, _, _, _ in final_sub_job_results)
        )
        has_executed_sub_job = any(val is not None for _, _, _, val in sub_job_results)
        raw_sub = delib.get("review_substitute")
        if isinstance(raw_sub, dict) and _nonempty(raw_sub.get("member")) and isinstance(raw_sub.get("member"), str):
            r_hint = raw_sub.get("route") if isinstance(raw_sub.get("route"), str) else chosen_id
            has_gb_or_verdict = "gate_b" in raw_sub or "verdict" in raw_sub
            raw_sub_entry = (r_hint, str(raw_sub["member"]), raw_sub if has_gb_or_verdict else None)
            all_sub_entries.append(raw_sub_entry)
            if has_executed_sub_job and not missing_final_numbered_sub and isinstance(raw_sub.get("gate_b"), dict):
                sub_entries.append(raw_sub_entry)
        elif isinstance(raw_sub, str) and raw_sub.strip():
            raw_sub_entry = (chosen_id, raw_sub.strip(), None)
            all_sub_entries.append(raw_sub_entry)

        sub_isolation_ok = all(
            sub_mem not in _forbidden_sub_members(route_id)
            for route_id, sub_mem, _ in all_sub_entries
        ) and not corrupt_sub_lineage

        matching_sub_entries = [
            (route_id, sub_mem, sval)
            for route_id, sub_mem, sval in sub_entries
            if chosen_id is None or route_id == chosen_id or route_id is None
        ]
        executed_sub_entries = [
            (route_id, sub_mem, sval)
            for route_id, sub_mem, sval in matching_sub_entries
            if isinstance(sval, dict) and isinstance(sval.get("gate_b"), dict)
        ]
        sub_ran = bool(executed_sub_entries) and sub_isolation_ok

        sub_verdict_ok = True
        if chosen_id in baseline_routes:
            for _, _, sval in matching_sub_entries:
                if isinstance(sval, dict):
                    s_gb = sval.get("gate_b")
                    s_comp, s_fails, _, _ = _inspect_gate_b(s_gb)
                    s_unverified = not isinstance(s_gb, dict) or any(
                        not isinstance(s_gb.get(vc), dict) or s_gb[vc].get("status") == "unverified"
                        for vc in V_CODES
                    )
                    if s_unverified:
                        has_unverified_v = True
                    s_verdict = sval.get("verdict")
                    if seal_status in ("seal", "conditional_seal"):
                        if not s_comp:
                            sub_verdict_ok = False
                        if (s_fails or s_verdict in ("block", "revise")) and seal_status == "seal":
                            sub_verdict_ok = False
                        if seal_status == "conditional_seal":
                            if s_fails and not (set(s_fails) <= overridden_set):
                                sub_verdict_ok = False
                            if s_verdict == "block" and not s_fails:
                                sub_verdict_ok = False
                    elif seal_status == "limited_pilot" and s_fails:
                        sub_verdict_ok = False

        fallback_ok = True
        if not sub_isolation_ok or not sub_verdict_ok:
            fallback_ok = False
        if seal_status == "limited_pilot":
            stop_loss_val = adr.get("stop_loss_signal") if _nonempty(adr.get("stop_loss_signal")) else adr.get("stop_loss_signals")
            revisit_val = adr.get("revisit_trigger") if _nonempty(adr.get("revisit_trigger")) else adr.get("revisit_triggers")
            fallback_ok = (
                fallback_ok
                and gate == "two_way"
                and adr.get("unreviewed_notice") is True
                and adr.get("v1_v5_passed") is False
                and _nonempty(adr.get("pilot_scope"))
                and _nonempty(stop_loss_val)
                and _nonempty(adr.get("rollback_condition"))
                and _nonempty(adr.get("deviation_rationale"))
                and _nonempty(revisit_val)
            )
        elif seal_status in ("seal", "conditional_seal"):
            if has_unverified_v:
                fallback_ok = False
            elif chosen_id in baseline_routes and not sub_ran:
                fallback_ok = False
        ok_43 = recusal_ok and fallback_ok
        add_check(
            "CHK-43-RECUSAL-FALLBACK",
            "stage4",
            ok_43,
            f"baseline_routes={baseline_routes}, recused={recused}, recused_type_ok={recused_type_ok}, seal_status={seal_status}, sub_entries={[(r, m) for r, m, _ in sub_entries]}, sub_isolation_ok={sub_isolation_ok}, sub_verdict_ok={sub_verdict_ok}, has_unverified_v={has_unverified_v}, fallback_ok={fallback_ok}",
        )

        # CHK-44-GATE-A-ADR
        hc_failed = set(hc.get("failed")) if isinstance(hc, dict) and isinstance(hc.get("failed"), list) and all(isinstance(x, str) for x in hc.get("failed")) else set()
        derived_top1 = None
        top_cids: set[str] = set()
        all_ws_finite = True
        all_dims_finite = True
        if isinstance(s4_matrix, dict):
            all_ws_finite = all(
                isinstance(row, dict) and _is_finite_num(row.get("weighted_score"))
                for row in s4_matrix.values()
            )
            for row in s4_matrix.values():
                if not isinstance(row, dict):
                    all_dims_finite = False
                    break
                dims = row.get("dimensions") or row.get("dims")
                if not isinstance(dims, dict) or not dims:
                    all_dims_finite = False
                    break
                for dinfo in dims.values():
                    if not isinstance(dinfo, dict):
                        all_dims_finite = False
                        break
                    mval = dinfo.get("mean") if "mean" in dinfo else dinfo.get("score")
                    if mval is None:
                        if not _dim_allows_none_mean(dinfo):
                            all_dims_finite = False
                            break
                    elif not _is_finite_num(mval):
                        all_dims_finite = False
                        break
                if not all_dims_finite:
                    break
            active_rows = [
                (str(cid), row) for cid, row in s4_matrix.items()
                if isinstance(row, dict)
                and _is_finite_num(row.get("weighted_score"))
                and not row.get("superseded_by")
                and not row.get("hard_constraint_failed")
                and str(cid) not in hc_failed
            ]
            if not active_rows:
                active_rows = [
                    (str(cid), row) for cid, row in s4_matrix.items()
                    if isinstance(row, dict)
                    and _is_finite_num(row.get("weighted_score"))
                ]
            if active_rows:
                max_ws = max(float(row["weighted_score"]) for _, row in active_rows)
                top_cids = {cid for cid, row in active_rows if abs(float(row["weighted_score"]) - max_ws) <= 1e-9}
                derived_top1 = sorted(top_cids)[0]

        explicit_top1 = adr.get("matrix_top1") or delib.get("matrix_top1") or s4_analysis.get("top1")
        top1 = explicit_top1 or derived_top1
        deviated = bool(chosen_id and ((top1 and chosen_id != top1) or (top_cids and chosen_id not in top_cids)))

        v2_aliases = {v2_id.casefold(), "v2"}
        v2_choice_valid = not (
            isinstance(chosen_id, str)
            and chosen_id.strip().casefold() in v2_aliases
            and (s3_path != "full_refactor" or not v2_accepted)
        )

        weights_ok_44 = bool(_nonempty(weights)) and isinstance(weights, dict) and all(
            _is_finite_num(wv) and float(wv) > 0 for wv in weights.values()
        )
        for w_src in (
            adr.get("weights"),
            adr.get("frozen_weights"),
            delib.get("weights"),
            s4_analysis.get("weights"),
            frozen_obj.get("weights"),
        ):
            if w_src is not None:
                if not isinstance(w_src, dict) or not w_src or not all(_is_finite_num(wv) and float(wv) > 0 for wv in w_src.values()):
                    weights_ok_44 = False
                    break
        if weights_ok_44 and isinstance(s4_matrix, dict):
            for row in s4_matrix.values():
                if isinstance(row, dict) and row.get("weights") is not None:
                    rw = row["weights"]
                    if not isinstance(rw, dict) or not rw or not all(_is_finite_num(wv) and float(wv) > 0 for wv in rw.values()):
                        weights_ok_44 = False
                        break

        rej_alts = adr.get("rejected_alternatives")
        rej_alts_ok = (
            isinstance(rej_alts, list)
            and len(rej_alts) >= 1
            and all(
                isinstance(a, dict)
                and _nonempty(a.get("id") or a.get("name") or a.get("candidate_id") or a.get("title") or a.get("alternative") or a.get("route"))
                and _nonempty(a.get("reason") or a.get("rejection_reason") or a.get("rationale"))
                for a in rej_alts
            )
        )
        ok_44 = (
            all_ws_finite
            and all_dims_finite
            and weights_ok_44
            and v2_choice_valid
            and rej_alts_ok
            and _nonempty(adr.get("weight_sensitivity") or delib.get("weight_sensitivity") or s4_analysis.get("sensitivity"))
            and _nonempty(adr.get("revisit_triggers"))
            and isinstance(adr.get("open_disagreements", delib.get("open_disagreements")), list)
            and bool(chosen_id)
            and (seal_status != "deferred" or _nonempty(adr.get("unblock_conditions")))
            and (seal_status == "deferred" or not deviated or _nonempty(adr.get("deviation_rationale")))
            and (gate != "one_way" or seal_status == "deferred" or _nonempty(adr.get("rollback_plan")))
        )
        add_check(
            "CHK-44-GATE-A-ADR",
            "stage4",
            ok_44,
            f"chosen={chosen_id}, top1={top1}, derived_top1={derived_top1}, deviated={deviated}, v2_choice_valid={v2_choice_valid}, all_ws_finite={all_ws_finite}, all_dims_finite={all_dims_finite}, weights_ok={weights_ok_44}, rej_alts_ok={rej_alts_ok}, seal_status={seal_status}",
        )

    # CHK-45-SHA256
    report_path = run_path / "report.md"
    disc_path = run_path / "discussion.md"
    if not report_path.is_file() or not disc_path.is_file() or state is None:
        add_check("CHK-45-SHA256", "stage4", False, "report.md、discussion.md 或 status.json 缺失/无效")
    else:
        report_bytes = report_path.read_bytes()
        disc_text = disc_path.read_text(encoding="utf-8", errors="replace")
        actual_sha = hashlib.sha256(report_bytes).hexdigest()
        raw_seal = state.get("seal")
        raw_rev = state.get("review")
        seal_valid = isinstance(raw_seal, dict)
        rev_valid = raw_rev is None or isinstance(raw_rev, dict)
        seal_sha = raw_seal.get("sha256") if seal_valid else None
        rev_sha = raw_rev.get("sha256") if isinstance(raw_rev, dict) else None
        state_sha = state.get("report_sha256")

        seal_status_outer = (
            delib.get("seal_status")
            if isinstance(delib, dict) and delib.get("seal_status")
            else ("seal" if isinstance(raw_seal, dict) and raw_seal else None)
        )
        final_rnd = (
            raw_rev.get("round")
            if isinstance(raw_rev, dict) and isinstance(raw_rev.get("round"), int) and not isinstance(raw_rev.get("round"), bool)
            else None
        )
        all_job_rev_results = [
            (_strip_hybrid_prefix(str(jk)), job["result"]["value"])
            for jk, job in jobs.items()
            if isinstance(job, dict)
            and (
                job.get("stage") in ("review", "review_substitute")
                or _strip_hybrid_prefix(str(jk)) == "review"
                or re.fullmatch(r"review/\d+", _strip_hybrid_prefix(str(jk)))
                or _strip_hybrid_prefix(str(jk)).startswith("review_substitute")
            )
            and isinstance(job.get("result"), dict)
            and isinstance(job["result"].get("value"), dict)
        ]
        if final_rnd is not None:
            final_round_revs = [
                v for jk, v in all_job_rev_results
                if jk in (f"review/{final_rnd}", f"review_substitute/{final_rnd}")
                or not re.fullmatch(r"(?:review|review_substitute)/\d+", jk)
            ]
            job_rev_results = final_round_revs if final_round_revs else [v for _, v in all_job_rev_results]
        else:
            job_rev_results = [v for _, v in all_job_rev_results]
        rev_executed_for_sha = (
            not isinstance(delib, dict)
            or seal_status_outer == "deferred"
            or isinstance(raw_rev, dict)
            or bool(job_rev_results)
        )
        if isinstance(delib, dict) and seal_status_outer != "deferred":
            job_shas_ok = all(
                isinstance(v.get("sha256"), str) and v.get("sha256") == actual_sha
                for v in job_rev_results
            )
        else:
            job_shas_ok = all(
                v.get("sha256") == actual_sha
                for v in job_rev_results
                if isinstance(v.get("sha256"), str)
            )
        rev_sha_ok = (rev_sha is None and isinstance(raw_rev, dict) is False) or (rev_sha == actual_sha)
        if isinstance(delib, dict) and seal_status_outer != "deferred" and isinstance(raw_rev, dict) and rev_sha is None:
            rev_sha_ok = False

        sha_match = (
            seal_valid
            and rev_valid
            and rev_executed_for_sha
            and job_shas_ok
            and bool(report_bytes.strip())
            and bool(disc_text.strip())
            and actual_sha == state_sha == seal_sha
            and rev_sha_ok
        )
        add_check(
            "CHK-45-SHA256",
            "stage4",
            sha_match,
            f"actual={actual_sha[:12]}, state={str(state_sha)[:12]}, seal={str(seal_sha)[:12]}, review={str(rev_sha)[:12]}, seal_valid={seal_valid}, rev_valid={rev_valid}, rev_executed={rev_executed_for_sha}",
        )

    failures = [c["id"] for c in checks if not c["passed"]]
    return {
        "run_dir": resolved,
        "mode_detected": mode_detected,
        "phase": phase,
        "overall_pass": len(failures) == 0,
        "metrics": {
            "dispatched_calls": dispatched_calls,
            "budget_limit": budget_limit,
            "elapsed_seconds": elapsed_seconds,
            "wall_clock_limit": wall_clock_limit,
            "stage1_proposals": len(proposals),
            "stage2_reviews": len(s2_reviews),
            "stage3_path": stage3.get("path") or stage3.get("branch"),
            "premortem_failure_chains": pm_chain_count,
        },
        "checks": checks,
        "failures": failures,
    }


# ---------------------------------------------------------------------------
# Opaque-Box Fake-CLI Subprocess & Deterministic Test Harnesses
# ---------------------------------------------------------------------------

_FAKE_CLI_RUNNER = '''#!/usr/bin/env python3
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

MEMBER = sys.argv[1]
SPEC_PATH = Path(sys.argv[2])
ARGS = sys.argv[3:]


def extract_session(member, args):
    if member == "codex" and "resume" in args:
        return args[-2] if args[-1] == "-" else args[-1]
    if member == "deepseek" and "--session-id" in args:
        idx = args.index("--session-id")
        return args[idx + 1]
    if member in ("claude", "qoder") and "--resume" in args:
        idx = args.index("--resume")
        return args[idx + 1]
    return None


def make_session(member, room_cwd):
    uid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{member}:{room_cwd}"))
    return f"session-{uid}" if member == "deepseek" else uid


def _fill_payload_tokens(obj, payload):
    if isinstance(obj, dict):
        return {k: payload.get("sha256") if v == "__PAYLOAD_SHA256__" else _fill_payload_tokens(v, payload) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill_payload_tokens(v, payload) for v in obj]
    return obj


def main():
    prompt = sys.stdin.read()
    last_line = prompt.splitlines()[-1]
    payload = json.loads(last_line)
    spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    stage = payload.get("stage", "")
    attempt = int(payload.get("attempt", 1))
    room_cwd = str(Path.cwd().resolve())
    req_sid = extract_session(MEMBER, ARGS)
    sid = req_sid or make_session(MEMBER, room_cwd)

    # Record invocation count for repair/retry behavior testing
    counter_file = SPEC_PATH.parent / f"calls_{MEMBER}_{stage}_{payload.get('ticket', 'x')}.txt"
    call_idx = int(counter_file.read_text()) + 1 if counter_file.is_file() else 1
    counter_file.write_text(str(call_idx))

    answer = resolve_answer(spec, MEMBER, stage, attempt, call_idx, payload, prompt)
    text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)

    if MEMBER == "codex":
        lines = [
            json.dumps({"type": "thread.started", "thread_id": sid}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}),
            json.dumps({"type": "turn.completed"}),
        ]
        sys.stdout.write("\\n".join(lines) + "\\n")
    elif MEMBER == "deepseek":
        lines = [
            json.dumps({"type": "session", "sessionId": sid}),
            json.dumps({"type": "final", "sessionId": sid, "reason": {"kind": "completed"}, "text": text}),
        ]
        sys.stdout.write("\\n".join(lines) + "\\n")
    else:
        sys.stdout.write(json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": sid,
            "result": text,
        }, ensure_ascii=False))


def _pick_score_override(score_map, member, cid, prop_obj):
    if not isinstance(score_map, dict):
        return None
    for key in (f"{member}:{cid}", cid):
        if key in score_map:
            return score_map[key]
    title = str((prop_obj or {}).get("title") or "")
    mech = str((prop_obj or {}).get("core_mechanism") or (prop_obj or {}).get("mechanism") or "")
    is_base = ("claude" in title.casefold()) or ("基线" in title) or ("baseline" in mech.casefold()) or ("零信任" in title)
    if is_base and "__BASELINE__" in score_map:
        return score_map["__BASELINE__"]
    for key, val in score_map.items():
        if key and key != "__BASELINE__" and (key in title or key in mech):
            return val
    return None


def _full_proposal_from_spec(raw, fallback_tag):
    raw = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    mech = raw.get("core_mechanism") or raw.get("mechanism") or f"mechanism_{fallback_tag}"
    summary = raw.get("summary") or raw.get("proposal") or f"采用 {fallback_tag} 主方案并设置灰度回滚路径。"
    alts = raw.get("alternatives_considered") or raw.get("rejected_alternatives") or [{"name": "旧方案", "rejection_reason": "扩展性与回滚成本过高"}]
    norm_alts = [
        {"name": a.get("name") or a.get("alternative") or "旧方案", "rejection_reason": a.get("rejection_reason") or a.get("reason") or "成本过高"}
        for a in alts if isinstance(a, dict)
    ] or [{"name": "旧方案", "rejection_reason": "成本过高"}]
    return {
        "title": raw.get("title") or f"{fallback_tag} 架构方案",
        "core_mechanism": mech,
        "summary": summary,
        "implementation_plan": raw.get("implementation_plan") or [f"{fallback_tag} 步骤1：灰度切流", f"{fallback_tag} 步骤2：监控回滚"],
        "alternatives_considered": norm_alts,
        "key_assumptions": raw.get("key_assumptions") or raw.get("assumptions") or ["峰值 QPS 可控"],
        "cost_estimate": raw.get("cost_estimate") or raw.get("cost") or "中等改造成本",
        "failure_modes": raw.get("failure_modes") or ["上游超时引发堆积"],
        "exit_path": raw.get("exit_path") or "切回只读副本并回滚流量",
        "evidence_anchors": raw.get("evidence_anchors") or [f"{fallback_tag} 压测基线数据"],
        "applicable_conditions": raw.get("applicable_conditions") or "适合常规多租户场景",
    }


def resolve_answer(spec, member, stage, attempt, call_idx, payload, prompt):
    overrides = spec.get("overrides", [])
    for rule in overrides:
        if rule.get("stage") and rule["stage"] != stage:
            continue
        if rule.get("member") and rule["member"] != member:
            continue
        if rule.get("round") is not None and rule["round"] != payload.get("round"):
            continue
        if rule.get("attempt") is not None and rule["attempt"] != attempt:
            continue
        if rule.get("sleep_seconds"):
            time.sleep(float(rule["sleep_seconds"]))
        if rule.get("exit_code"):
            sys.exit(int(rule["exit_code"]))
        return _fill_payload_tokens(copy.deepcopy(rule["response"]), payload)

    if stage == "plan":
        return {"tasks": spec.get("tasks", [
            {"id": "T1", "role": "架构对比", "deliverable": "评估核心可行性", "depends_on": []},
            {"id": "T2", "role": "成本分析", "deliverable": "测算成本与风险", "depends_on": []},
        ])}
    if stage == "revise_plan":
        return {"action": "keep", "reason": "现有任务拆分已覆盖输入材料。"}
    if stage == "claim":
        tasks = payload.get("tasks", [])
        ids = [t["id"] for t in tasks]
        idx = abs(hash(member)) % max(1, len(ids))
        ordered = ids[idx:] + ids[:idx] if ids else ["T1"]
        return {"choices": ordered, "reason": f"{member} 可基于输入材料独立完成任务。"}
    if stage in ("baseline", "baseline_proposal"):
        spec_base = spec.get("baseline")
        is_delib_base = (stage == "baseline_proposal") or (payload.get("mode") == "hybrid")
        if isinstance(spec_base, dict):
            if "executable_proposal" in spec_base:
                if is_delib_base:
                    prop = _full_proposal_from_spec(spec_base["executable_proposal"], "claude-baseline")
                    return {
                        "assessment": spec_base.get("assessment", "独立基线提出可执行路线"),
                        "checks": spec_base.get("checks", ["核对证据出处与回滚边界"]),
                        "has_executable_route": True,
                        **prop,
                    }
                return {"assessment": spec_base.get("assessment", "独立基线"), "checks": spec_base.get("checks", ["核对边界"])}
            if is_delib_base:
                out = copy.deepcopy(spec_base)
                out.setdefault("has_executable_route", False)
                return out
            return spec_base
        if stage == "baseline_proposal":
            return {"assessment": "输入材料给出清晰边界条件，需核对成本与回滚。", "checks": ["核对证据出处与回滚边界"], "has_executable_route": False}
        return {"assessment": "输入材料给出清晰边界条件，需核对成本与回滚。", "checks": ["核对证据出处与回滚边界"]}
    if stage == "draft":
        tid = (payload.get("task") or {}).get("id", "T1")
        return f"{tid} 初稿（{member}）：依据输入材料，核心结论与限制边界已列出。"
    if stage == "question":
        draft = payload.get("draft", "")
        quote = draft[:10] if len(draft) >= 10 else draft
        return {"verdict": "clear", "quote": quote, "reason": "已核查原文出处与限定范围，未发现实质冲突。", "checked": ["来源边界"]}
    if stage == "reply":
        return {"position": "revise", "basis": "补充输入边界。", "text": "已补充约束条件的修订稿。"}
    if stage == "resolve":
        return {"verdict": "resolved", "reason": "修订稿已解决原疑点。"}
    if stage == "roundtable_nom":
        return spec.get("roundtable_nom", {"missing_points": [], "conflicts": []})
    if stage == "roundtable_debate":
        peer = payload.get("peer_draft", "")
        quote = peer[:8] if len(peer) >= 8 else peer
        return {"position": "revise", "quote": quote, "patch": "双方已对齐冲突边界条件。"}
    if stage == "synthesize":
        is_v2_synth = (
            payload.get("mode") == "deliberate"
            or payload.get("_deliberate_escalated") is True
            or "stage4_analysis" in payload
            or "frozen" in payload
        )
        if not is_v2_synth:
            rnd = payload.get("round", 1)
            return spec.get("synthesize_text", f"# 最终汇总报告（第 {rnd} 轮）\\n\\n已综合所有核验结论与边界条件。\\n")
        props = payload.get("proposals") or {}
        top1 = (payload.get("stage4_analysis") or {}).get("top1") or (next(iter(props)) if props else "P1")
        others = [k for k in props if k != top1] or ["P2"]
        prev_rev = payload.get("previous_review") or {}
        ods = payload.get("open_disagreements") or []
        if prev_rev.get("unverified_reason"):
            if payload.get("gate") == "two_way" and spec.get("allow_unreviewed_two_way_pilot", True):
                return {
                    "chosen_route": top1,
                    "seal_intent": "limited_pilot",
                    "unreviewed_notice": True,
                    "v1_v5_passed": False,
                    "pilot_scope": "仅 5% 内部测试流量",
                    "stop_loss_signals": ["错误率 > 1% 或 p99 > 300ms"],
                    "rollback_condition": "触发止损 2 分钟内自动关闭开关",
                    "deviation_rationale": "替补复核未完成，双向门下采用限量试行验证",
                    "rejected_alternatives": [{"route": others[0], "rejection_reason": "综合得分与当前需求不匹配"}],
                    "open_disagreements": ods,
                    "revisit_triggers": ["试行满 7 天后复议"],
                    "adr_markdown": f"# ADR 限量试行\\n\\n{top1} 未获独立复核，双向门限量试行。\\n",
                }
            return {
                "chosen_route": top1,
                "seal_intent": "deferred",
                "unblock_conditions": ["补齐合格替补作者独立 V1–V5 核验"],
                "rejected_alternatives": [{"route": others[0], "rejection_reason": "暂缓等待独立复核"}],
                "open_disagreements": ods,
                "revisit_triggers": ["替补核验恢复后重评"],
                "adr_markdown": f"# ADR 暂缓决定\\n\\n因未获独立复核，暂缓采纳 {top1}。\\n",
            }
        return {
            "chosen_route": top1,
            "seal_intent": "seal",
            "rejected_alternatives": [{"route": others[0], "rejection_reason": "综合加权分与边界不如首选方案"}],
            "open_disagreements": ods,
            "rollback_plan": "立即切换回只读基线配置并关闭灰度开关",
            "revisit_triggers": ["错误率 > 1% 或同步延迟超阈值"],
            "adr_markdown": f"# 架构决策记录（ADR）\\n\\n选定 {top1}，已核验硬约束、权重敏感性与回滚路径。\\n",
        }
    if stage in ("review", "review_substitute"):
        is_v2_review = (
            stage == "review_substitute"
            or spec.get("deliberate_review")
            or payload.get("mode") in ("deliberate", "hybrid")
            or payload.get("_deliberate_escalated") is True
            or payload.get("gate") in ("one_way", "two_way")
            or "stage4_analysis" in payload
            or "stage4_matrix" in payload
            or "matrix" in payload
            or "adr" in payload
        )
        out = {"verdict": "pass", "sha256": payload["sha256"], "reason": "已对照基线与对话回执逐项核验通过。"}
        if is_v2_review:
            out["gate_b"] = {
                vc: {"status": "pass", "evidence": f"{vc} 核验通过（基于结构化证据）"}
                for vc in ("V1", "V2", "V3", "V4", "V5")
            }
        return out
    if stage == "seal":
        if payload.get("mode") in ("deliberate", "hybrid") or payload.get("_deliberate_escalated") or "seal_type" in payload:
            return {"publish": True, "sha256": payload["sha256"], "seal_type": payload.get("seal_type", "seal")}
        return {"publish": True, "sha256": payload["sha256"]}
    # V2 deliberate stages
    if stage in ("propose", "proposal", "stage1_propose"):
        custom = (spec.get("stage1_proposals") or {}).get(member)
        if isinstance(custom, dict):
            return _full_proposal_from_spec(custom, member)
        return _full_proposal_from_spec({}, member)
    if stage in ("blind_review", "stage2_review", "peer_review"):
        cands = payload.get("proposals") or payload.get("candidates") or {}
        cids = list(payload.get("expected_proposal_ids") or (list(cands.keys()) if isinstance(cands, dict) else []))
        raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or payload.get("scoring_dims") or ["feasibility", "risk", "cost"]
        dims = [d["name"] if isinstance(d, dict) else d for d in raw_dims]
        score_map = spec.get("blind_review_scores") or {}
        s2_defs = spec.get("blind_review_defaults") or {}
        reviews = []
        for cid in cids:
            prop_obj = cands.get(cid, {}) if isinstance(cands, dict) else {}
            cand_ov = _pick_score_override(score_map, member, cid, prop_obj) or {}
            default_score = float(cand_ov.get("score", s2_defs.get("score", 8.0)))
            dim_scores_raw = cand_ov.get("scores") or {d: default_score for d in dims}
            dim_scores = {
                d: {"score": float(dim_scores_raw.get(d, default_score)), "evidence_anchor": f"{cid} {d} 退出路径与假设条件"}
                for d in dims
            }
            ce_val = cand_ov.get("counterexample", s2_defs.get("counterexample", f"{cid} 在极端峰值下需补充熔断阈值"))
            if isinstance(ce_val, str) and ce_val.strip():
                ce_list = [{"detail": ce_val, "evidence_anchor": f"{cid} 边界条件与压测假设", "impact_scope": "ranking"}]
            elif isinstance(ce_val, list):
                ce_list = ce_val
            else:
                ce_list = []
            reviews.append({
                "proposal_id": cid,
                "steelman": f"{cid} 的最强逻辑在于通过清晰边界隔离降低系统耦合。",
                "dim_scores": dim_scores,
                "counterexamples_or_gaps": ce_list,
                "flip_condition": "若实测故障恢复超过 5 分钟则改判。",
                "verdict_note": f"{cid} 核心机制与回滚路径完整且具备核查锚点。",
            })
        return {"reviews": reviews}
    if stage in ("v2_refactor", "stage3_refactor"):
        raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
        dims = [d["name"] if isinstance(d, dict) else d for d in raw_dims]
        sel_ids = [x["id"] for x in (payload.get("selected_disagreements") or []) if isinstance(x, dict) and x.get("id")]
        return {
            "parent_proposal_id": payload.get("top1_id", "P1"),
            "title": "V2 综合自适应熔断方案",
            "core_mechanism": "mechanism_v2_hybrid_circuit_breaker",
            "summary": "综合各稿优点重构为 v2：引入分阶段双写与显式熔断隔离。",
            "implementation_plan": ["按租户分阶段启用双写", "接入自适应熔断器与自动回滚"],
            "alternatives_considered": [{"name": "原 v1 单体切换", "rejection_reason": "风险半径过大"}],
            "key_assumptions": ["跨区网络延迟可控"],
            "cost_estimate": "中等增量改造",
            "failure_modes": ["熔断阈值误触发"],
            "exit_path": "按租户逐批切回",
            "evidence_anchors": ["Stage 2 分歧与回滚基线"],
            "applicable_conditions": "适用于多租户生产迁移",
            "inherited_mechanisms": ["灰度回滚机制"],
            "replaced_mechanisms": ["静态超时替换为自适应熔断"],
            "discarded_mechanisms": ["全量同步切换"],
            "remaining_issues": ["需压测跨区延迟"],
            "addressed_disagreements": sel_ids or ["D1"],
            "changed_dimensions": dims[:1],
        }
    if stage in ("premortem", "stage3_premortem"):
        return {
            "target_proposal_id": payload.get("target_id", "P1"),
            "failure_chains": [
                {"chain": "连接池打满导致请求堆积", "trigger_condition": "连接池耗尽", "severity": "high", "early_signal": "p99 延迟 > 300ms", "stop_loss_action": "立即降级读流量"},
                {"chain": "双写异步漂移引发账目不一致", "trigger_condition": "双写数据漂移", "severity": "critical", "early_signal": "校验差异率 > 0.1%", "stop_loss_action": "暂停写入并回滚"},
                {"chain": "下游慢响应触发级联雪崩", "trigger_condition": "下游雪崩", "severity": "high", "early_signal": "错误率 > 2%", "stop_loss_action": "触发熔断开关"},
            ],
            "overall_risk_summary": "已识别 3 条可验证失败链与对应止损触发器。",
        }
    if stage in ("v2_rereview", "stage3_rereview"):
        changed = list(payload.get("changed_dimensions") or ["risk"])
        unchanged = list(payload.get("unchanged_dimensions") or [])
        return {
            "v2_id": payload.get("v2_id", "V2"),
            "steelman": "v2 通过自适应熔断显著降低了不可逆风险并保持核心架构清晰。",
            "changed_dim_scores": {d: {"score": 8.8, "evidence_anchor": f"v2 在 {d} 替换机制与退出路径"} for d in changed},
            "unchanged_dims": unchanged,
            "counterexamples_or_gaps": [],
            "flip_condition": "若校验延迟超标则下调评分。",
            "verdict_note": "v2 针对关键分歧给出了有效增量重构。",
            "conflict_disclosure": payload.get("conflict_disclosure") or "无额外利益冲突",
        }
    return {"error": f"Unhandled stage: {stage}"}


if __name__ == "__main__":
    main()
'''


class FakeCliSubprocessHarness:
    """Create temp executable fake CLIs + isolate team.RUNS + execute real runtime/team.py worker."""

    def __init__(self, test_case: unittest.TestCase, spec: dict | None = None):
        self.tc = test_case
        self.tmp = tempfile.TemporaryDirectory()
        test_case.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.spec_path = self.root / "scenario_spec.json"
        self.set_spec(spec or {})

        runner_path = self.bin_dir / "_fake_cli_runner.py"
        runner_path.write_text(_FAKE_CLI_RUNNER, encoding="utf-8")

        self.member_config = {}
        for member in ("codex", "claude", "deepseek", "qoder"):
            wrapper = self.bin_dir / f"fake_{member}"
            wrapper.write_text(
                f"#!/bin/sh\nexec {json.dumps(sys.executable)} -B {json.dumps(str(runner_path))} {member} {json.dumps(str(self.spec_path))} \"$@\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR | stat.S_IWUSR)
            self.member_config[member] = {"transport": "cli", "executable": str(wrapper)}

        self.config_path = self.root / "member_config.json"
        self.config_path.write_text(json.dumps(self.member_config, ensure_ascii=False, indent=2), encoding="utf-8")

    def set_spec(self, spec: dict) -> None:
        self.spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")

    def run_worker_subprocess(self, directory: Path) -> subprocess.CompletedProcess:
        runtime_team = Path(directory) / "runtime" / "team.py"
        self.tc.assertTrue(runtime_team.is_file(), f"Missing runtime/team.py in {directory}")
        return subprocess.run(
            [sys.executable, "-B", str(runtime_team), "worker", str(directory)],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=60,
            check=True,
        )

    def fake_resume(self, directory: Path) -> None:
        state = team.read(directory / "status.json")
        if state.get("phase") == "awaiting_host":
            return
        if state.get("phase") in team.TERMINAL:
            team.settle_status(directory, state)
            return
        self.run_worker_subprocess(directory)

    def enter(self, *, detected_initiator: str = "codex") -> ExitStack:
        stack = ExitStack()
        stack.enter_context(patch.object(team, "RUNS", self.runs))
        stack.enter_context(patch.object(team, "register", side_effect=self.run_worker_subprocess))
        stack.enter_context(patch.object(team, "resume", side_effect=self.fake_resume))
        stack.enter_context(patch.object(team, "detect_initiator", return_value=detected_initiator))
        stack.enter_context(patch.object(team, "desktop_deepseek_model", return_value=None))
        stack.enter_context(patch.object(team, "hud", side_effect=AssertionError("HUD must not be called in pure CLI tests")))
        return stack

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                team.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def drive_host_cli(self, run_dir: Path, *, host_handler=None, max_turns: int = 12) -> dict:
        """Drive awaiting_host turns via host-turn + submit-host CLI commands."""
        turns = 0
        state = team.read(run_dir / "status.json")
        while state.get("phase") == "awaiting_host" and turns < max_turns:
            turns += 1
            c_ht, ht_out, ht_err = self.run_cli(["host-turn", run_dir.name])
            self.tc.assertEqual(c_ht, 0, ht_err)
            turn_doc = json.loads(ht_out)
            stage = turn_doc.get("stage", "")
            job_key = turn_doc.get("job", "")
            data = turn_doc.get("data", {})
            reply = host_handler(job_key, stage, turn_doc) if host_handler else None
            if reply is None:
                if stage == "seal":
                    seal_obj = {"publish": True, "sha256": data["sha256"]}
                    if data.get("mode") in ("deliberate", "hybrid") or "seal_type" in data:
                        seal_obj["seal_type"] = data.get("seal_type", "seal")
                    reply = json.dumps(seal_obj, ensure_ascii=False)
                elif stage == "synthesize":
                    if turn_doc.get("expected_format") == "json" or data.get("mode") in ("deliberate", "hybrid") or "stage4_analysis" in data or "frozen" in data:
                        props = data.get("proposals") or {}
                        top1 = (data.get("stage4_analysis") or {}).get("top1") or (next(iter(props)) if props else "P1")
                        others = [k for k in props if k != top1] or ["P2"]
                        reply = json.dumps({
                            "chosen_route": top1,
                            "seal_intent": "seal",
                            "rejected_alternatives": [{"route": others[0], "rejection_reason": "综合加权分不如首选"}],
                            "open_disagreements": data.get("open_disagreements") or [],
                            "rollback_plan": "立即切换回只读基线",
                            "revisit_triggers": ["p99 > 300ms"],
                            "adr_markdown": f"# 前台宿主 ADR 决策\n\n已冻结权重并综合各方证据选定 {top1} 签发 ADR。\n",
                        }, ensure_ascii=False)
                    else:
                        reply = "# 前台宿主 ADR 决策\n\n已冻结权重并综合各方证据签发 ADR。\n"
                elif stage == "select_disagreements" or "disagree" in stage:
                    cands = data.get("candidate_disagreements") or []
                    picked = [c["id"] for c in cands[:2] if isinstance(c, dict) and c.get("id")]
                    reply = json.dumps({"selected_ids": picked, "rationale": "聚焦关键分歧"}, ensure_ascii=False)
                elif stage == "freeze_issue":
                    raw_dims = data.get("scoring_dims") or ["feasibility", "risk", "cost"]
                    dims_list = [
                        {"name": d["name"], "description": d.get("description", "")} if isinstance(d, dict) else {"name": str(d), "description": ""}
                        for d in raw_dims
                    ]
                    dim_names = [d["name"] for d in dims_list]
                    weights = data.get("weights") or {n: round(1.0 / len(dim_names), 6) for n in dim_names}
                    reply = json.dumps({
                        "decision_question": data.get("topic") or "核心架构决策",
                        "current_baseline_context": "已提供完整基线与约束",
                        "hard_constraints": data.get("hard_constraints") or ["零数据丢失"],
                        "scoring_dims": dims_list,
                        "weights": weights,
                        "gate": data.get("gate") or "one_way",
                        "revisit_triggers": data.get("revisit_triggers") or ["p99 > 300ms"],
                    }, ensure_ascii=False)
                elif stage in ("freeze", "plan", "criteria"):
                    reply = json.dumps({
                        "scoring_dims": ["feasibility", "risk", "cost"],
                        "weights": {"feasibility": 0.4, "risk": 0.4, "cost": 0.2},
                        "hard_constraints": ["零数据丢失"],
                        "revisit_triggers": ["p99 > 300ms"],
                        "tasks": [{"id": "T1", "role": "主分析", "deliverable": "完成核验", "depends_on": []}],
                    }, ensure_ascii=False)
                else:
                    reply = json.dumps({"action": "keep", "reason": "继续"}, ensure_ascii=False)
            c_sub, _, sub_err = self.run_cli(["submit-host", run_dir.name, "--text", reply])
            self.tc.assertEqual(c_sub, 0, sub_err)
            state = team.read(run_dir / "status.json")
        return state


def build_synthetic_v2_run(
    run_dir: Path,
    *,
    mode: str = "deliberate",
    gate: str = "one_way",
    dispatched_calls: int = 12,
    elapsed_seconds: float = 180.0,
    missing_steelman: bool = False,
    subjective_veto: bool = False,
    unverified_one_way_adopt: bool = False,
    sha_mismatch: bool = False,
    missing_premortem_one_way: bool = False,
    self_review: bool = False,
    author_leak: bool = False,
    limited_pilot: bool = False,
    drop_pilot_field: str | None = None,
) -> Path:
    """Create a complete synthetic V2 run directory on disk for evaluator verification."""
    run_dir.mkdir(parents=True, exist_ok=True)
    report_text = "# 架构决策记录（ADR）\n\n最终选择：P2（或 v2）。\n"
    report_sha = hashlib.sha256(report_text.encode("utf-8")).hexdigest()
    recorded_sha = ("0" * 64) if sha_mismatch else report_sha

    t0 = datetime.fromisoformat("2026-11-27T10:00:00+08:00")
    t1 = datetime.fromtimestamp(t0.timestamp() + elapsed_seconds, tz=t0.tzinfo)
    events = []
    for i in range(1, dispatched_calls + 1):
        events.append({
            "seq": i,
            "time": t0.isoformat(timespec="milliseconds"),
            "type": "dispatched",
            "job": f"job/{i}",
            "member": ["codex", "deepseek", "qoder", "claude"][(i - 1) % 4],
            "attempt": 1,
            "transport": "cli",
        })
    events.append({
        "seq": dispatched_calls + 1,
        "time": t1.isoformat(timespec="milliseconds"),
        "type": "completed",
        "report_sha256": recorded_sha,
    })

    anonymization = {"P1": "codex", "P2": "deepseek", "P3": "qoder", "P4": "claude"}
    lineage = {
        "P1": {"root_authors": ["codex"], "derived_from_baseline": False},
        "P2": {"root_authors": ["deepseek"], "derived_from_baseline": False},
        "P3": {"root_authors": ["qoder"], "derived_from_baseline": False},
        "P4": {"root_authors": ["claude"], "derived_from_baseline": True},
        "v2": {
            "root_authors": ["codex", "qoder"],
            "derived_from": "P1",
            "refactor_author": "qoder",
            "premortem_author": "deepseek",
            "rereview_author": "claude",
            "derived_from_baseline": False,
        },
    }
    proposals = {
        "codex": {
            "proposal": "codex 分层灰度切流方案：按租户逐步切换流量并保留只读旁路。",
            "mechanism": "mech_canary_routing",
            "rejected_alternatives": [{"name": "codex 淘汰备选", "reason": "运维成本过高"}],
            "exit_path": "回滚至旧版本",
        },
        "deepseek": {
            "proposal": "deepseek 双写异步校验方案：通过消息队列同步并核对数据一致性。",
            "mechanism": "mech_dual_write_async",
            "rejected_alternatives": [{"name": "deepseek 淘汰备选", "reason": "延迟不可控"}],
            "exit_path": "关闭双写开关",
        },
        "qoder": {
            "proposal": "qoder 离线批处理迁移方案：分窗口离线导入并做全量校验。",
            "mechanism": "mech_offline_batch",
            "rejected_alternatives": [{"name": "qoder 淘汰备选", "reason": "窗口过长"}],
            "exit_path": "切回原只读库",
        },
    }

    s2_reviews = []
    reviewers = ("codex", "deepseek", "qoder", "claude")
    for r in reviewers:
        for cid in ("P1", "P2", "P3", "P4"):
            if not self_review and anonymization[cid] == r:
                continue
            row = {
                "reviewer": r,
                "candidate_id": cid,
                "scores": {"feasibility": 8.0, "risk": 7.5},
                "steelman": "" if (missing_steelman and r == "claude" and cid == "P1") else f"{cid} 的核心优势是可观测性强。",
                "evidence_anchors": [f"{cid} 退出路径与假设"],
                "flip_condition": "若实测延迟 > 200ms 则改判",
                "counterexample": f"{cid} 峰值场景需补充熔断阈值",
            }
            s2_reviews.append(row)
        if self_review:
            break

    p4_score = 8.3 if (unverified_one_way_adopt or limited_pilot) else 7.2
    s2_matrix = {
        "P1": {"weighted_score": 8.1, "rater_count": 3, "missing_raters": [], "dimensions": {"feasibility": {"mean": 8.2, "dispersion": 0.4}, "risk": {"mean": 8.0, "dispersion": 0.9, "high_dispersion": True}}},
        "P2": {"weighted_score": 7.6, "rater_count": 3, "missing_raters": [], "dimensions": {"feasibility": {"mean": 7.5, "dispersion": 0.3}, "risk": {"mean": 7.7, "dispersion": 0.4}}},
        "P3": {"weighted_score": 7.4, "rater_count": 3, "missing_raters": [], "dimensions": {"feasibility": {"mean": 7.4, "dispersion": 0.2}, "risk": {"mean": 7.4, "dispersion": 0.3}}},
        "P4": {"weighted_score": p4_score, "rater_count": 3, "missing_raters": [], "dimensions": {"feasibility": {"mean": p4_score, "dispersion": 0.2}}},
    }
    s4_matrix = dict(s2_matrix)
    s4_matrix["v2"] = {
        "weighted_score": 8.7,
        "rater_count": 1,
        "missing_raters": ["codex", "qoder"],
        "dimensions": {
            "feasibility": {"mean": 8.2, "inherited_from": "P1"},
            "risk": {"mean": 9.2, "source": "v2_rereview"},
        },
    }
    s4_matrix["P1"]["superseded_by"] = "v2"

    open_disagreements = [{
        "claim": "P1 风险维度存在评分分化",
        "positions": {"claude": "缺少熔断阈值", "qoder": "现有降级足够"},
        "missing_evidence": "压测故障恢复耗时",
        "affected_decision": "是否触发 v2 重构",
        "revisit_trigger": "压测 RTO > 5 分钟",
    }]

    pm_chains = [] if missing_premortem_one_way else [
        {"trigger": "连接池耗尽", "severity": "high", "early_signal": "p99 > 300ms", "stop_loss": "切回只读"},
        {"trigger": "主从延迟激增", "severity": "critical", "early_signal": "lag > 5s", "stop_loss": "暂停切换"},
        {"trigger": "回滚脚本失效", "severity": "high", "early_signal": "checksum 不匹配", "stop_loss": "冻结发布"},
    ]
    stage3 = {
        "path": "skip" if missing_premortem_one_way else "full_refactor",
        "v2_accepted": not missing_premortem_one_way,
        "similarity": 0.55,
        "selected_disagreements": ["P1 风险维度存在评分分化"],
        "lineage": lineage["v2"],
        "v2": {
            "inherited_mechanisms": ["灰度流量切分"],
            "replaced_mechanisms": ["静态超时 -> 动态熔断"],
            "discarded_mechanisms": ["一次性切库"],
            "remaining_issues": ["监控告警阈值待压测"],
        },
        "premortem": {"failure_chains": pm_chains},
    }

    gate_b = {
        "V1": {"status": "fail" if subjective_veto else ("unverified" if (unverified_one_way_adopt or limited_pilot) else "pass"), "evidence": "该方案分低，得分不如 P1" if subjective_veto else "核心结论均锚定压测材料"},
        "V2": {"status": "pass", "evidence": "全部必填字段实质完整"},
        "V3": {"status": "pass", "evidence": "open_disagreements 已登记且有归属"},
        "V4": {"status": "pass", "evidence": "各备选淘汰理由具体可核"},
        "V5": {"status": "pass", "evidence": "单向门重评触发器可观察"},
    }

    chosen_id = "P4" if (unverified_one_way_adopt or limited_pilot) else "v2"
    seal_status = "limited_pilot" if limited_pilot else "seal"
    adr = {
        "chosen_id": chosen_id,
        "matrix_top1": "v2",
        "deviation_rationale": "采用限量试行路径验证基线" if chosen_id != "v2" else None,
        "rejected_alternatives": [{"id": "P2", "reason": "成本高且无渐进回滚"}, {"id": "P3", "reason": "延迟不可控"}],
        "weights": {"feasibility": 0.5, "risk": 0.5},
        "weight_sensitivity": "权重 +/-10% 下首选排序保持稳定",
        "hard_constraints_check": {"passed": ["v2", "P1", "P4"], "failed": []},
        "revisit_triggers": ["p99 延迟 > 300ms 持续 5 分钟"],
        "open_disagreements": open_disagreements,
        "rollback_plan": "立即切回原主库并关闭双写开关",
    }
    if limited_pilot:
        adr.update({
            "unreviewed_notice": True,
            "v1_v5_passed": False,
            "pilot_scope": "仅 5% 内部测试流量",
            "stop_loss_signal": "错误率 > 1% 或 p99 > 300ms",
            "rollback_condition": "任意止损信号触发 2 分钟内自动关闭开关",
            "deviation_rationale": "替补复核超时，采用可逆双向门限量试行验证",
            "revisit_trigger": "试行满 7 天或样本达 1000 次后复议",
        })
        if drop_pilot_field:
            adr.pop(drop_pilot_field, None)

    jobs = {
        "propose/codex": {"stage": "propose", "pending": {"topic": "T"}, "result": {"member": "codex", "value": proposals["codex"]}},
        "propose/deepseek": {"stage": "propose", "pending": {"topic": "T"}, "result": {"member": "deepseek", "value": proposals["deepseek"]}},
        "propose/qoder": {"stage": "propose", "pending": {"topic": "T"}, "result": {"member": "qoder", "value": proposals["qoder"]}},
        "blind_review/claude": {
            "stage": "blind_review",
            "pending": {"candidates": [{"id": "P1", **({"author": "codex"} if author_leak else {})}]},
            "result": {"member": "claude", "value": {"evaluations": [r for r in s2_reviews if r["reviewer"] == "claude"]}},
        },
        "review/1": {"stage": "review", "result": {"member": "claude", "value": {"verdict": "pass", "sha256": recorded_sha, "reason": "核验通过", "gate_b": gate_b}}},
    }

    status = {
        "phase": "completed",
        "jobs": jobs,
        "events": events,
        "request_sha256": "reqsha",
        "report_sha256": recorded_sha,
        "review": {"member": "claude", "round": 1, "verdict": "pass", "sha256": recorded_sha, "gate_b": gate_b},
        "seal": {"member": "antigravity", "session": "host:antigravity", "sha256": recorded_sha},
        "deliberate": {
            "mode": mode,
            "gate": gate,
            "budget": {"calls_used": dispatched_calls, "calls_limit": 14, "wall_clock_limit": 720.0},
            "anonymization": anonymization,
            "lineage": lineage,
            "proposals": proposals,
            "stage2_reviews": s2_reviews,
            "stage2_matrix": s2_matrix,
            "stage4_matrix": s4_matrix,
            "open_disagreements": open_disagreements,
            "selected_disagreements": stage3["selected_disagreements"],
            "stage3": stage3,
            "hard_constraints_check": adr["hard_constraints_check"],
            "weight_sensitivity": adr["weight_sensitivity"],
            "missing_evidence": [],
            "gate_a": {"passed": True},
            "gate_b": gate_b,
            "overridden_v_codes": [],
            "recused_routes": ["P4"] if (unverified_one_way_adopt or limited_pilot) else [],
            "shortlist": ["v2", "P4"] if (unverified_one_way_adopt or limited_pilot) else ["v2", "P2"],
            "matrix_top1": "v2",
            "seal_status": seal_status,
            "adr": adr,
        },
    }
    req = {
        "topic": "核心决策研讨",
        "members": ["antigravity", "codex", "claude", "deepseek", "qoder"],
        "initiator": "antigravity",
        "reviewer": "claude",
        "host_initiator": True,
        "mode": mode,
        "gate": gate,
    }
    (run_dir / "request.json").write_text(json.dumps(req, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    (run_dir / "report.md").write_text(report_text, encoding="utf-8")
    (run_dir / "discussion.md").write_text("## 研讨纪要\n\n完整四阶段过程记录。\n", encoding="utf-8")
    return run_dir


# ---------------------------------------------------------------------------
# Tier 1: Baseline Split Compatibility & V2 Core Features
# ---------------------------------------------------------------------------

class TestTier1SplitCompatibility(unittest.TestCase):
    """Unconditional baseline regression tests using real runtime/team.py worker subprocess."""

    def test_split_default_cli_subprocess_worker_e2e(self):
        harness = FakeCliSubprocessHarness(self)
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--topic", "端到端兼容测试", "--members", "codex,claude,deepseek,qoder",
                "--initiator", "codex", "--reviewer", "claude", "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            self.assertTrue((run_dir / "runtime" / "team.py").is_file())
            self.assertTrue((run_dir / "runtime" / "team_engine.py").is_file())

            code_rep, rep_out, _ = harness.run_cli(["report", run_dir.name])
            self.assertEqual(code_rep, 0)
            self.assertIn("最终汇总报告", rep_out)

            code_tr, tr_out, _ = harness.run_cli(["trace", run_dir.name])
            self.assertEqual(code_tr, 0)
            self.assertIn("一、任务拆解与认领", tr_out)
            self.assertIn("独立复核与签收", tr_out)

            state = team.read(run_dir / "status.json")
            self.assertEqual(state["phase"], "completed")
            actual_sha = hashlib.sha256((run_dir / "report.md").read_bytes()).hexdigest()
            self.assertEqual(actual_sha, state["report_sha256"])
            self.assertEqual(actual_sha, state["seal"]["sha256"])
            self.assertEqual(actual_sha, state["review"]["sha256"])

    def test_split_preserves_timeout_180_default(self):
        harness = FakeCliSubprocessHarness(self)
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--topic", "默认超时兼容", "--initiator", "codex",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            req = team.read(run_dir / "request.json")
            self.assertEqual(req["timeout_seconds"], 180)
            self.assertIn(req.get("mode", "split"), ("split", None))

    def test_split_host_initiator_with_plan_file_and_submit_host(self):
        harness = FakeCliSubprocessHarness(self)
        plan_file = harness.root / "plan.json"
        plan_file.write_text(json.dumps({
            "tasks": [{"id": "T1", "role": "方案分析", "deliverable": "完成可行性核验", "depends_on": []}]
        }, ensure_ascii=False), encoding="utf-8")
        # Remove antigravity from member_config (auto transport=host)
        with harness.enter(detected_initiator="antigravity"):
            code, out, err = harness.run_cli([
                "start", "--topic", "前台宿主 split 兼容", "--plan-file", str(plan_file),
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            state = team.read(run_dir / "status.json")
            self.assertEqual(state["phase"], "awaiting_host")
            self.assertEqual(state["awaiting"]["stage"], "synthesize")

            synth_text = "# 宿主最终汇总\n\n已核验 T1 全部结论。\n"
            c2, _, err2 = harness.run_cli(["submit-host", run_dir.name, "--text", synth_text])
            self.assertEqual(c2, 0, err2)
            state2 = team.read(run_dir / "status.json")
            self.assertEqual(state2["phase"], "awaiting_host")
            self.assertEqual(state2["awaiting"]["stage"], "seal")

            sha = hashlib.sha256((synth_text.strip() + "\n").encode("utf-8")).hexdigest()
            c3, _, err3 = harness.run_cli(["submit-host", run_dir.name, "--text", json.dumps({"publish": True, "sha256": sha})])
            self.assertEqual(c3, 0, err3)
            final_state = team.read(run_dir / "status.json")
            self.assertEqual(final_state["phase"], "completed")
            disc = (run_dir / "discussion.md").read_text(encoding="utf-8")
            self.assertIn("foreground-host", disc)

    def test_split_roundtable_conflict_and_debate_e2e(self):
        harness = FakeCliSubprocessHarness(self, spec={
            "roundtable_nom": {
                "missing_points": ["缺少回滚耗时"],
                "conflicts": [{"id": "C1", "task_a": "T1", "task_b": "T2", "summary": "方案边界与成本假设存在冲突"}],
            }
        })
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--topic", "圆桌冲突兼容测试", "--initiator", "codex",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            state = team.read(run_dir / "status.json")
            self.assertEqual(state["phase"], "completed")
            self.assertTrue(state.get("roundtable", {}).get("debates"))
            disc = (run_dir / "discussion.md").read_text(encoding="utf-8")
            self.assertIn("五、跨稿圆桌核对与双边交锋", disc)

    def test_split_cli_validation_rejects_invalid_arguments(self):
        harness = FakeCliSubprocessHarness(self)
        with harness.enter(detected_initiator="codex"):
            for bad_argv in (
                ["start", "--topic", "   "],
                ["start", "--topic", "x", "--timeout", "2"],
                ["start", "--topic", "x", "--members", "codex,unknown"],
                ["start", "--topic", "x", "--initiator", "codex", "--reviewer", "codex"],
                ["status", "../bad-id"],
            ):
                code, _, _ = harness.run_cli(bad_argv)
                self.assertNotEqual(code, 0, f"Expected failure for {bad_argv}")


def run_scripted_deliberate(
    test_case: unittest.TestCase,
    config: dict,
    *,
    responder=None,
    host_responder=None,
    max_host_turns: int = 10,
) -> tuple[Path, dict, list[tuple[str, str, dict, int]]]:
    """Run team_engine.run_team (+ host turns if host_initiator) with an opaque-box responder."""
    tmp = tempfile.TemporaryDirectory()
    test_case.addCleanup(tmp.cleanup)
    d = Path(tmp.name)
    cfg = json.loads(json.dumps(config))
    team_engine.validate(cfg)
    (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    calls_log: list[tuple[str, str, dict, int]] = []

    def default_responder(member, stage, payload, attempt):
        if stage in ("baseline", "baseline_proposal"):
            if stage == "baseline_proposal":
                return {"assessment": "独立基线核验边界与成本", "checks": ["核对证据锚点", "核对回滚触发条件"], "has_executable_route": False}
            return {"assessment": "独立基线核验边界与成本", "checks": ["核对证据锚点", "核对回滚触发条件"]}
        if stage in ("propose", "proposal", "stage1_propose"):
            return {
                "title": f"{member} 方案",
                "core_mechanism": f"mech_{member}",
                "summary": f"{member} 完整候选方案：采用分级灰度与明确回滚窗口。",
                "implementation_plan": [f"{member} 步骤1：灰度切流", f"{member} 步骤2：回滚校验"],
                "alternatives_considered": [{"name": f"{member} 备选", "rejection_reason": "运维复杂度与回滚窗口不可控"}],
                "key_assumptions": ["峰值可控"],
                "cost_estimate": "中等",
                "failure_modes": ["上游超时"],
                "exit_path": "切回只读副本",
                "evidence_anchors": [f"{member} 压测基线"],
                "applicable_conditions": "适用常规流量",
            }
        if stage in ("blind_review", "stage2_review", "peer_review"):
            cands = payload.get("proposals") or payload.get("candidates") or {}
            cids = list(payload.get("expected_proposal_ids") or (list(cands.keys()) if isinstance(cands, dict) else []))
            raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or payload.get("scoring_dims") or cfg.get("scoring_dims") or ["feasibility", "risk", "cost"]
            dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
            return {
                "reviews": [
                    {
                        "proposal_id": cid,
                        "steelman": f"{cid} 的核心优势在于清晰的边界与可观察回滚路径。",
                        "dim_scores": {dim: {"score": 8.0, "evidence_anchor": f"{cid} {dim} 退出路径与关键假设"} for dim in dims},
                        "counterexamples_or_gaps": [{"detail": f"{cid} 高并发下需补充背压控制", "evidence_anchor": f"{cid} 峰值场景", "impact_scope": "ranking"}],
                        "flip_condition": "若实测恢复时间 > 5 分钟则下调评分",
                        "verdict_note": f"{cid} 论证逻辑自洽且具备可核验锚点。",
                    }
                    for cid in cids
                ]
            }
        if "refactor" in stage:
            raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or cfg.get("scoring_dims") or ["feasibility", "risk", "cost"]
            dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
            sel_ids = [x["id"] for x in (payload.get("selected_disagreements") or []) if isinstance(x, dict) and x.get("id")]
            return {
                "parent_proposal_id": payload.get("top1_id", "P1"),
                "title": "V2 背压隔离重构方案",
                "core_mechanism": "mech_v2_backpressure",
                "summary": "综合各方优势的 v2 重构方案：引入背压隔离与动态熔断。",
                "implementation_plan": ["启用租户背压隔离", "接入自适应熔断降级"],
                "alternatives_considered": [{"name": "原静态方案", "rejection_reason": "抗抖动能力不足"}],
                "key_assumptions": ["跨区延迟可控"],
                "cost_estimate": "中等增量成本",
                "failure_modes": ["熔断阈值误触"],
                "exit_path": "逐租户关闭开关并回滚",
                "evidence_anchors": ["Stage 2 分歧与压测边界"],
                "applicable_conditions": "适用多租户高并发",
                "inherited_mechanisms": ["分级灰度"],
                "replaced_mechanisms": ["固定超时替换为动态熔断"],
                "discarded_mechanisms": ["全量一次性切换"],
                "remaining_issues": ["跨区延迟待压测"],
                "addressed_disagreements": sel_ids or ["D1"],
                "changed_dimensions": dims[:1],
            }
        if "premortem" in stage:
            return {
                "target_proposal_id": payload.get("target_id", "P1"),
                "failure_chains": [
                    {"chain": "连接池打满引发雪崩", "trigger_condition": "连接池打满", "severity": "high", "early_signal": "p99 > 300ms", "stop_loss_action": "降级非核心请求"},
                    {"chain": "双写漂移造成校验差异", "trigger_condition": "双写漂移", "severity": "critical", "early_signal": "差异率 > 0.1%", "stop_loss_action": "暂停双写并回切"},
                    {"chain": "级联超时放大错误面", "trigger_condition": "级联超时", "severity": "high", "early_signal": "错误率 > 2%", "stop_loss_action": "触发熔断器"},
                ],
                "overall_risk_summary": "已列明 3 条高风险失败链与可观察止损动作。",
            }
        if "rereview" in stage:
            changed = list(payload.get("changed_dimensions") or ["risk"])
            unchanged = list(payload.get("unchanged_dimensions") or [])
            return {
                "v2_id": payload.get("v2_id", "V2"),
                "steelman": "v2 动态熔断明显收敛了不可逆风险并保持原核心可行性。",
                "changed_dim_scores": {dim: {"score": 8.8, "evidence_anchor": f"v2 {dim} 替换机制与退出路径"} for dim in changed},
                "unchanged_dims": unchanged,
                "counterexamples_or_gaps": [],
                "flip_condition": "若校验耗时超标则回退",
                "verdict_note": "v2 增量复评通过，边界清晰。",
                "conflict_disclosure": payload.get("conflict_disclosure") or "无额外利益冲突",
            }
        if stage in ("review", "review_substitute"):
            return {
                "verdict": "pass",
                "sha256": payload["sha256"],
                "reason": "已对照基线与四阶段记录核验通过。",
                "gate_b": {vc: {"status": "pass", "evidence": f"{vc} 证据已核验"} for vc in V_CODES},
            }
        if stage == "synthesize":
            is_v2_synth = (
                payload.get("mode") == "deliberate"
                or payload.get("_deliberate_escalated") is True
                or "stage4_analysis" in payload
                or "frozen" in payload
            )
            if not is_v2_synth:
                return "# 最终 ADR 决策报告\n\n已整合矩阵排序、淘汰理由、回滚预案与重评触发器。\n"
            props = payload.get("proposals") or {}
            top1 = (payload.get("stage4_analysis") or {}).get("top1") or (next(iter(props)) if props else "P1")
            others = [k for k in props if k != top1] or ["P2"]
            prev_rev = payload.get("previous_review") or {}
            ods = payload.get("open_disagreements") or []
            if prev_rev.get("unverified_reason"):
                if payload.get("gate") == "two_way" and cfg.get("allow_unreviewed_two_way_pilot", True):
                    return {
                        "chosen_route": top1,
                        "seal_intent": "limited_pilot",
                        "unreviewed_notice": True,
                        "v1_v5_passed": False,
                        "pilot_scope": "仅 5% 内部灰度流量",
                        "stop_loss_signals": ["错误率 > 1% 或 p99 > 300ms"],
                        "rollback_condition": "2 分钟内关闭特性开关",
                        "deviation_rationale": "替补复核未完成，采用可逆双向门限量试行验证",
                        "rejected_alternatives": [{"route": others[0], "rejection_reason": "综合得分不如首选"}],
                        "open_disagreements": ods,
                        "revisit_triggers": ["试行满 7 天后复议"],
                        "adr_markdown": f"# ADR 限量试行\n\n{top1} 未获独立复核，双向门限量试行。\n",
                    }
                return {
                    "chosen_route": top1,
                    "seal_intent": "deferred",
                    "unblock_conditions": ["补齐合格替补作者独立 V1–V5 核验"],
                    "rejected_alternatives": [{"route": others[0], "rejection_reason": "暂缓等待独立核验"}],
                    "open_disagreements": ods,
                    "revisit_triggers": ["替补复核恢复后重评"],
                    "adr_markdown": f"# ADR 暂缓决定\n\n因未获独立复核，暂缓采纳 {top1}。\n",
                }
            return {
                "chosen_route": top1,
                "seal_intent": "seal",
                "rejected_alternatives": [{"route": others[0], "rejection_reason": "综合加权分不如首选"}],
                "open_disagreements": ods,
                "rollback_plan": "立即切回旧版本并关闭开关",
                "revisit_triggers": ["错误率 > 1%"],
                "adr_markdown": f"# 最终 ADR 决策报告\n\n已选定 {top1} 并整合矩阵排序、淘汰理由、回滚预案与重评触发器。\n",
            }
        if stage == "seal":
            if payload.get("mode") in ("deliberate", "hybrid") or payload.get("_deliberate_escalated") or "seal_type" in payload:
                return {"publish": True, "sha256": payload["sha256"], "seal_type": payload.get("seal_type", "seal")}
            return {"publish": True, "sha256": payload["sha256"]}
        if stage == "plan":
            return {"tasks": [{"id": "T1", "role": "方案分析", "deliverable": "完成可行性核验", "depends_on": []}, {"id": "T2", "role": "成本对比", "deliverable": "评估成本与风险", "depends_on": []}]}
        if stage == "revise_plan":
            return {"action": "keep", "reason": "保持原拆分"}
        if stage == "claim":
            return {"choices": [t["id"] for t in payload.get("tasks", [])] or ["T1"], "reason": "胜任"}
        if stage == "draft":
            return f"{(payload.get('task') or {}).get('id', 'T1')} 初稿（{member}）：结论已基于输入给出。"
        if stage == "question":
            return {"verdict": "clear", "quote": payload.get("draft", "")[:6], "reason": "一致"}
        if stage == "roundtable_nom":
            return {"missing_points": [], "conflicts": []}
        return {"ok": True}

    def fake_call(member, prompt, *, directory, timeout, session, member_config):
        payload = json.loads(prompt.splitlines()[-1])
        stage = payload.get("stage", "")
        attempt = int(payload.get("attempt", 1))
        calls_log.append((member, stage, payload, timeout))
        ans = (responder(member, stage, payload, attempt) if responder else None)
        if isinstance(ans, BaseException):
            raise ans
        if ans is None:
            ans = default_responder(member, stage, payload, attempt)
        return {
            "text": ans if isinstance(ans, str) else json.dumps(ans, ensure_ascii=False),
            "session": session or f"{member}-sess-1",
            "transport": "test",
        }

    def default_host_reply(job_key, stage, turn_doc):
        data = turn_doc.get("data", {})
        if stage == "seal":
            seal_obj = {"publish": True, "sha256": data["sha256"]}
            if data.get("mode") in ("deliberate", "hybrid") or "seal_type" in data:
                seal_obj["seal_type"] = data.get("seal_type", "seal")
            return json.dumps(seal_obj, ensure_ascii=False)
        if stage == "synthesize":
            if turn_doc.get("expected_format") == "json" or data.get("mode") in ("deliberate", "hybrid") or "stage4_analysis" in data or "frozen" in data:
                props = data.get("proposals") or {}
                top1 = (data.get("stage4_analysis") or {}).get("top1") or (next(iter(props)) if props else "P1")
                others = [k for k in props if k != top1] or ["P2"]
                prev_rev = data.get("previous_review") or {}
                ods = data.get("open_disagreements") or []
                if prev_rev.get("unverified_reason"):
                    if data.get("gate") == "two_way" and cfg.get("allow_unreviewed_two_way_pilot", True):
                        return json.dumps({
                            "chosen_route": top1,
                            "seal_intent": "limited_pilot",
                            "unreviewed_notice": True,
                            "v1_v5_passed": False,
                            "pilot_scope": "仅 5% 内部测试流量",
                            "stop_loss_signals": ["错误率 > 1%"],
                            "rollback_condition": "2 分钟内关闭开关",
                            "deviation_rationale": "替补未完成复核，双向门限量试行",
                            "rejected_alternatives": [{"route": others[0], "rejection_reason": "非首选"}],
                            "open_disagreements": ods,
                            "revisit_triggers": ["7 天后复议"],
                            "adr_markdown": f"# 前台宿主 ADR 限量试行\n\n{top1} 限量试行。\n",
                        }, ensure_ascii=False)
                    return json.dumps({
                        "chosen_route": top1,
                        "seal_intent": "deferred",
                        "unblock_conditions": ["补齐替补核验"],
                        "rejected_alternatives": [{"route": others[0], "rejection_reason": "暂缓"}],
                        "open_disagreements": ods,
                        "revisit_triggers": ["替补就绪后重评"],
                        "adr_markdown": f"# 前台宿主 ADR 暂缓\n\n暂缓 {top1}。\n",
                    }, ensure_ascii=False)
                return json.dumps({
                    "chosen_route": top1,
                    "seal_intent": "seal",
                    "rejected_alternatives": [{"route": others[0], "rejection_reason": "综合加权分不如首选"}],
                    "open_disagreements": ods,
                    "rollback_plan": "立即切换回只读基线",
                    "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": f"# 前台宿主 ADR 决策\n\n已冻结权重并综合各方证据选定 {top1} 签发 ADR。\n",
                }, ensure_ascii=False)
            return "# 前台宿主 ADR 决策\n\n已冻结权重并综合各方证据签发 ADR。\n"
        if stage == "select_disagreements" or "disagree" in stage:
            cands = data.get("candidate_disagreements") or []
            picked = [c["id"] for c in cands[:2] if isinstance(c, dict) and c.get("id")]
            return json.dumps({"selected_ids": picked, "rationale": "聚焦关键分歧"}, ensure_ascii=False)
        if stage == "freeze_issue":
            raw_dims = cfg.get("scoring_dims") or ["feasibility", "risk", "cost"]
            dims_list = [
                {"name": dim["name"], "description": dim.get("description", "")} if isinstance(dim, dict) else {"name": str(dim), "description": ""}
                for dim in raw_dims
            ]
            dim_names = [d["name"] for d in dims_list]
            return json.dumps({
                "decision_question": cfg.get("topic") or "核心决策问题",
                "current_baseline_context": cfg.get("input") or "已提供完整基线上下文",
                "hard_constraints": cfg.get("hard_constraints") or ["零数据丢失"],
                "scoring_dims": dims_list,
                "weights": cfg.get("weights") or {n: round(1.0 / len(dim_names), 6) for n in dim_names},
                "gate": cfg.get("gate") or "one_way",
                "revisit_triggers": cfg.get("revisit_triggers") or ["p99 > 300ms"],
            }, ensure_ascii=False)
        if stage in ("freeze", "plan", "criteria"):
            raw_dims = cfg.get("scoring_dims") or ["feasibility", "risk", "cost"]
            dim_names = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
            return json.dumps({
                "scoring_dims": dim_names,
                "weights": cfg.get("weights", {"feasibility": 0.4, "risk": 0.4, "cost": 0.2}),
                "hard_constraints": cfg.get("hard_constraints", ["零数据丢失"]),
                "revisit_triggers": cfg.get("revisit_triggers", ["p99 > 300ms"]),
                "tasks": [{"id": "T1", "role": "主分析", "deliverable": "完成核验", "depends_on": []}],
            }, ensure_ascii=False)
        return json.dumps({"action": "keep", "reason": "继续"}, ensure_ascii=False)

    with patch.object(team_engine, "call", side_effect=fake_call):
        state = team_engine.run_team(d)
        turns = 0
        while state.get("phase") == "awaiting_host" and turns < max_host_turns:
            turns += 1
            turn_doc = json.loads((d / "host-turn.json").read_text(encoding="utf-8"))
            job_key = turn_doc["job"]
            stage = turn_doc["stage"]
            raw = host_responder(job_key, stage, turn_doc) if host_responder else None
            if raw is None:
                raw = default_host_reply(job_key, stage, turn_doc)
            state = team_engine.submit_host_turn(d, raw)
            if state.get("phase") == "running":
                state = team_engine.run_team(d)
    if state.get("phase") in team.TERMINAL:
        team.materialize_terminal(d, state)
    return d, state, calls_log


@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier1DeliberateMode(unittest.TestCase):
    """T1.2: Deliberate mode opaque-box tests (CLI & host_initiator)."""

    def test_deliberate_cli_mode_one_way_e2e(self):
        harness = FakeCliSubprocessHarness(self)
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--mode", "deliberate", "--gate", "one_way",
                "--topic", "核心架构单向门决策", "--initiator", "codex", "--reviewer", "claude",
                "--members", "codex,deepseek,qoder,claude",
                "--scoring-dims", "feasibility,risk,cost",
                "--weights", "0.4,0.4,0.2",
                "--hard-constraints", "零数据丢失",
                "--revisit-triggers", "p99 > 300ms",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            self.assertTrue((run_dir / "runtime" / "team_deliberate.py").is_file())
            report = evaluate_v2_run(run_dir)
            self.assertTrue(report["overall_pass"], json.dumps(report, ensure_ascii=False, indent=2))

    def test_deliberate_host_initiator_antigravity_e2e(self):
        cfg = {
            "topic": "Antigravity 前台主持决策研讨",
            "mode": "deliberate",
            "gate": "one_way",
            "host_initiator": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
            "scoring_dims": ["feasibility", "risk", "cost"],
            "weights": {"feasibility": 0.4, "risk": 0.4, "cost": 0.2},
            "hard_constraints": ["零数据丢失"],
            "revisit_triggers": ["p99 > 300ms"],
        }
        d, state, calls = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual(state["deliberate"]["mode"], "deliberate")
        self.assertEqual(state["deliberate"]["gate"], "one_way")
        self.assertTrue(evaluate_v2_run(d)["overall_pass"])

    def test_deliberate_role_separation_and_claude_stage2_participation(self):
        cfg = {
            "topic": "角色隔离与 claude 盲评校验",
            "mode": "deliberate",
            "gate": "two_way",
            "host_initiator": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
        }
        d, state, calls = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        for member, stage, _, _ in calls:
            self.assertNotEqual(member, "antigravity", f"Driver antigravity should not receive background stage {stage}")
        s2_reviewers = {m for m, st, _, _ in calls if st in ("blind_review", "stage2_review", "peer_review")}
        self.assertIn("claude", s2_reviewers)

    def test_deliberate_stage1_anonymization_p1_to_p4(self):
        cfg = {
            "topic": "匿名封存 P1..P4 校验",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        d, state, calls = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        delib = state["deliberate"]
        anon = delib["anonymization"]
        self.assertGreaterEqual(len([k for k in anon if re.fullmatch(r"P[1-9]\d*", k)]), 3)
        self.assertIn("lineage", delib)
        for member, stage, payload, _ in calls:
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("candidates") or payload.get("proposals") or []
                cand_list = list(cands.values()) if isinstance(cands, dict) else cands
                for cand in cand_list:
                    if isinstance(cand, dict):
                        self.assertFalse(cand.get("author"))
                        self.assertFalse(cand.get("session"))

    def test_deliberate_default_timeout_120_and_cli_flags(self):
        harness = FakeCliSubprocessHarness(self)
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--mode", "deliberate", "--gate", "two_way",
                "--topic", "默认超时对齐 120s", "--initiator", "codex",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            req = team.read(run_dir / "request.json")
            self.assertEqual(req["timeout_seconds"], 120)
            self.assertLessEqual(req.get("budget_calls", 14), 14)
            self.assertLessEqual(req.get("wall_clock_seconds", 720), 720)


@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier1HybridMode(unittest.TestCase):
    """T1.3: Hybrid mode local sub-topic escalation."""

    def test_hybrid_no_conflict_stays_in_split(self):
        harness = FakeCliSubprocessHarness(self)
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--mode", "hybrid", "--gate", "two_way",
                "--topic", "无冲突 hybrid 保持 split", "--initiator", "codex",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            state = team.read(run_dir / "status.json")
            self.assertEqual(state["phase"], "completed")
            self.assertIn("draft/T1", state["jobs"])
            self.assertIn("review/1", state["jobs"])
            self.assertIn("seal", state["jobs"])
            self.assertFalse(any(
                j.get("stage") in ("propose", "proposal", "stage1_propose", "blind_review", "stage2_review")
                for j in state["jobs"].values() if isinstance(j, dict)
            ), "No deliberate escalation stages should run when hybrid has no subtopic or conflict")

    def test_hybrid_subtopic_escalation_triggers_local_deliberate(self):
        cfg = {
            "topic": "局部子议题 T2 路线冲突升级",
            "mode": "hybrid",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "hybrid_subtopics": ["T2"],
        }
        d, state, calls = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        delib = state["deliberate"]
        self.assertEqual(delib["mode"], "hybrid")
        self.assertTrue(delib.get("escalated"))
        self.assertEqual(delib.get("subtopic"), "T2")
        self.assertGreaterEqual(len(delib.get("proposals") or {}), 2)
        self.assertTrue(delib.get("adr"))
        self.assertTrue(
            any(st in ("propose", "proposal", "stage1_propose") for _, st, _, _ in calls)
            or any(
                str(src).startswith("split_draft/")
                for lin in (delib.get("lineage") or {}).values()
                for src in (lin.get("merged_sources") or [])
            ),
            "Expected either Stage 1 proposals or budget-preserving split_draft escalation",
        )

    def test_hybrid_preserves_non_escalated_split_deliverables(self):
        cfg = {
            "topic": "非升级任务 T1 保持原交付",
            "mode": "hybrid",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "hybrid_subtopics": ["T2"],
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed")
        self.assertIn("draft/T1", state["jobs"])

    def test_hybrid_merges_escalated_adr_into_final_synthesis_and_seal(self):
        cfg = {
            "topic": "升级 ADR 汇入终稿并 SHA-256 签收",
            "mode": "hybrid",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "hybrid_subtopics": ["T2"],
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed")
        actual_sha = hashlib.sha256((d / "report.md").read_bytes()).hexdigest()
        self.assertEqual(actual_sha, state["report_sha256"])
        self.assertEqual(actual_sha, state["seal"]["sha256"])

    def test_hybrid_shared_14_call_and_720s_budget(self):
        cfg = {
            "topic": "混合模式共享 14 次预算",
            "mode": "hybrid",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "hybrid_subtopics": ["T2"],
            "budget_calls": 14,
            "wall_clock_seconds": 720,
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        events = _read_events_safe(d, state)
        dispatched = sum(1 for e in events if e.get("type") == "dispatched" and e.get("transport") != "host")
        self.assertLessEqual(dispatched, 14)


@unittest.skipUnless(_has_m1(), "M1 (R2 JSON repair & visibility fix) not yet implemented")
class TestTier1R2RepairAndVisibility(unittest.TestCase):
    """T1.4: R2 fixed-seat targeted JSON repair and review visibility fix."""

    def test_r2_review_missing_finding_plural_findings_repairs_without_technical_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cfg = {
                "topic": "R2 终审修复测试",
                "input": "样本共有十二条记录。",
                "members": ["codex", "deepseek", "qoder", "claude"],
                "initiator": "codex",
                "reviewer": "claude",
                "timeout_seconds": 60,
                "max_attempts": 2,
            }
            (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            repair_prompts = []
            review_attempt_seen = {"n": 0}

            def fake_call(member, prompt, *, directory, timeout, session, member_config):
                payload = json.loads(prompt.splitlines()[-1])
                stage = payload["stage"]
                if stage == "plan":
                    ans = {"tasks": [{"id": "T1", "role": "核查", "deliverable": "核对样本", "depends_on": []}]}
                elif stage == "baseline":
                    ans = {"assessment": "十二条样本已明确。", "checks": ["核对覆盖范围"]}
                elif stage == "claim":
                    ans = {"choices": ["T1"], "reason": "胜任"}
                elif stage == "draft":
                    ans = "样本共十二条，覆盖范围待说明。"
                elif stage == "question":
                    ans = {"verdict": "clear", "quote": "样本共十二条", "reason": "一致", "checked": ["数量"]}
                elif stage == "synthesize":
                    ans = f"终稿第{payload['round']}轮：十二条样本。\n"
                elif stage == "seal":
                    ans = {"publish": True, "sha256": payload["sha256"]}
                elif stage == "review":
                    review_attempt_seen["n"] += 1
                    if payload["round"] == 1 and review_attempt_seen["n"] == 1:
                        # 1) Missing BOTH finding and findings on revise -> triggers SchemaError + targeted format repair!
                        ans = {
                            "verdict": "revise",
                            "sha256": payload["sha256"],
                            "reason": "终稿缺少样本范围说明",
                        }
                    elif payload["round"] == 1 and review_attempt_seen["n"] == 2:
                        # 2) Repair prompt arrives on same session with missing_keys=['finding']; reply with plural 'findings' (normalized safely!)
                        repair_prompts.append(prompt)
                        ans = {
                            "verdict": "revise",
                            "sha256": payload["sha256"],
                            "reason": "终稿缺少样本范围说明",
                            "findings": [{"issue": "缺范围", "quote": "十二条样本", "change": "补充范围"}],
                        }
                    else:
                        ans = {"verdict": "pass", "sha256": payload["sha256"], "reason": "已补充说明"}
                else:
                    ans = {"action": "keep", "reason": "保持"}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session or f"{member}-sess", "transport": "test"}

            with patch.object(team_engine, "call", side_effect=fake_call):
                state = team_engine.run_team(d)
            self.assertEqual(state["phase"], "completed", state.get("reason"))
            self.assertEqual(len(repair_prompts), 1)
            self.assertIn("missing_keys", repair_prompts[0])
            self.assertIn("finding", repair_prompts[0])

    def test_r2_repair_preserves_transport_max_attempts_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cfg = {
                "topic": "修复不消耗传输重试次数",
                "input": "材料",
                "members": ["codex", "deepseek", "claude"],
                "initiator": "codex",
                "reviewer": "claude",
                "max_attempts": 2,
            }
            (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            counts = {"baseline": 0}

            def fake_call(member, prompt, *, directory, timeout, session, member_config):
                payload = json.loads(prompt.splitlines()[-1])
                stage = payload["stage"]
                if stage == "baseline":
                    counts["baseline"] += 1
                    if counts["baseline"] == 1:
                        return {"text": "{bad-json", "session": "claude-1", "transport": "test"}
                    if counts["baseline"] == 2:
                        return {"text": json.dumps({"assessment": "ok", "checks": ["c1"]}), "session": "claude-1", "transport": "test"}
                if stage == "plan":
                    ans = {"tasks": [{"id": "T1", "role": "r", "deliverable": "d", "depends_on": []}]}
                elif stage == "claim":
                    ans = {"choices": ["T1"], "reason": "ok"}
                elif stage == "draft":
                    ans = "材料正文"
                elif stage == "question":
                    ans = {"verdict": "clear", "quote": "材料正文", "reason": "ok"}
                elif stage == "synthesize":
                    ans = "终稿正文\n"
                elif stage == "review":
                    ans = {"verdict": "pass", "sha256": payload["sha256"], "reason": "ok"}
                elif stage == "seal":
                    ans = {"publish": True, "sha256": payload["sha256"]}
                else:
                    ans = {}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session or f"{member}-1", "transport": "test"}

            with patch.object(team_engine, "call", side_effect=fake_call):
                state = team_engine.run_team(d)
            self.assertEqual(state["phase"], "completed", state.get("reason"))

    def test_r2_claim_plan_feedback_nested_dict_or_list_repairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cfg = {"topic": "claim plan_feedback 修复", "input": "x", "members": ["codex", "deepseek", "claude"], "initiator": "codex", "reviewer": "claude", "max_attempts": 2}
            (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            claim_calls = {"n": 0}

            def fake_call(member, prompt, *, directory, timeout, session, member_config):
                payload = json.loads(prompt.splitlines()[-1])
                st = payload["stage"]
                if st == "plan":
                    ans = {"tasks": [{"id": "T1", "role": "r", "deliverable": "d", "depends_on": []}]}
                elif st == "claim":
                    claim_calls["n"] += 1
                    if claim_calls["n"] == 1:
                        ans = {"choices": ["T1"], "reason": "ok", "plan_feedback": {"affected_tasks": ["T1"], "issue": "缺依赖"}}
                    else:
                        ans = {"choices": ["T1"], "reason": "ok", "plan_feedback": "T1 缺依赖"}
                elif st == "revise_plan":
                    ans = {"action": "keep", "reason": "保持"}
                elif st == "baseline":
                    ans = {"assessment": "ok", "checks": ["c1"]}
                elif st == "draft":
                    ans = "材料正文"
                elif st == "question":
                    ans = {"verdict": "clear", "quote": "材料正文", "reason": "ok"}
                elif st == "synthesize":
                    ans = "终稿正文\n"
                elif st == "review":
                    ans = {"verdict": "pass", "sha256": payload["sha256"], "reason": "ok"}
                elif st == "seal":
                    ans = {"publish": True, "sha256": payload["sha256"]}
                else:
                    ans = {}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session or f"{member}-1", "transport": "test"}

            with patch.object(team_engine, "call", side_effect=fake_call):
                state = team_engine.run_team(d)
            self.assertEqual(state["phase"], "completed", state.get("reason"))

    def test_r2_baseline_and_seal_missing_key_repair_and_second_failure_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cfg = {"topic": "二次格式失败阻断", "input": "x", "members": ["codex", "deepseek", "claude"], "initiator": "codex", "reviewer": "claude", "max_attempts": 2}
            (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

            def bad_baseline(member, prompt, *, directory, timeout, session, member_config):
                payload = json.loads(prompt.splitlines()[-1])
                if payload["stage"] == "baseline":
                    return {"text": json.dumps({"assessment": "missing checks"}), "session": "c1", "transport": "test"}
                return {"text": json.dumps({"tasks": [{"id": "T1", "role": "r", "deliverable": "d", "depends_on": []}]}), "session": "x1", "transport": "test"}

            with patch.object(team_engine, "call", side_effect=bad_baseline):
                state = team_engine.run_team(d)
            self.assertEqual(state["phase"], "blocked")
            self.assertEqual(state.get("block_category"), "technical")

    def test_review_payload_receives_roundtable_and_plan_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cfg = {"topic": "review 可见性修复", "input": "数据说明", "members": ["codex", "deepseek", "qoder", "claude"], "initiator": "codex", "reviewer": "claude"}
            (d / "request.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            review_payloads = []
            fb_sent = {"done": False}

            def fake_call(member, prompt, *, directory, timeout, session, member_config):
                payload = json.loads(prompt.splitlines()[-1])
                st = payload["stage"]
                if st == "plan":
                    ans = {"tasks": [{"id": "T1", "role": "A", "deliverable": "D1", "depends_on": []}, {"id": "T2", "role": "B", "deliverable": "D2", "depends_on": []}]}
                elif st == "claim":
                    fb = "建议明确 T2 口径" if not fb_sent["done"] else None
                    fb_sent["done"] = True
                    ans = {"choices": ["T1", "T2"], "reason": "ok", "plan_feedback": fb}
                elif st == "revise_plan":
                    ans = {"action": "keep", "reason": "已说明"}
                elif st == "baseline":
                    ans = {"assessment": "ok", "checks": ["c1"]}
                elif st == "draft":
                    ans = f"初稿 {payload['task']['id']} 正文内容"
                elif st == "question":
                    ans = {"verdict": "clear", "quote": payload["draft"][:6], "reason": "ok"}
                elif st == "roundtable_nom":
                    ans = {"missing_points": ["遗漏点M1"], "conflicts": []}
                elif st == "synthesize":
                    ans = "终稿正文\n"
                elif st == "review":
                    review_payloads.append(payload)
                    ans = {"verdict": "pass", "sha256": payload["sha256"], "reason": "已见圆桌与修订"}
                elif st == "seal":
                    ans = {"publish": True, "sha256": payload["sha256"]}
                else:
                    ans = {}
                return {"text": json.dumps(ans, ensure_ascii=False), "session": session or f"{member}-1", "transport": "test"}

            with patch.object(team_engine, "call", side_effect=fake_call):
                state = team_engine.run_team(d)
            self.assertEqual(state["phase"], "completed", state.get("reason"))
            self.assertTrue(review_payloads)
            rp = review_payloads[0]
            self.assertIn("roundtable", rp)
            self.assertIn("revise_plan", rp)


@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier1StagesAndContracts(unittest.TestCase):
    """T1.5: 4-stage protocol, Steelman/evidence/flip gates & ADR signing."""

    def test_stage1_requires_rejected_alternative_and_exit_path(self):
        td = _load_deliberate()
        with self.assertRaises((ValueError, team_engine.SchemaError)):
            td.accept_deliberate("proposal", json.dumps({"title": "单方案", "core_mechanism": "m", "summary": "单方案无备选"}), {"stage": "proposal"})

    def test_stage2_steelman_evidence_flip_enforced_including_clear(self):
        td = _load_deliberate()
        bad_clear = {"reviews": [{"proposal_id": "P1", "dim_scores": {"feasibility": {"score": 8, "evidence_anchor": "锚点"}}, "verdict_note": "clear"}]}
        with self.assertRaises((ValueError, team_engine.SchemaError)):
            td.accept_deliberate("blind_review", json.dumps(bad_clear), {"stage": "blind_review", "expected_proposal_ids": ["P1"], "frozen": {"scoring_dims": [{"name": "feasibility"}]}})

    def test_stage2_dispersion_and_host_disagreement_cap(self):
        td = _load_deliberate()
        with self.assertRaises((ValueError, team_engine.SchemaError)):
            td.accept_deliberate(
                "select_disagreements",
                json.dumps({"selected_ids": ["D1", "D2", "D3"], "rationale": "全选"}),
                {"stage": "select_disagreements", "candidate_disagreements": [{"id": "D1"}, {"id": "D2"}, {"id": "D3"}]},
            )

    def test_stage3_full_refactor_outputs_lineage_and_premortem_3_chains(self):
        td = _load_deliberate()
        bad_pm = {"failure_chains": [{"chain": "c1", "trigger_condition": "t1", "severity": "high", "early_signal": "s1", "stop_loss_action": "a1"}]}
        with self.assertRaises((ValueError, team_engine.SchemaError)):
            td.accept_deliberate("premortem", json.dumps(bad_pm), {"stage": "premortem"})

    def test_stage4_adr_sha256_seal_and_v2_discussion_rendering(self):
        cfg = {
            "topic": "四阶段完整 ADR 签收与纪要生成",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        report = evaluate_v2_run(d)
        self.assertTrue(report["overall_pass"], report["failures"])


# ---------------------------------------------------------------------------
# Tier 2: Boundary & Corner Cases (Gaps 1-4, Budget & Wall-Clock)
# ---------------------------------------------------------------------------

@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier2BudgetAndWallClock(unittest.TestCase):
    """T2.1: 14-call cap and 720s wall-clock clamping."""

    def test_call_budget_exhausted_at_14_skips_v2_rereview(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cfg = {"topic": "14次调用上限", "mode": "deliberate", "gate": "two_way", "members": ["codex", "deepseek", "qoder", "claude"], "initiator": "codex", "reviewer": "claude", "budget_calls": 14}
            team_engine.validate(cfg)
            t = team_engine.Team(d, cfg, {"phase": "running", "jobs": {}, "events": [], "request_sha256": "x"})
            for _ in range(14):
                t.record_background_call()
            self.assertEqual(t.remaining_call_budget(), 0)
            with self.assertRaises(team_engine.BudgetExhausted):
                t.submit("baseline", "baseline", ["claude"], {}, fixed=True)

        # Full deliberate run where Stage 1/2 retries leave insufficient budget for optional v2_rereview
        cfg_run = {
            "topic": "14次上限耗尽跳过可选 v2_rereview",
            "mode": "deliberate",
            "gate": "two_way",
            "host_initiator": True,
            "allow_unreviewed_two_way_pilot": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
            "budget_calls": 14,
            "max_attempts": 2,
        }
        seen_invalid = set()

        def retry_exhaust_responder(member, stage, payload, attempt):
            if stage in ("blind_review", "stage2_review", "peer_review") and attempt == 1 and member not in seen_invalid:
                seen_invalid.add(member)
                return "{invalid-json-triggers-repair"
            return None

        d, state, calls = run_scripted_deliberate(self, cfg_run, responder=retry_exhaust_responder)
        events = _read_events_safe(d, state)
        dispatched = sum(1 for e in events if e.get("type") == "dispatched" and e.get("transport") != "host")
        self.assertLessEqual(dispatched, 14)
        self.assertFalse(any("rereview" in st for _, st, _, _ in calls), "Optional v2_rereview should be skipped when 14-call budget is tight")
        delib = state.get("deliberate", {})
        self.assertTrue((delib.get("stage4_analysis") or {}).get("missing_evidence") or delib.get("missing_evidence"), "Skipped v2_rereview must record missing_evidence")

    def test_foreground_host_turns_excluded_from_14_call_budget(self):
        cfg = {
            "topic": "前台宿主轮次不计入 14 次预算",
            "mode": "deliberate",
            "gate": "one_way",
            "host_initiator": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
        }
        d, state, calls = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed")
        events = _read_events_safe(d, state)
        dispatched = sum(1 for e in events if e.get("type") == "dispatched" and e.get("transport") != "host")
        self.assertEqual(dispatched, len(calls))
        self.assertLessEqual(dispatched, 14)

    def test_wall_clock_clamps_per_call_timeout_to_remaining_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cfg = {"topic": "墙钟截断", "mode": "deliberate", "gate": "one_way", "members": ["codex", "deepseek", "qoder", "claude"], "initiator": "codex", "reviewer": "claude", "timeout_seconds": 120, "wall_clock_seconds": 720}
            team_engine.validate(cfg)
            t = team_engine.Team(
                d, cfg,
                {
                    "phase": "running",
                    "jobs": {},
                    "events": [],
                    "request_sha256": "x",
                    "budget": {
                        "active_started_at": team_engine.time.time() - 690,
                        "accumulated_active_seconds": 0.0,
                        "total_calls": 0,
                        "repair_calls": 0,
                        "budget_calls": 14,
                        "wall_clock_seconds": 720,
                    },
                },
            )
            rem = t.remaining_wall_clock()
            self.assertLessEqual(rem, 31.0)
            self.assertGreater(rem, 25.0)
            captured = []

            def spy_call(member, prompt, *, directory, timeout, session, member_config):
                captured.append(timeout)
                return {"text": json.dumps({"assessment": "ok", "checks": ["c1"]}), "session": "c1", "transport": "test"}

            with patch.object(team_engine, "call", side_effect=spy_call):
                t.submit("baseline", "baseline", ["claude"], {}, fixed=True)
                import time as _t
                import threading as _th
                expected_names = {f"team-{tok}" for tok in t.local_tokens}
                deadline = _t.time() + 5.0
                while _t.time() < deadline:
                    if captured and t.local_tokens and all((d / "receipts" / f"{tok}.json").is_file() for tok in t.local_tokens):
                        break
                    _t.sleep(0.01)
                for th in list(_th.enumerate()):
                    if th.name in expected_names:
                        th.join(timeout=2.0)
            self.assertTrue(captured, "Expected submit() to invoke team_engine.call")
            self.assertTrue(t.local_tokens)
            self.assertTrue(all((d / "receipts" / f"{tok}.json").is_file() for tok in t.local_tokens))
            self.assertGreater(captured[0], 0.0)
            self.assertLessEqual(captured[0], 31.0)

    def test_wall_clock_expired_prevents_one_way_formal_seal(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cfg = {"topic": "墙钟耗尽单向门禁采纳", "mode": "deliberate", "gate": "one_way", "members": ["codex", "deepseek", "qoder", "claude"], "initiator": "codex", "reviewer": "claude", "wall_clock_seconds": 720}
            team_engine.validate(cfg)
            t = team_engine.Team(
                d, cfg,
                {
                    "phase": "running",
                    "jobs": {},
                    "events": [],
                    "request_sha256": "x",
                    "budget": {
                        "active_started_at": team_engine.time.time() - 725,
                        "accumulated_active_seconds": 0.0,
                        "total_calls": 0,
                        "repair_calls": 0,
                        "budget_calls": 14,
                        "wall_clock_seconds": 720,
                    },
                },
            )
            self.assertLessEqual(t.remaining_wall_clock(), 0.0)
            with self.assertRaises(team_engine.BudgetExhausted):
                t.submit("baseline", "baseline", ["claude"], {}, fixed=True)

        # Full deliberate one_way run where wall-clock expires before Stage 4 completion
        base_now = team_engine.time.time()
        clock = {"now": base_now}
        cfg_run = {
            "topic": "墙钟耗尽禁止单向门正式采纳",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "wall_clock_seconds": 10,
            "timeout_seconds": 5,
        }

        def advance_clock_responder(member, stage, payload, attempt):
            if stage in ("blind_review", "stage2_review", "peer_review"):
                clock["now"] += 15.0
            return None

        with patch.object(team_engine.time, "time", side_effect=lambda: clock["now"]):
            _, state, calls = run_scripted_deliberate(self, cfg_run, responder=advance_clock_responder)
        self.assertTrue(any(st == "blind_review" for _, st, _, _ in calls), "Expected run to reach Stage 2 blind_review before clock expiry")
        self.assertEqual(state["phase"], "blocked")
        seal_status = state.get("deliberate", {}).get("seal_status")
        self.assertNotIn(seal_status, ("seal", "conditional_seal"))

    def test_invalid_budget_calls_or_wall_clock_rejected(self):
        for bad in ({"budget_calls": 101}, {"budget_calls": 0}, {"wall_clock_seconds": 7201}, {"wall_clock_seconds": -5}):
            cfg = {"topic": "非法预算", "mode": "deliberate", "gate": "one_way", "members": ["codex", "deepseek", "qoder", "claude"], "initiator": "codex", "reviewer": "claude", **bad}
            with self.assertRaises(ValueError):
                team_engine.validate(cfg)


@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier2Gap1UnequalMatrixAndV2Discard(unittest.TestCase):
    """T2.2: Gap 1 unequal-rater weighted matrix & v2 similarity >= 0.90 discard."""

    def test_v2_high_similarity_ge_090_discards_v2_and_skips_rereview(self):
        base_prop = "采用双写迁移方案，按租户灰度切流并在异常时切回旧库，保留只读影子校验与熔断阈值。"
        cfg = {
            "topic": "v2 相似度过高被舍弃",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }

        def near_dup_responder(member, stage, payload, attempt):
            if stage in ("propose", "proposal", "stage1_propose"):
                if member == "deepseek":
                    prop = base_prop
                elif member == "codex":
                    prop = "全量离线批处理导入方案，分窗口停机切换并保留人工校验。"
                else:
                    prop = "基于事件溯源的异步最终一致架构，通过死信重放保障恢复。"
                return {
                    "title": f"{member} 方案",
                    "core_mechanism": f"mech_{member}",
                    "summary": prop,
                    "implementation_plan": [f"{member} 步骤1：{prop[:20]}", f"{member} 步骤2：回滚切换"],
                    "alternatives_considered": [{"name": "旧方案", "rejection_reason": "成本高"}],
                    "key_assumptions": ["可控"],
                    "cost_estimate": "低",
                    "failure_modes": ["超时"],
                    "exit_path": "切回旧库",
                    "evidence_anchors": [f"{member} 压测记录"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("proposals") or {}
                cids = list(payload.get("expected_proposal_ids") or list(cands.keys()))
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
                dims = [d["name"] if isinstance(d, dict) else d for d in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 的核心机制在当前边界下可操作且可观测。",
                            "dim_scores": {
                                d: {
                                    "score": (8.8 if "deepseek" in str((cands.get(cid) or {}).get("title", "")) else (7.0 if member == "claude" else 8.2)),
                                    "evidence_anchor": f"{cid} {d} 退出路径",
                                }
                                for d in dims
                            },
                            "counterexamples_or_gaps": [{"detail": f"{cid} 高峰时需补充熔断阈值，影响可逆性与风险边界", "evidence_anchor": f"{cid} 峰值测试", "impact_scope": "ranking"}],
                            "flip_condition": "若延迟超标超过阈值则改判",
                            "verdict_note": f"{cid} 边界清晰但需关注高并发熔断。",
                        }
                        for cid in cids
                    ]
                }
            if "refactor" in stage:
                parent_id = payload.get("top1_id", "P1")
                parent_prop = copy.deepcopy(payload.get("top1_proposal") or {})
                parent_prop.pop("proposal_id", None)
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
                dims = [d["name"] if isinstance(d, dict) else d for d in raw_dims]
                parent_prop.update({
                    "parent_proposal_id": parent_id,
                    "inherited_mechanisms": ["双写"],
                    "replaced_mechanisms": ["微调表述"],
                    "discarded_mechanisms": [],
                    "remaining_issues": [],
                    "addressed_disagreements": [],
                    "changed_dimensions": dims[:1],
                })
                return parent_prop
            return None

        d, state, calls = run_scripted_deliberate(self, cfg, responder=near_dup_responder)
        s3 = state["deliberate"]["stage3"]
        self.assertEqual(s3["branch"], "full_refactor")
        self.assertFalse(s3.get("v2_retained", True))
        self.assertTrue(s3.get("v2_discarded_reason"))
        self.assertFalse(any("rereview" in st for _, st, _, _ in calls))
        self.assertNotEqual(state["deliberate"]["adr"]["chosen_route"], "V2")

    def test_unequal_rater_dimension_normalization_no_mean_imputation(self):
        cfg = {
            "topic": "不等评委数归一化矩阵验证",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "scoring_dims": ["feasibility", "risk"],
            "weights": {"feasibility": 0.4, "risk": 0.6},
        }

        def unequal_responder(member, stage, payload, attempt):
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("proposals") or {}
                cids = list(payload.get("expected_proposal_ids") or list(cands.keys()))
                revs = []
                for cid in cids:
                    title = str((cands.get(cid) or {}).get("title", ""))
                    if "codex" in title:
                        # Varying scores across reviewers -> codex feasibility mean=8.0, risk mean=7.0 => 0.4*8 + 0.6*7 = 7.4
                        s_map = {
                            "deepseek": {"feasibility": 9.0, "risk": 8.0},
                            "qoder": {"feasibility": 8.0, "risk": 7.0},
                            "claude": {"feasibility": 7.0, "risk": 6.0},
                        }.get(member, {"feasibility": 8.0, "risk": 7.0})
                    elif "deepseek" in title:
                        s_map = {"feasibility": 7.0, "risk": 6.5}
                    else:
                        s_map = {"feasibility": 6.5, "risk": 6.0}
                    revs.append({
                        "proposal_id": cid,
                        "steelman": f"{cid} 具有清晰分界线与可验证回滚策略。",
                        "dim_scores": {dn: {"score": s_map[dn], "evidence_anchor": f"{cid} {dn} 回滚路径"} for dn in ("feasibility", "risk")},
                        "counterexamples_or_gaps": [{"detail": f"{cid} 需补充限流策略影响风险评分", "evidence_anchor": f"{cid} 限流假设", "impact_scope": "ranking"}],
                        "flip_condition": "若延迟超标则下调评分",
                        "verdict_note": f"{cid} 整体方案结构完整。",
                    })
                return {"reviews": revs}
            if "refactor" in stage:
                sel_ids = [x["id"] for x in (payload.get("selected_disagreements") or []) if isinstance(x, dict) and x.get("id")]
                return {
                    "parent_proposal_id": payload["top1_id"],
                    "title": "V2 风险控制自适应重构",
                    "core_mechanism": "mech_v2_adaptive_breaker",
                    "summary": "在 top1 基础上重构风险控制，引入自适应熔断与降级队列。",
                    "implementation_plan": ["部署自适应熔断器", "接入降级队列与只读旁路"],
                    "alternatives_considered": [{"name": "全异步队列", "rejection_reason": "复杂度高"}],
                    "key_assumptions": ["熔断阈值可配置"],
                    "cost_estimate": "中等",
                    "failure_modes": ["冷启动抖动"],
                    "exit_path": "切回只读旁路",
                    "evidence_anchors": ["Stage 2 风险反例"],
                    "applicable_conditions": "适用高并发写场景",
                    "inherited_mechanisms": ["原灰度编排"],
                    "replaced_mechanisms": ["静态阈值 -> 自适应熔断"],
                    "discarded_mechanisms": ["裸连接池"],
                    "remaining_issues": ["压测尾部延迟"],
                    "addressed_disagreements": sel_ids or ["D1"],
                    "changed_dimensions": ["risk"],
                }
            if "rereview" in stage:
                # Only changed dim 'risk' is scored by 1 rater (claude) at 9.5; feasibility inherited from parent (8.0) -> 0.4*8 + 0.6*9.5 = 8.9
                return {
                    "v2_id": payload.get("v2_id", "V2"),
                    "steelman": "v2 仅重构风险维度并保留了原可行性架构，边界更稳健。",
                    "changed_dim_scores": {"risk": {"score": 9.5, "evidence_anchor": "v2 熔断开关与退出路径"}},
                    "unchanged_dims": payload.get("unchanged_dimensions") or ["feasibility"],
                    "counterexamples_or_gaps": [],
                    "flip_condition": "若故障恢复超 3 分钟则降分",
                    "verdict_note": "v2 风险维度控制明显优于原方案。",
                    "conflict_disclosure": payload.get("conflict_disclosure") or "无利益冲突",
                }
            return None

        d, state, _ = run_scripted_deliberate(self, cfg, responder=unequal_responder)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        s4_matrix = state["deliberate"]["stage4_analysis"]["matrix"]
        codex_pid = [pid for pid, lin in state["deliberate"]["lineage"].items() if lin.get("root_authors") == ["codex"]][0]
        self.assertIn("V2", s4_matrix)
        self.assertIn(codex_pid, s4_matrix)
        self.assertEqual(s4_matrix[codex_pid]["rater_counts"]["feasibility"], 3)
        self.assertEqual(s4_matrix["V2"]["rater_counts"]["risk"], 1)
        self.assertTrue(s4_matrix["V2"]["dimensions"]["risk"]["missing_raters"])
        self.assertAlmostEqual(s4_matrix[codex_pid]["weighted_score"], 7.4, delta=0.05)
        self.assertAlmostEqual(s4_matrix["V2"]["weighted_score"], 8.9, delta=0.05)
        report = evaluate_v2_run(d)
        self.assertTrue(report["overall_pass"], report["failures"])

    def test_v2_inherits_unchanged_dims_and_supersedes_v1(self):
        cfg = {
            "topic": "v2 继承未变维度与替代 v1",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "scoring_dims": ["feasibility", "risk"],
            "weights": {"feasibility": 0.5, "risk": 0.5},
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        s3 = state["deliberate"]["stage3"]
        self.assertEqual(s3["branch"], "full_refactor")
        self.assertTrue(s3.get("v2_retained"))
        s4_matrix = state["deliberate"]["stage4_analysis"]["matrix"]
        self.assertIn("V2", s4_matrix)
        v2_dims = s4_matrix["V2"]["dimensions"]
        inherited_parents = {dinfo.get("inherited_from") for dinfo in v2_dims.values() if isinstance(dinfo, dict) and dinfo.get("inherited_from")}
        self.assertTrue(inherited_parents, f"Expected at least one inherited_from dimension in {v2_dims}")
        parent_id = next(iter(inherited_parents))
        self.assertEqual(s4_matrix[parent_id].get("superseded_by"), "V2")

    def test_v2_zero_mechanism_change_rejected(self):
        td = _load_deliberate()
        with self.assertRaises((ValueError, team_engine.SchemaError)):
            td.accept_deliberate("v2_refactor", json.dumps({"title": "未改机制"}), {"stage": "v2_refactor"})
        base = {
            "title": "相同", "core_mechanism": "相同机制", "summary": "相同摘要",
            "implementation_plan": ["步1"], "exit_path": "退出", "applicable_conditions": "条件",
        }
        substantive, sim = td._check_substantive_v2(base, base)
        self.assertFalse(substantive)
        self.assertGreaterEqual(sim, 0.90)

    def test_matrix_exposes_rater_count_and_missing_raters_on_completed_run(self):
        cfg = {
            "topic": "矩阵缺失评分者披露",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        report = evaluate_v2_run(d)
        self.assertNotIn("CHK-41-MATRIX-SENSITIVITY", report["failures"])


@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier2Gap2AuthorIsolation(unittest.TestCase):
    """T2.3: Gap 2 v2 author selection, 3-seat separation & conflict_disclosure."""

    def test_three_seat_strict_isolation_and_non_top1_v2(self):
        cfg = {
            "topic": "Gap2 三席隔离与非 top1 重构",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        s3 = state["deliberate"]["stage3"]
        self.assertEqual(s3["branch"], "full_refactor")
        lin = state["deliberate"]["lineage"]["V2"]
        seats = {s3.get("refactor_author"), s3.get("premortem_author"), s3.get("rereview_author")}
        self.assertEqual(len(seats), 3)
        anon = state["deliberate"]["anonymization"]
        s2_cands = state["deliberate"]["stage2_matrix"]["candidates"]
        top1_cid = state["deliberate"]["stage2_matrix"]["top1"]
        top1_author = anon.get(top1_cid)
        self.assertNotEqual(lin.get("refactor_author"), top1_author)
        self.assertIn(top1_cid, s2_cands)

    def test_baseline_derived_v2_recuses_claude_and_records_conflict_disclosure(self):
        cfg = {
            "topic": "基线衍生 v2 触发 claude 回避与 conflict_disclosure",
            "mode": "deliberate",
            "gate": "one_way",
            "budget_calls": 16,
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }

        def baseline_pool_responder(member, stage, payload, attempt):
            if stage in ("baseline", "baseline_proposal"):
                return {
                    "assessment": "独立基线提出零信任可执行方案",
                    "checks": ["核对 mTLS 延迟"],
                    "has_executable_route": True,
                    "title": "claude-base 零信任基线方案",
                    "core_mechanism": "mTLS + OPA 策略中心基线机制",
                    "summary": "claude 基线可执行方案：mTLS + OPA 策略中心",
                    "implementation_plan": ["部署 mTLS 双向认证", "接入 OPA 策略校验"],
                    "alternatives_considered": [{"name": "纯网关静态白名单", "rejection_reason": "横向越权无法拦截"}],
                    "key_assumptions": ["策略中心可用性 >= 99.9%"],
                    "cost_estimate": "中等改造成本",
                    "failure_modes": ["策略中心超时"],
                    "exit_path": "回滚至网关白名单",
                    "evidence_anchors": ["零信任安全基线第 2 节"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("proposals") or {}
                cids = list(payload.get("expected_proposal_ids") or list(cands.keys()))
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 在零信任控制下边界清晰且可审计。",
                            "dim_scores": {
                                dim: {
                                    "score": (9.2 if "claude-base" in str((cands.get(cid) or {}).get("title", "")) else 7.2),
                                    "evidence_anchor": f"{cid} {dim} 回滚与策略校验",
                                }
                                for dim in dims
                            },
                            "counterexamples_or_gaps": [{"detail": f"{cid} 需补充策略热更新失败兜底", "evidence_anchor": f"{cid} 热更新边界", "impact_scope": "ranking"}],
                            "flip_condition": "若 OPA 延迟 > 20ms 则改判",
                            "verdict_note": f"{cid} 方案完整但需关注策略热更新。",
                        }
                        for cid in cids
                    ]
                }
            if "refactor" in stage:
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                sel_ids = [x["id"] for x in (payload.get("selected_disagreements") or []) if isinstance(x, dict) and x.get("id")]
                return {
                    "parent_proposal_id": payload["top1_id"],
                    "title": "V2 零信任策略降级方案",
                    "core_mechanism": "mech_v2_from_baseline_p4",
                    "summary": "基于基线方案扩展策略热更新降级与熔断机制的 v2 方案。",
                    "implementation_plan": ["部署本地策略快照兜底", "启用 mTLS 自动熔断"],
                    "alternatives_considered": [{"name": "无 OPA 裸网关", "rejection_reason": "权限粒度不足"}],
                    "key_assumptions": ["本地快照定时同步"],
                    "cost_estimate": "中等",
                    "failure_modes": ["证书轮换失败"],
                    "exit_path": "切回旧网关白名单",
                    "evidence_anchors": ["Stage 2 基线热更新反例"],
                    "applicable_conditions": "适用多租户零信任场景",
                    "inherited_mechanisms": ["mTLS + OPA 策略中心"],
                    "replaced_mechanisms": ["在线拉取改为本地快照兜底"],
                    "discarded_mechanisms": ["静态白名单"],
                    "remaining_issues": ["证书轮换压测"],
                    "addressed_disagreements": sel_ids or ["D1"],
                    "changed_dimensions": dims[:1],
                }
            return None

        d, state, _ = run_scripted_deliberate(self, cfg, responder=baseline_pool_responder)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        delib = state["deliberate"]
        s3 = delib["stage3"]
        self.assertEqual(s3["branch"], "full_refactor")
        lin = delib["lineage"]["V2"]
        self.assertTrue(lin.get("derived_from_baseline"))
        self.assertNotEqual(s3.get("rereview_author"), "claude")
        self.assertTrue(s3.get("conflict_disclosure"))
        base_pids = [pid for pid, plin in delib["lineage"].items() if plin.get("derived_from_baseline")]
        self.assertTrue(base_pids)
        for bpid in base_pids:
            self.assertIn(bpid, delib.get("recused_routes", []))

    def test_non_baseline_v2_rereview_assigns_claude(self):
        cfg = {
            "topic": "非基线 v2 由 claude 并行复评",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        s3 = state["deliberate"]["stage3"]
        self.assertEqual(s3["branch"], "full_refactor")
        lin = state["deliberate"]["lineage"]["V2"]
        self.assertFalse(lin.get("derived_from_baseline"))
        self.assertEqual(s3["rereview_author"], "claude")
        self.assertEqual(lin["rereview_author"], "claude")

    def test_premortem_prefers_deepseek_when_not_refactor(self):
        cfg = {
            "topic": "事前验尸优先保留 deepseek",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }

        def deepseek_top1_responder(member, stage, payload, attempt):
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("proposals") or {}
                cids = list(payload.get("expected_proposal_ids") or list(cands.keys()))
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 思路清晰且具有清晰的可观察边界。",
                            "dim_scores": {
                                dim: {
                                    "score": (9.2 if "codex" in str((cands.get(cid) or {}).get("title", "")) else 7.4),
                                    "evidence_anchor": f"{cid} {dim} 退出路径",
                                }
                                for dim in dims
                            },
                            "counterexamples_or_gaps": [{"detail": f"{cid} 高并发下需加背压", "evidence_anchor": f"{cid} 背压假设", "impact_scope": "ranking"}],
                            "flip_condition": "若恢复超 5 分钟改判",
                            "verdict_note": f"{cid} 整体方案完整，需验证背压。",
                        }
                        for cid in cids
                    ]
                }
            return None

        d, state, _ = run_scripted_deliberate(self, cfg, responder=deepseek_top1_responder)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        s3 = state["deliberate"]["stage3"]
        self.assertIn(s3["branch"], ("full_refactor", "premortem_only"))
        self.assertNotEqual(s3.get("refactor_author"), "deepseek")
        self.assertEqual(s3.get("premortem_author"), "deepseek")

    def test_evaluator_catches_refactor_premortem_same_author(self):
        cfg = {"topic": "隔离校验", "mode": "deliberate", "gate": "one_way", "members": ["codex", "deepseek", "qoder", "claude"], "initiator": "codex", "reviewer": "claude"}
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual(state["deliberate"]["stage3"]["branch"], "full_refactor")
        ref_a = state["deliberate"]["stage3"]["refactor_author"]
        state["deliberate"]["stage3"]["premortem_author"] = ref_a
        state["deliberate"]["lineage"]["V2"]["premortem_author"] = ref_a
        (d / "status.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.assertIn("CHK-32-V2-LINEAGE", evaluate_v2_run(d)["failures"])


@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier2Gap3PrematureConvergence(unittest.TestCase):
    """T2.4: Gap 3 anti-premature-convergence triggers."""

    def _run_convergent(self, *, gate: str, proposal_text: str, identical_mech: bool, score: float, verdict: str):
        cfg = {
            "topic": f"防过早趋同测试({gate})",
            "mode": "deliberate",
            "gate": gate,
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }

        def conv_responder(member, stage, payload, attempt):
            if stage in ("propose", "proposal", "stage1_propose"):
                return {
                    "title": "趋同方案" if identical_mech else f"{member} 方案",
                    "core_mechanism": "same_mech" if identical_mech else f"mech_{member}",
                    "summary": proposal_text if identical_mech else f"{member}: {proposal_text}",
                    "implementation_plan": ["步骤1：切流", "步骤2：监控"],
                    "alternatives_considered": [{"name": "旧路", "rejection_reason": "慢"}],
                    "key_assumptions": ["正常"],
                    "cost_estimate": "低",
                    "failure_modes": ["无重大单点"],
                    "exit_path": "回滚",
                    "evidence_anchors": ["基线指标"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("proposals") or {}
                cids = list(payload.get("expected_proposal_ids") or list(cands.keys()))
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 方案结构完整，逻辑一致且清晰。",
                            "dim_scores": {dim: {"score": score, "evidence_anchor": f"{cid} {dim} 假设1"} for dim in dims},
                            "counterexamples_or_gaps": [],
                            "flip_condition": "若延迟超标则改判",
                            "verdict_note": f"{cid} 边界条件可验证，暂未见致命缺口。",
                        }
                        for cid in cids
                    ]
                }
            return None

        return run_scripted_deliberate(self, cfg, responder=conv_responder)

    def test_high_similarity_ge_078_forces_premortem_not_skip(self):
        d, state, _ = self._run_convergent(gate="two_way", proposal_text="全部采用完全相同的双写切换和熔断方案步骤一二三", identical_mech=True, score=8.0, verdict="clear")
        s3 = state["deliberate"]["stage3"]
        self.assertNotEqual(s3["branch"], "skip")
        pm_chains = (s3.get("premortem") or {}).get("failure_chains") or []
        self.assertGreaterEqual(len(pm_chains), 3)

    def test_zero_counterexamples_forces_premortem_not_skip(self):
        d, state, _ = self._run_convergent(gate="two_way", proposal_text="方案差异化正文内容", identical_mech=False, score=8.0, verdict="clear")
        s3 = state["deliberate"]["stage3"]
        self.assertNotEqual(s3["branch"], "skip")
        pm_chains = (s3.get("premortem") or {}).get("failure_chains") or []
        self.assertGreaterEqual(len(pm_chains), 3)

    def test_one_way_gate_always_forbids_skip(self):
        d, state, _ = self._run_convergent(gate="one_way", proposal_text="单向门防跳过", identical_mech=False, score=8.0, verdict="clear")
        self.assertNotEqual(state["deliberate"]["stage3"]["branch"], "skip")

    def test_two_way_diverse_proposals_with_counterexamples_can_skip(self):
        cfg = {
            "topic": "双向门真无分歧允许 skip",
            "mode": "deliberate",
            "gate": "two_way",
            "host_initiator": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
        }
        diverse_texts = {
            "codex": "基于特性开关按 10% 地域分组灰度推送，保留边缘节点缓存回源路径。",
            "deepseek": "使用数据库只读视图与独立计量微服务异步校验，完全隔离主链路写路径。",
            "qoder": "构建静态规则引擎离线批处理校验后生成增量配置包下发客户端。",
        }

        def diverse_responder(member, stage, payload, attempt):
            if stage in ("propose", "proposal", "stage1_propose"):
                return {
                    "title": f"{member} 差异方案",
                    "core_mechanism": f"distinct_mech_{member}",
                    "summary": diverse_texts[member],
                    "implementation_plan": [f"{member} 步骤1：{diverse_texts[member][:18]}", f"{member} 步骤2：回退校验"],
                    "alternatives_considered": [{"name": "全量重启", "rejection_reason": "中断时间太长"}],
                    "key_assumptions": ["开关响应 < 1s"],
                    "cost_estimate": "低",
                    "failure_modes": ["配置同步延迟"],
                    "exit_path": "关闭开关回退",
                    "evidence_anchors": [f"{member} 灰度记录"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("proposals") or {}
                cids = list(payload.get("expected_proposal_ids") or list(cands.keys()))
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                cand_score = {"P1": 9.0, "P2": 7.5, "P3": 6.2}
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 逻辑清楚且与其它路径差异显著。",
                            "dim_scores": {dim: {"score": cand_score.get(cid, 7.0), "evidence_anchor": f"{cid} {dim} 开关回退条件"} for dim in dims},
                            "counterexamples_or_gaps": [{"detail": f"{cid} 在冷启动首分钟存在轻微缓存预热抖动（非关键边界）", "evidence_anchor": "冷启动监控", "impact_scope": "minor"}],
                            "flip_condition": "若配置推送失败率 > 1% 则改判",
                            "verdict_note": f"{cid} 差异明确且风险可控。",
                        }
                        for cid in cids
                    ]
                }
            return None

        d, state, _ = run_scripted_deliberate(
            self, cfg,
            responder=diverse_responder,
            host_responder=lambda jk, st, td: json.dumps({"selected_ids": [], "rationale": "无关键分歧"}, ensure_ascii=False) if "disagree" in st else None,
        )
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual(state["deliberate"]["stage3"]["branch"], "skip")
        report = evaluate_v2_run(d)
        self.assertTrue(report["overall_pass"], report["failures"])

    def test_single_grounded_counterexample_triggers_full_refactor(self):
        cfg = {
            "topic": "单条有据反例触发完整重构",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertEqual(state["deliberate"]["stage3"]["branch"], "full_refactor")


@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier2Gap4GatesAndRecusalFallback(unittest.TestCase):
    """T2.5: Gap 4 V1-V5, subjective veto rejection, override cap, Gate A, recusal & fallback."""

    def test_subjective_low_score_veto_rejected_in_gate_b(self):
        td = _load_deliberate()
        bad_rev = {
            "verdict": "block",
            "sha256": "a" * 64,
            "reason": "该方案分低，得分不如 P2",
            "finding": {
                "issue": "该方案分低，得分不如 P2",
                "quote": "方案总览正文",
                "change": "提高方案评分",
                "resolution_ticket": None,
            },
            "gate_b": {vc: {"status": "fail" if vc == "V1" else "pass", "evidence": "分低"} for vc in V_CODES},
        }
        res = td.accept_deliberate("review", json.dumps(bad_rev), {"stage": "review", "sha256": "a" * 64, "candidate": "方案总览正文"})
        self.assertEqual(res["verdict"], "pass")
        self.assertIs(res.get("subjective_downgrade"), True)
        self.assertIn("分低", res.get("subjective_objection", ""))

    def test_inconsistent_verdict_pass_with_v3_fail_rejected(self):
        td = _load_deliberate()
        inconsistent = {
            "verdict": "pass",
            "sha256": "a" * 64,
            "reason": "表面通过",
            "gate_b": {vc: {"status": "fail" if vc == "V3" else "pass", "evidence": "缺归属"} for vc in V_CODES},
        }
        with self.assertRaises((ValueError, team_engine.SchemaError)):
            td.accept_deliberate("review", json.dumps(inconsistent), {"stage": "review", "sha256": "a" * 64})

    def test_gate_b_missing_v_code_or_empty_evidence_rejected(self):
        td = _load_deliberate()
        missing_v5 = {
            "verdict": "pass",
            "sha256": "a" * 64,
            "reason": "缺 V5",
            "gate_b": {vc: {"status": "pass", "evidence": "ok"} for vc in V_CODES[:4]},
        }
        with self.assertRaises((ValueError, team_engine.SchemaError)):
            td.accept_deliberate("review", json.dumps(missing_v5), {"stage": "review", "sha256": "a" * 64})

    def test_gate_b_first_override_produces_conditional_seal_second_same_vcode_blocks(self):
        cfg = {
            "topic": "Gate B 一次性 override 与二次同 V-code 阻断",
            "mode": "deliberate",
            "gate": "one_way",
            "host_initiator": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
        }

        def v1_fail_responder(member, stage, payload, attempt):
            if stage == "review":
                return {
                    "verdict": "block",
                    "sha256": payload["sha256"],
                    "reason": "V1 核心结论缺压测证据锚点",
                    "finding": {"issue": "缺压测锚点", "quote": payload["candidate"][:8], "change": "补压测", "resolution_ticket": None},
                    "gate_b": {vc: {"status": "fail" if vc == "V1" else "pass", "evidence": "缺压测数字" if vc == "V1" else "证据完整"} for vc in V_CODES},
                }
            return None

        def _build_override_synth(data):
            s4 = data.get("stage4_analysis") or {}
            s2 = data.get("stage2_matrix") or {}
            top1 = s4.get("top1") or s2.get("top1") or "P1"
            others = [k for k in sorted((data.get("proposals") or {}).keys()) if k != top1]
            if not others:
                others = ["替代方案"]
            return {
                "chosen_route": top1,
                "seal_intent": "conditional_seal",
                "override": True,
                "override_v_codes": ["V1"],
                "residual_risk": "压测将于灰度前完成",
                "owner": "antigravity",
                "reopen_trigger": "压测不达标立即回滚",
                "rejected_alternatives": [{"route": r, "rejection_reason": "综合得分低于首选路线"} for r in others],
                "open_disagreements": copy.deepcopy(data.get("open_disagreements") or []),
                "rollback_plan": "立即切回旧配置并恢复快照",
                "revisit_triggers": ["p99 延迟高于阈值或压测未达标时重评"],
                "adr_markdown": f"# ADR: {top1}\n\n条件豁免 V1 后采用 {top1}。\n",
            }

        def override_host(job_key, stage, turn_doc):
            data = turn_doc.get("data", {})
            if stage == "synthesize":
                return json.dumps(_build_override_synth(data), ensure_ascii=False)
            if stage == "seal":
                return json.dumps({
                    "publish": True,
                    "seal_type": data.get("seal_type", "conditional_seal"),
                    "override": True,
                    "override_v_codes": ["V1"],
                    "sha256": data["sha256"],
                }, ensure_ascii=False)
            return None

        # Part 1: 1st override succeeds as conditional_seal
        d1, state1, _ = run_scripted_deliberate(self, cfg, responder=v1_fail_responder, host_responder=override_host)
        self.assertEqual(state1["phase"], "completed", state1.get("reason"))
        self.assertEqual(state1["deliberate"]["seal_status"], "conditional_seal")
        self.assertEqual(state1["deliberate"]["overridden_v_codes"], ["V1"])
        rep1 = evaluate_v2_run(d1)
        self.assertTrue(rep1["overall_pass"], rep1["failures"])

        # Part 2: 2nd consecutive override on the same V-code ("V1") -> blocked (dispute)
        def two_round_v1_fail_responder(member, stage, payload, attempt):
            if stage == "review":
                rnd = payload.get("round", 1)
                if rnd == 1:
                    return {
                        "verdict": "revise",
                        "sha256": payload["sha256"],
                        "reason": "第1轮 V1/V2 均缺少核验锚点",
                        "finding": {"issue": "第1轮缺压测与完整性锚点", "quote": payload["candidate"][:8], "change": "补齐 V1/V2", "resolution_ticket": None},
                        "gate_b": {
                            vc: {"status": "fail" if vc in ("V1", "V2") else "pass", "evidence": "缺少压测与证据清单" if vc in ("V1", "V2") else "证据完整"}
                            for vc in V_CODES
                        },
                    }
                return {
                    "verdict": "block",
                    "sha256": payload["sha256"],
                    "reason": "V1 连续两轮缺少压测证据锚点",
                    "finding": {"issue": f"第{rnd}轮仍缺压测锚点", "quote": payload["candidate"][:8], "change": "补压测", "resolution_ticket": None},
                    "gate_b": {vc: {"status": "fail" if vc == "V1" else "pass", "evidence": "连续缺少压测数字" if vc == "V1" else "证据完整"} for vc in V_CODES},
                }
            return None

        d2, state2, _ = run_scripted_deliberate(self, cfg, responder=two_round_v1_fail_responder, host_responder=override_host)
        self.assertEqual(state2["phase"], "blocked", state2)
        self.assertEqual(state2.get("block_category"), "dispute")

    def test_gate_a_blocks_missing_one_way_rollback_or_deviation_rationale(self):
        td = _load_deliberate()
        with self.assertRaises((ValueError, team_engine.SchemaError)):
            td.accept_deliberate(
                "synthesize",
                json.dumps({
                    "chosen_route": "P2",
                    "seal_intent": "seal",
                    "rejected_alternatives": [{"route": "P1", "rejection_reason": "测试淘汰"}],
                    "open_disagreements": [],
                    "revisit_triggers": ["延迟超阈值"],
                    "adr_markdown": "# ADR\n\n选择 P2。",
                }),
                {
                    "stage": "synthesize",
                    "gate": "one_way",
                    "proposals": {"P1": {}, "P2": {}},
                    "stage4_analysis": {"top1": "P1"},
                },
            )

    def test_baseline_shortlist_local_recusal_and_substitute(self):
        cfg = {
            "topic": "基线入围局部回避与替补复核",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }

        def baseline_wins_responder(member, stage, payload, attempt):
            if stage in ("baseline", "baseline_proposal"):
                return {
                    "assessment": "独立基线提出高安全 mTLS 零信任网关路线",
                    "checks": ["核对 mTLS 延迟", "核对回滚演练记录"],
                    "has_executable_route": True,
                    "title": "claude 基线路线（mTLS + 零信任网关）",
                    "core_mechanism": "mech_claude_mtls_baseline",
                    "summary": "claude 基线提出可执行 mTLS 零信任网关路线并附回滚方案。",
                    "implementation_plan": ["1. 部署 mTLS 网关", "2. 灰度切流", "3. 验证回滚路径"],
                    "alternatives_considered": [{"name": "旧法", "rejection_reason": "缺少双向校验与审计追踪"}],
                    "key_assumptions": ["证书轮换延迟低于 200ms"],
                    "cost_estimate": "中等开发成本与运维成本",
                    "failure_modes": ["证书失效导致短时拒服"],
                    "exit_path": "切回原有网关规则并吊销新签发证书",
                    "evidence_anchors": ["基线网关压测报告", "回滚演练记录"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                props = payload.get("proposals") or payload.get("candidates") or {}
                cids = payload.get("expected_proposal_ids") or (list(props.keys()) if isinstance(props, dict) else [])
                raw_dims = (payload.get("frozen") or {}).get("scoring_dims") or payload.get("scoring_dims") or ["可行性", "风险控制", "成本与可逆性"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 在核心隔离机制与回滚边界方面设计完整、假设清晰。",
                            "dim_scores": {
                                d: {
                                    "score": (9.2 if (isinstance(props.get(cid), dict) and "claude 基线路线" in str(props[cid].get("title", ""))) else 7.2),
                                    "evidence_anchor": f"{cid} 回滚预案与实施清单",
                                }
                                for d in dims
                            },
                            "counterexamples_or_gaps": [
                                {"detail": f"{cid} 需补充峰值限流阈值压测数据", "evidence_anchor": f"{cid} 成本与失败模式条目", "impact_scope": "minor"}
                            ],
                            "flip_condition": "若峰值延迟超标则改判",
                            "verdict_note": f"{cid} 结构完整，需进一步补充限流阈值实测证据。",
                        }
                        for cid in cids
                    ]
                }
            return None

        d, state, calls = run_scripted_deliberate(self, cfg, responder=baseline_wins_responder)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        delib = state["deliberate"]
        baseline_pids = [
            pid for pid, meta in (delib.get("lineage") or {}).items()
            if isinstance(meta, dict) and (meta.get("is_baseline") or "claude" in (meta.get("root_authors") or []))
        ]
        self.assertTrue(baseline_pids, f"Expected claude baseline proposal in lineage: {delib.get('lineage')}")
        self.assertTrue(any(bp in delib.get("recused_routes", []) for bp in baseline_pids), delib.get("recused_routes"))
        sub_calls = [(m, st) for m, st, _, _ in calls if st == "review_substitute"]
        self.assertTrue(sub_calls, "Expected review_substitute when baseline route is shortlisted")
        for m, _ in sub_calls:
            self.assertNotEqual(m, "claude")
        claude_s2 = [p for m, st, p, _ in calls if m == "claude" and st in ("blind_review", "stage2_review", "peer_review")]
        self.assertTrue(claude_s2, "claude must still review non-baseline candidates in Stage 2")
        for p in claude_s2:
            for bp in baseline_pids:
                self.assertNotIn(bp, p.get("expected_proposal_ids") or [])

    def test_one_way_unverified_baseline_forbids_formal_adoption(self):
        cfg = {
            "topic": "单向门未获独立核验禁止正式采纳",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }

        def unverified_responder(member, stage, payload, attempt):
            if stage in ("baseline", "baseline_proposal"):
                return {
                    "assessment": "独立基线提出可执行路线",
                    "checks": ["核对独立复核与证据锚点"],
                    "has_executable_route": True,
                    "title": "claude 基线可执行方案",
                    "core_mechanism": "mech_claude_baseline_unverified",
                    "summary": "claude 基线提出可执行方案并声明退出路径。",
                    "implementation_plan": ["1. 基线部署", "2. 验证"],
                    "alternatives_considered": [{"name": "旧法", "rejection_reason": "风险过高"}],
                    "key_assumptions": ["可平滑回滚"],
                    "cost_estimate": "中等",
                    "failure_modes": ["切换失败"],
                    "exit_path": "执行旧版本回滚",
                    "evidence_anchors": ["基线方案说明"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                props = payload.get("proposals") or payload.get("candidates") or {}
                cids = payload.get("expected_proposal_ids") or (list(props.keys()) if isinstance(props, dict) else [])
                raw_dims = (payload.get("frozen") or {}).get("scoring_dims") or payload.get("scoring_dims") or ["可行性", "风险控制", "成本与可逆性"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 在核心约束与退出路径方面叙述完整。",
                            "dim_scores": {
                                d: {
                                    "score": (9.2 if (isinstance(props.get(cid), dict) and "基线" in str(props[cid])) else 7.0),
                                    "evidence_anchor": f"{cid} 退出路径",
                                }
                                for d in dims
                            },
                            "counterexamples_or_gaps": [
                                {"detail": f"{cid} 需补充压测验证", "evidence_anchor": f"{cid} 失败模式", "impact_scope": "minor"}
                            ],
                            "flip_condition": "若恢复超时则改判",
                            "verdict_note": f"{cid} 优势清晰，需补压测核验。",
                        }
                        for cid in cids
                    ]
                }
            if stage in ("review", "review_substitute"):
                return {
                    "verdict": "block",
                    "sha256": payload["sha256"],
                    "reason": "基线路线存在未核验项",
                    "finding": {"issue": "未核验", "quote": payload["candidate"][:6], "change": "补核验", "resolution_ticket": None},
                    "gate_b": {vc: {"status": "unverified" if vc == "V1" else "pass", "evidence": "缺少独立复核"} for vc in V_CODES},
                }
            return None

        d, state, _ = run_scripted_deliberate(self, cfg, responder=unverified_responder)
        delib = state.get("deliberate", {})
        adr = delib.get("adr") or {}
        self.assertNotIn(delib.get("seal_status"), ("seal", "conditional_seal"))
        chosen = adr.get("chosen_route") or adr.get("chosen_id")
        if chosen in (delib.get("recused_routes") or []):
            self.fail(f"Unverified baseline route {chosen} must not be formally adopted")
        self.assertTrue(
            state["phase"] == "blocked" or delib.get("seal_status") == "deferred",
            f"Expected blocked or deferred when all reviews are unverified, got phase={state.get('phase')}, seal_status={delib.get('seal_status')}, chosen={chosen}",
        )

    def test_two_way_allow_unreviewed_pilot_switch_both_modes_validated(self):
        cfg_true = {"topic": "pilot true", "mode": "deliberate", "gate": "two_way", "host_initiator": True, "members": ["antigravity", "codex", "deepseek", "qoder", "claude"], "initiator": "antigravity", "reviewer": "claude", "allow_unreviewed_two_way_pilot": True}
        cfg_false = {"topic": "pilot false", "mode": "deliberate", "gate": "two_way", "host_initiator": True, "members": ["antigravity", "codex", "deepseek", "qoder", "claude"], "initiator": "antigravity", "reviewer": "claude", "allow_unreviewed_two_way_pilot": False}
        n1 = team_engine.validate(cfg_true) or cfg_true
        n2 = team_engine.validate(cfg_false) or cfg_false
        self.assertTrue(n1["allow_unreviewed_two_way_pilot"])
        self.assertFalse(n2["allow_unreviewed_two_way_pilot"])

        def unreviewed_two_way_responder(member, stage, payload, attempt):
            if stage in ("baseline", "baseline_proposal"):
                return {
                    "assessment": "独立基线提出特性开关灰度路线",
                    "checks": ["核对开关回滚时间窗口"],
                    "has_executable_route": True,
                    "title": "claude 基线：特性开关灰度",
                    "core_mechanism": "mech_claude_feature_flag",
                    "summary": "claude 基线提出特性开关灰度方案，支持两分钟内关闭开关。",
                    "implementation_plan": ["1. 添加特性开关", "2. 5% 灰度", "3. 监控错误率"],
                    "alternatives_considered": [{"name": "全量上线", "rejection_reason": "影响面过大且恢复慢"}],
                    "key_assumptions": ["开关下发延迟低于 30s"],
                    "cost_estimate": "低",
                    "failure_modes": ["开关缓存未失效"],
                    "exit_path": "立即关闭特性开关回切旧逻辑",
                    "evidence_anchors": ["开关下发延时指标", "灰度预案"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                props = payload.get("proposals") or payload.get("candidates") or {}
                cids = payload.get("expected_proposal_ids") or (list(props.keys()) if isinstance(props, dict) else [])
                raw_dims = (payload.get("frozen") or {}).get("scoring_dims") or payload.get("scoring_dims") or ["可行性", "风险控制", "成本与可逆性"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 在灰度范围控制与快速回滚方面设计完整。",
                            "dim_scores": {
                                d: {
                                    "score": (9.2 if (isinstance(props.get(cid), dict) and "特性开关灰度" in str(props[cid].get("title", ""))) else 7.1),
                                    "evidence_anchor": f"{cid} 开关退出",
                                }
                                for d in dims
                            },
                            "counterexamples_or_gaps": [
                                {"detail": f"{cid} 需限量控制影响半径", "evidence_anchor": f"{cid} 灰度指标", "impact_scope": "minor"}
                            ],
                            "flip_condition": "若报错超 1% 则改判",
                            "verdict_note": f"{cid} 逻辑清晰，具备快速止损条件。",
                        }
                        for cid in cids
                    ]
                }
            if stage == "review_substitute":
                return TimeoutError("替补复核超时")
            if stage == "synthesize" and payload.get("round", 1) >= 2:
                s4 = payload.get("stage4_analysis") or {}
                s2 = payload.get("stage2_matrix") or {}
                top1 = s4.get("top1") or s2.get("top1") or "P1"
                others = [k for k in sorted((payload.get("proposals") or {}).keys()) if k != top1] or ["替代方案"]
                return {
                    "chosen_route": top1,
                    "seal_intent": "limited_pilot",
                    "unreviewed_notice": True,
                    "v1_v5_passed": False,
                    "pilot_scope": "仅 5% 非核心灰度流量试行",
                    "stop_loss_signals": ["错误率 > 1% 或 p99 延迟超标"],
                    "rollback_condition": "2 分钟内关闭特性开关恢复旧逻辑",
                    "deviation_rationale": "替补席位超时未完成独立复核，双向门按限量试行条款受控验证",
                    "rejected_alternatives": [{"route": r, "rejection_reason": "综合得分低于首选基线方案"} for r in others],
                    "open_disagreements": copy.deepcopy(payload.get("open_disagreements") or []),
                    "rollback_plan": "关闭特性开关并清理灰度标签",
                    "revisit_triggers": ["7 天后或错误率超 1% 时复评"],
                    "adr_markdown": f"# ADR: {top1}\n\n双向门限量试行 {top1}。\n",
                }
            return None

        # allow_unreviewed_two_way_pilot=True -> limited_pilot with all 7 fields
        d_true, st_true, _ = run_scripted_deliberate(self, cfg_true, responder=unreviewed_two_way_responder)
        self.assertEqual(st_true["phase"], "completed", st_true.get("reason"))
        self.assertEqual(st_true["deliberate"]["seal_status"], "limited_pilot")
        adr_true = st_true["deliberate"]["adr"]
        for field in LIMITED_PILOT_FIELDS:
            if field == "stop_loss_signal":
                self.assertTrue(_nonempty(adr_true.get("stop_loss_signal") or adr_true.get("stop_loss_signals")))
            elif field == "revisit_trigger":
                self.assertTrue(_nonempty(adr_true.get("revisit_trigger") or adr_true.get("revisit_triggers")))
            elif field == "unreviewed_notice":
                self.assertIs(adr_true.get("unreviewed_notice"), True)
            elif field == "v1_v5_passed":
                self.assertIs(adr_true.get("v1_v5_passed"), False)
            else:
                self.assertTrue(_nonempty(adr_true.get(field)), f"Missing {field}")
        rep_true = evaluate_v2_run(d_true)
        self.assertTrue(rep_true["overall_pass"], rep_true["failures"])

        # allow_unreviewed_two_way_pilot=False -> must NOT approve limited_pilot
        _, st_false, _ = run_scripted_deliberate(self, cfg_false, responder=unreviewed_two_way_responder)
        self.assertNotEqual(st_false.get("deliberate", {}).get("seal_status"), "limited_pilot")

    def test_two_way_limited_pilot_requires_all_7_mandatory_fields(self):
        td = _load_deliberate()
        m2_pilot_fields = (
            "unreviewed_notice",
            "v1_v5_passed",
            "pilot_scope",
            "stop_loss_signals",
            "rollback_condition",
            "deviation_rationale",
            "revisit_triggers",
        )
        for field in m2_pilot_fields:
            pilot_payload = {
                "chosen_route": "P4",
                "seal_intent": "limited_pilot",
                "rejected_alternatives": [{"route": "P1", "rejection_reason": "测试淘汰"}],
                "open_disagreements": [],
                "adr_markdown": "# ADR: P4\n\n限量试行。\n",
                "unreviewed_notice": True,
                "v1_v5_passed": False,
                "pilot_scope": "5% 灰度",
                "stop_loss_signals": ["错误率 > 1%"],
                "rollback_condition": "2 分钟内关闭开关",
                "deviation_rationale": "替补超时，双向门限量试行",
                "revisit_triggers": ["7 天后复评"],
            }
            if field == "revisit_triggers":
                pilot_payload["revisit_triggers"] = []
            else:
                pilot_payload.pop(field, None)
            with self.assertRaises((ValueError, team_engine.SchemaError), msg=f"Missing {field} must fail"):
                td.accept_deliberate(
                    "synthesize",
                    json.dumps(pilot_payload),
                    {"stage": "synthesize", "gate": "two_way", "proposals": {"P1": {}, "P4": {}}, "stage4_analysis": {"top1": "P4"}},
                )

    def test_two_way_no_unreviewed_pilot_cli_flag_parsed(self):
        harness = FakeCliSubprocessHarness(self, spec={
            "baseline": {
                "title": "claude 基线开关方案",
                "core_mechanism": "mech_claude_pilot_disabled",
                "summary": "基线提出特性开关方案",
                "implementation_plan": ["1. 添加开关", "2. 灰度"],
                "alternatives_considered": [{"name": "全量", "rejection_reason": "高危"}],
                "key_assumptions": ["开关可及时关闭"],
                "cost_estimate": "低",
                "failure_modes": ["开关未生效"],
                "exit_path": "回滚开关",
                "evidence_anchors": ["开关设计文档"],
            },
            "blind_review_scores": {"__BASELINE__": {"score": 9.2}},
            "overrides": [
                {
                    "stage": "review_substitute",
                    "response": {
                        "verdict": "block",
                        "sha256": "__PAYLOAD_SHA256__",
                        "reason": "替补未能完成核验",
                        "finding": {"issue": "未完成核验", "quote": "最终", "change": "补核验", "resolution_ticket": None},
                        "gate_b": {vc: {"status": "unverified" if vc == "V1" else "pass", "evidence": "缺少独立复核"} for vc in V_CODES},
                    },
                }
            ],
        })
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--mode", "deliberate", "--gate", "two_way",
                "--no-unreviewed-two-way-pilot", "--topic", "禁用未核验试行",
                "--initiator", "codex", "--member-config", str(harness.config_path),
            ])
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            run_dir = Path(lines[-1])
            req = team.read(run_dir / "request.json")
            self.assertFalse(req.get("allow_unreviewed_two_way_pilot"))
            state = team.read(run_dir / "status.json")
            self.assertNotEqual(state.get("deliberate", {}).get("seal_status"), "limited_pilot")


# ---------------------------------------------------------------------------
# Tier 3: Cross-Feature Pairwise Combinations
# ---------------------------------------------------------------------------

@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier3CrossFeatureCombinations(unittest.TestCase):
    """T3.1-T3.6: Multi-feature cross-combinations."""

    def test_t3_1_host_deliberate_baseline_shortlist_substitute_conditional_seal_subprocess(self):
        harness = FakeCliSubprocessHarness(self, spec={
            "baseline": {
                "assessment": "独立基线提出高安全 mTLS + 动态限流方案",
                "checks": ["核对 mTLS 延迟", "核对回滚窗口"],
                "has_executable_route": True,
                "title": "claude 基线可执行方案：mTLS + 动态限流",
                "core_mechanism": "mech_claude_mtls_ratelimit",
                "summary": "独立基线提出高安全 mTLS 与动态限流网关方案。",
                "implementation_plan": ["1. 开启 mTLS", "2. 配置动态限流", "3. 验证旧网关回切"],
                "alternatives_considered": [{"name": "静态白名单", "rejection_reason": "IP 易伪造且难动态维护"}],
                "key_assumptions": ["mTLS 延迟增量可控"],
                "cost_estimate": "中等",
                "failure_modes": ["证书校验瓶颈"],
                "exit_path": "切回旧网关配置",
                "evidence_anchors": ["mTLS 延迟评估", "回滚演练清单"],
            },
            "blind_review_scores": {"__BASELINE__": {"score": 9.3}},
            "overrides": [
                {
                    "stage": "review_substitute",
                    "response": {
                        "verdict": "block",
                        "sha256": "__PAYLOAD_SHA256__",
                        "reason": "V1 缺少压测峰值延迟数据",
                        "finding": {"issue": "缺压测峰值延迟", "quote": "前台宿主", "change": "补充压测数字", "resolution_ticket": None},
                        "gate_b": {
                            "V1": {"status": "fail", "evidence": "缺少压测峰值延迟统计"},
                            "V2": {"status": "pass", "evidence": "字段完整"},
                            "V3": {"status": "pass", "evidence": "分歧已登记"},
                            "V4": {"status": "pass", "evidence": "淘汰理由清晰"},
                            "V5": {"status": "pass", "evidence": "触发器可观察"},
                        },
                    },
                },
            ],
        })
        with harness.enter(detected_initiator="antigravity"):
            code, out, err = harness.run_cli([
                "start", "--mode", "deliberate", "--gate", "one_way",
                "--topic", "T3.1 前台宿主+基线入围+条件签收",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            self.assertTrue((run_dir / "runtime" / "team_deliberate.py").is_file())

            def host_handler(job_key, stage, turn_doc):
                data = turn_doc.get("data", {})
                if stage == "synthesize":
                    s4 = data.get("stage4_analysis") or {}
                    s2 = data.get("stage2_matrix") or {}
                    top1 = s4.get("top1") or s2.get("top1") or "P4"
                    others = [k for k in sorted((data.get("proposals") or {}).keys()) if k != top1] or ["替代方案"]
                    return json.dumps({
                        "chosen_route": top1,
                        "seal_intent": "conditional_seal",
                        "override": True,
                        "override_v_codes": ["V1"],
                        "residual_risk": "压测将于灰度前补齐",
                        "owner": "antigravity",
                        "reopen_trigger": "p99 > 250ms 立即回滚",
                        "rejected_alternatives": [{"route": r, "rejection_reason": "综合得分低于基线方案"} for r in others],
                        "open_disagreements": copy.deepcopy(data.get("open_disagreements") or []),
                        "rollback_plan": "立即切回旧网关配置并清理新规则",
                        "revisit_triggers": ["p99 > 250ms 或压测未达标时重评"],
                        "adr_markdown": f"# ADR: {top1}\n\n条件豁免 V1 后采用 {top1}。\n",
                    }, ensure_ascii=False)
                if stage == "seal":
                    return json.dumps({
                        "publish": True,
                        "seal_type": data.get("seal_type", "conditional_seal"),
                        "override": True,
                        "override_v_codes": ["V1"],
                        "sha256": data["sha256"],
                    }, ensure_ascii=False)
                return None

            final_state = harness.drive_host_cli(run_dir, host_handler=host_handler)
            self.assertEqual(final_state["phase"], "completed", final_state.get("reason"))
            delib = final_state["deliberate"]
            baseline_pids = [
                pid for pid, meta in (delib.get("lineage") or {}).items()
                if isinstance(meta, dict) and (meta.get("is_baseline") or "claude" in (meta.get("root_authors") or []))
            ]
            self.assertTrue(any(bp in delib.get("recused_routes", []) for bp in baseline_pids), delib.get("recused_routes"))
            self.assertEqual(delib.get("seal_status"), "conditional_seal")
            self.assertEqual(delib.get("overridden_v_codes"), ["V1"])
            report = evaluate_v2_run(run_dir)
            self.assertTrue(report["overall_pass"], json.dumps(report, ensure_ascii=False, indent=2))

    def test_t3_2_hybrid_conflict_one_way_convergence_premortem_only_subprocess(self):
        convergent_prop = {
            "title": "统一双写迁移架构",
            "core_mechanism": "identical_dual_write_mech",
            "summary": "全部采用完全相同的双写切换方案，按租户灰度并保留回滚开关与监控告警。",
            "implementation_plan": ["1. 开启双写开关", "2. 校验对账一致性", "3. 租户灰度切换"],
            "alternatives_considered": [{"name": "停机迁移", "rejection_reason": "停机窗口超过业务容忍上限"}],
            "key_assumptions": ["双写写放大处于存储容量余量内"],
            "cost_estimate": "中等存储与同步延迟成本",
            "failure_modes": ["双写不一致导致回切脏读"],
            "exit_path": "关闭双写回切旧库",
            "evidence_anchors": ["双写对账方案", "旧库回切开关"],
        }
        harness = FakeCliSubprocessHarness(self, spec={
            "stage1_proposals": {
                "codex": convergent_prop,
                "deepseek": convergent_prop,
                "qoder": convergent_prop,
            },
            "blind_review_defaults": {"score": 8.0, "counterexamples_or_gaps": []},
        })
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--mode", "hybrid", "--gate", "one_way",
                "--hybrid-subtopics", "T2",
                "--topic", "T3.2 混合冲突+趋同兜底", "--initiator", "codex",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            self.assertTrue((run_dir / "runtime" / "team_deliberate.py").is_file())
            state = team.read(run_dir / "status.json")
            self.assertEqual(state["phase"], "completed", state.get("reason"))
            delib = state["deliberate"]
            self.assertEqual(delib["mode"], "hybrid")
            s3_branch = delib["stage3"].get("branch") or delib["stage3"].get("path")
            self.assertIn(s3_branch, ("premortem_only", "full_refactor"))
            self.assertNotEqual(s3_branch, "skip")
            pm = delib["stage3"].get("premortem") or {}
            chains = pm.get("failure_chains") or pm.get("chains") or []
            self.assertGreaterEqual(len(chains), 3)
            self.assertIn("draft/T1", state["jobs"])

    def test_t3_3_claude_stage2_dispersion_v2_parallel_rereview_unequal_matrix(self):
        cfg = {
            "topic": "T3.3 claude盲评+离散度+v2并行复评+不等评委矩阵",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        d, state, _ = run_scripted_deliberate(self, cfg)
        report = evaluate_v2_run(d)
        self.assertTrue(report["overall_pass"], report["failures"])

    def test_t3_4_r2_repair_inside_deliberate_stage4_within_14_calls(self):
        cfg = {
            "topic": "T3.4 deliberate 终审触发 R2 修复且仍在 14 次预算内",
            "mode": "deliberate",
            "gate": "one_way",
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        seen = {"rev": 0}

        def r2_repair_responder(member, stage, payload, attempt):
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("proposals") or {}
                cids = list(payload.get("expected_proposal_ids") or list(cands.keys()))
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["可行性与落地性", "风险与失败边界", "成本与性价比", "可逆性与演进空间"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 在核心约束与回滚路径方面论证清楚，边界完整。",
                            "dim_scores": {dim: {"score": 8.0, "evidence_anchor": f"{cid} {dim} 退出路径与关键假设"} for dim in dims},
                            "counterexamples_or_gaps": [],
                            "flip_condition": "若实测延迟超标超过阈值则改判",
                            "verdict_note": f"{cid} 逻辑自洽，暂未提出结构性反例。",
                        }
                        for cid in cids
                    ]
                }
            if stage == "review":
                seen["rev"] += 1
                if seen["rev"] == 1:
                    # Missing gate_b triggers R2 targeted repair
                    return {"verdict": "pass", "sha256": payload["sha256"], "reason": "漏填 gate_b"}
            return None

        d, state, calls = run_scripted_deliberate(self, cfg, responder=r2_repair_responder)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        self.assertGreaterEqual(seen["rev"], 2, "Expected R2 targeted repair to trigger a second review attempt")
        events = _read_events_safe(d, state)
        has_repair_event = any(e.get("type") == "dispatched" and e.get("format_repair") is True for e in events)
        repair_calls = state.get("budget", {}).get("repair_calls", 0)
        self.assertTrue(has_repair_event or repair_calls >= 1, "Expected format_repair event or budget.repair_calls >= 1")
        dispatched = sum(1 for e in events if e.get("type") == "dispatched" and e.get("transport") != "host")
        self.assertLessEqual(dispatched, 14)

    def test_t3_5_deviate_from_top1_two_way_limited_pilot_substitute_timeout(self):
        cfg = {
            "topic": "T3.5 偏离矩阵首选+双向门限量试行",
            "mode": "deliberate",
            "gate": "two_way",
            "host_initiator": True,
            "allow_unreviewed_two_way_pilot": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
        }

        def sub_timeout_responder(member, stage, payload, attempt):
            if stage in ("baseline", "baseline_proposal"):
                return {
                    "assessment": "独立基线提出快速可逆特性开关路线",
                    "checks": ["核对特性开关回滚速度"],
                    "has_executable_route": True,
                    "title": "claude 基线特性开关方案",
                    "core_mechanism": "mech_claude_pilot_switch",
                    "summary": "基线提供快速可逆特性开关路线，可限量试行并两分钟内回滚。",
                    "implementation_plan": ["1. 添加特性开关", "2. 5% 灰度试行", "3. 监控错误率"],
                    "alternatives_considered": [{"name": "全量推送", "rejection_reason": "影响面大且不易及时止损"}],
                    "key_assumptions": ["特性开关下发通道稳定"],
                    "cost_estimate": "低",
                    "failure_modes": ["开关缓存滞后"],
                    "exit_path": "关闭特性开关回切旧版本",
                    "evidence_anchors": ["特性开关灰度规程"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                props = payload.get("proposals") or payload.get("candidates") or {}
                cids = payload.get("expected_proposal_ids") or (list(props.keys()) if isinstance(props, dict) else [])
                raw_dims = (payload.get("frozen") or {}).get("scoring_dims") or payload.get("scoring_dims") or ["可行性", "风险控制", "成本与可逆性"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                non_base = [c for c in sorted(cids) if "特性开关方案" not in str((props.get(c) or {}).get("title", ""))]
                best_non_base = non_base[0] if non_base else "P1"
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 在切换范围控制与退出路径方面设计明确。",
                            "dim_scores": {
                                d: {
                                    "score": (8.0 if (isinstance(props.get(cid), dict) and "特性开关方案" in str(props[cid].get("title", ""))) else (9.0 if cid == best_non_base else 7.0)),
                                    "evidence_anchor": f"{cid} 回滚路径",
                                }
                                for d in dims
                            },
                            "counterexamples_or_gaps": [
                                {"detail": f"{cid} 需补充限流阈值", "evidence_anchor": f"{cid} 失败模式", "impact_scope": "minor"}
                            ],
                            "flip_condition": "若报错超 1% 则改判",
                            "verdict_note": f"{cid} 核心路径明确，需配合限流或灰度开关。",
                        }
                        for cid in cids
                    ]
                }
            if stage == "review_substitute":
                return TimeoutError("替补席位超时")
            return None

        def host_pick_p4_pilot(job_key, stage, turn_doc):
            data = turn_doc.get("data", {})
            if stage == "synthesize":
                s4 = data.get("stage4_analysis") or {}
                s2 = data.get("stage2_matrix") or {}
                top1 = s4.get("top1") or s2.get("top1") or "P1"
                props = data.get("proposals") or {}
                base_pid = next((pid for pid, p in props.items() if isinstance(p, dict) and "特性开关方案" in str(p.get("title", ""))), "P4")
                if base_pid == top1:
                    base_pid = next((pid for pid in sorted(props.keys()) if pid != top1), "P2")
                others = [k for k in sorted(props.keys()) if k != base_pid] or ["替代方案"]
                return json.dumps({
                    "chosen_route": base_pid,
                    "seal_intent": "limited_pilot",
                    "unreviewed_notice": True,
                    "v1_v5_passed": False,
                    "pilot_scope": "仅 5% 灰度流量",
                    "stop_loss_signals": ["错误率 > 1%"],
                    "rollback_condition": "2 分钟内关闭开关",
                    "deviation_rationale": f"偏离矩阵首选 {top1} 并采用基线开关进行可逆限量试行",
                    "rejected_alternatives": [{"route": r, "rejection_reason": "切换速度低于基线特性开关方案"} for r in others],
                    "open_disagreements": copy.deepcopy(data.get("open_disagreements") or []),
                    "rollback_plan": "关闭开关并恢复旧路由",
                    "revisit_triggers": ["7 天后复评"],
                    "adr_markdown": f"# ADR: {base_pid}\n\n偏离 {top1} 限量试行 {base_pid}。\n",
                }, ensure_ascii=False)
            if stage == "seal":
                return json.dumps({
                    "publish": True,
                    "seal_type": data.get("seal_type", "limited_pilot"),
                    "sha256": data["sha256"],
                }, ensure_ascii=False)
            return None

        d, state, _ = run_scripted_deliberate(self, cfg, responder=sub_timeout_responder, host_responder=host_pick_p4_pilot)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        delib = state["deliberate"]
        self.assertEqual(delib["seal_status"], "limited_pilot")
        adr = delib["adr"]
        top1 = (delib.get("stage4_analysis") or {}).get("top1") or (delib.get("stage2_matrix") or {}).get("top1")
        self.assertNotEqual(adr.get("chosen_route") or adr.get("chosen_id"), top1)
        self.assertTrue(_nonempty(adr.get("deviation_rationale")))
        for field in LIMITED_PILOT_FIELDS:
            if field == "stop_loss_signal":
                self.assertTrue(_nonempty(adr.get("stop_loss_signal") or adr.get("stop_loss_signals")))
            elif field == "revisit_trigger":
                self.assertTrue(_nonempty(adr.get("revisit_trigger") or adr.get("revisit_triggers")))
            elif field == "unreviewed_notice":
                self.assertIs(adr.get("unreviewed_notice"), True)
            elif field == "v1_v5_passed":
                self.assertIs(adr.get("v1_v5_passed"), False)
            else:
                self.assertTrue(_nonempty(adr.get(field)), f"Missing {field}")
        report = evaluate_v2_run(d)
        self.assertTrue(report["overall_pass"], report["failures"])

    def test_t3_6_baseline_derived_v2_conflict_disclosure_and_second_vcode_block(self):
        cfg = {
            "topic": "T3.6 基线衍生 v2 冲突披露与 Gate B 二次同 V-code 阻断",
            "mode": "deliberate",
            "gate": "one_way",
            "host_initiator": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
        }

        def baseline_v2_responder(member, stage, payload, attempt):
            if stage in ("baseline", "baseline_proposal"):
                return {
                    "assessment": "独立基线提出零信任网关方案",
                    "checks": ["核对策略下发与回滚路径"],
                    "has_executable_route": True,
                    "title": "claude 基线：零信任网关",
                    "core_mechanism": "mech_claude_zerotrust",
                    "summary": "独立基线提出零信任网关方案并预设退出回滚路径。",
                    "implementation_plan": ["1. 部署零信任网关", "2. 校验策略下发", "3. 灰度切换"],
                    "alternatives_considered": [{"name": "旧法", "rejection_reason": "缺少细粒度零信任鉴权"}],
                    "key_assumptions": ["策略分发耗时小于 1s"],
                    "cost_estimate": "中等",
                    "failure_modes": ["在线策略校验超时"],
                    "exit_path": "切回原有网关链路",
                    "evidence_anchors": ["零信任网关方案"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                props = payload.get("proposals") or payload.get("candidates") or {}
                cids = payload.get("expected_proposal_ids") or (list(props.keys()) if isinstance(props, dict) else [])
                raw_dims = (payload.get("frozen") or {}).get("scoring_dims") or payload.get("scoring_dims") or ["可行性", "风险控制", "成本与可逆性"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 在零信任安全隔离与退出路径设计方面优势清晰。",
                            "dim_scores": {
                                d: {
                                    "score": (9.2 if (isinstance(props.get(cid), dict) and "基线" in str(props[cid])) else 7.2),
                                    "evidence_anchor": f"{cid} 回滚预案",
                                }
                                for d in dims
                            },
                            "counterexamples_or_gaps": [
                                {"detail": f"{cid} 需补充策略降级本地快照机制", "evidence_anchor": f"{cid} 失败模式", "impact_scope": "ranking"}
                            ],
                            "flip_condition": "若恢复超 5 分钟则改判",
                            "verdict_note": f"{cid} 优势清晰，需补齐策略降级方案。",
                        }
                        for cid in cids
                    ]
                }
            if "refactor" in stage:
                parent_id = payload.get("top1_id") or "P4"
                raw_dims = (payload.get("frozen") or {}).get("scoring_dims") or ["可行性", "风险控制", "成本与可逆性"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "parent_proposal_id": parent_id,
                    "title": f"基于 {parent_id} 重构零信任策略降级队列的 V2 方案",
                    "core_mechanism": "mech_v2_baseline_local_snapshot_queue",
                    "summary": f"基于 {parent_id} 引入本地策略快照与降级队列，解决在线校验超时单点问题。",
                    "implementation_plan": ["1. 保留零信任核心网关", "2. 增加本地策略快照降级队列", "3. 验证证书热切换与回滚"],
                    "alternatives_considered": [{"name": "裸网关", "rejection_reason": "缺少细粒度鉴权与降级保护"}],
                    "key_assumptions": ["本地快照 60s 内一致"],
                    "cost_estimate": "中等，增加本地缓存校验组件",
                    "failure_modes": ["快照滞后导致短时旧策略放行"],
                    "exit_path": "关闭降级队列开关并切回旧网关",
                    "evidence_anchors": ["本地快照降级队列压测指标"],
                    "inherited_mechanisms": ["零信任核心网关鉴权"],
                    "replaced_mechanisms": ["强同步在线校验 -> 本地策略快照降级队列"],
                    "discarded_mechanisms": ["静态白名单规则"],
                    "remaining_issues": ["压测高并发证书热切换延迟"],
                    "addressed_disagreements": [d.get("id") for d in (payload.get("selected_disagreements") or []) if isinstance(d, dict) and d.get("id")],
                    "changed_dimensions": dims[:1],
                }
            return None

        d_ok, st_ok, _ = run_scripted_deliberate(self, cfg, responder=baseline_v2_responder)
        self.assertEqual(st_ok["phase"], "completed", st_ok.get("reason"))
        delib_ok = st_ok["deliberate"]
        s3 = delib_ok["stage3"]
        self.assertEqual(s3["branch"], "full_refactor")
        self.assertTrue(s3.get("v2_retained"), s3)
        v2_id = s3.get("v2_id", "V2")
        v2_lin = delib_ok["lineage"].get(v2_id, {})
        self.assertTrue(v2_lin.get("derived_from_baseline"), v2_lin)
        self.assertNotEqual(s3.get("rereview_author"), "claude")
        self.assertTrue(s3.get("conflict_disclosure") or v2_lin.get("conflict_disclosure"))
        rep_ok = evaluate_v2_run(d_ok)
        self.assertTrue(rep_ok["overall_pass"], rep_ok["failures"])

        # Now verify Gate B 2nd consecutive V1 override triggers Blocked(category="dispute")
        def repeat_v1_responder(member, stage, payload, attempt):
            if stage == "review":
                rnd = payload.get("round", 1)
                if rnd == 1:
                    return {
                        "verdict": "revise",
                        "sha256": payload["sha256"],
                        "reason": "第1轮 V1/V2 未达标",
                        "finding": {"issue": "第1轮缺压测与证据清单", "quote": payload["candidate"][:6], "change": "补齐 V1/V2", "resolution_ticket": None},
                        "gate_b": {vc: {"status": "fail" if vc in ("V1", "V2") else "pass", "evidence": "缺数字" if vc in ("V1", "V2") else "完整"} for vc in V_CODES},
                    }
                return {
                    "verdict": "block",
                    "sha256": payload["sha256"],
                    "reason": "第2轮 V1 仍未达标",
                    "finding": {"issue": "连续缺压测数字", "quote": payload["candidate"][:6], "change": "补压测", "resolution_ticket": None},
                    "gate_b": {vc: {"status": "fail" if vc == "V1" else "pass", "evidence": "连续缺压测数字" if vc == "V1" else "完整"} for vc in V_CODES},
                }
            return baseline_v2_responder(member, stage, payload, attempt)

        def repeat_v1_host(job_key, stage, turn_doc):
            data = turn_doc.get("data", {})
            if stage == "synthesize":
                s4 = data.get("stage4_analysis") or {}
                s2 = data.get("stage2_matrix") or {}
                top1 = s4.get("top1") or s2.get("top1") or "P1"
                others = [k for k in sorted((data.get("proposals") or {}).keys()) if k != top1] or ["替代方案"]
                return json.dumps({
                    "chosen_route": top1,
                    "seal_intent": "conditional_seal",
                    "override": True,
                    "override_v_codes": ["V1"],
                    "residual_risk": "仍缺压测",
                    "owner": "antigravity",
                    "reopen_trigger": "延迟超标",
                    "rejected_alternatives": [{"route": r, "rejection_reason": "得分较低"} for r in others],
                    "open_disagreements": copy.deepcopy(data.get("open_disagreements") or []),
                    "rollback_plan": "立即回滚旧方案",
                    "revisit_triggers": ["延迟超标立即重评"],
                    "adr_markdown": f"# ADR: {top1}\n\n条件豁免 V1。\n",
                }, ensure_ascii=False)
            return None

        _, st_blk, _ = run_scripted_deliberate(self, cfg, responder=repeat_v1_responder, host_responder=repeat_v1_host)
        self.assertEqual(st_blk["phase"], "blocked", st_blk)
        self.assertEqual(st_blk.get("block_category"), "dispute")



# ---------------------------------------------------------------------------
# Tier 4: Deterministic V2 Quality Checklist Evaluator & Real-World Scenarios
# ---------------------------------------------------------------------------

class TestTier4QualityEvaluator(unittest.TestCase):
    """Unconditional self-tests for evaluate_v2_run() and --eval CLI."""

    def test_evaluator_passes_compliant_v2_one_way_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "ok_oneway", mode="deliberate", gate="one_way")
            report = evaluate_v2_run(d)
            self.assertTrue(report["overall_pass"], json.dumps(report, ensure_ascii=False, indent=2))
            self.assertEqual(report["failures"], [])
            self.assertEqual(len(report["checks"]), len(CHECKLIST_IDS))

    def test_evaluator_passes_compliant_v2_two_way_limited_pilot_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "ok_pilot", mode="deliberate", gate="two_way", limited_pilot=True)
            report = evaluate_v2_run(d)
            self.assertTrue(report["overall_pass"], json.dumps(report, ensure_ascii=False, indent=2))

    def test_evaluator_fails_budget_exceeded_over_14_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_budget", dispatched_calls=15)
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-01-BUDGET", report["failures"])

    def test_evaluator_fails_wallclock_exceeded_over_720s(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_wall", elapsed_seconds=721.5)
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-02-WALLCLOCK", report["failures"])

    def test_evaluator_fails_missing_steelman_or_flip_condition(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_steelman", missing_steelman=True)
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-22-STEELMAN-ANCHOR-FLIP", report["failures"])

    def test_evaluator_fails_subjective_low_score_veto(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_veto", subjective_veto=True)
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-42-GATE-B", report["failures"])

    def test_evaluator_fails_unverified_one_way_formal_adoption(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_oneway", gate="one_way", unverified_one_way_adopt=True)
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", report["failures"])

    def test_evaluator_fails_sha256_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_sha", sha_mismatch=True)
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-45-SHA256", report["failures"])

    def test_evaluator_fails_missing_premortem_on_one_way(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_pm", gate="one_way", missing_premortem_one_way=True)
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-31-STAGE3-PATH", report["failures"])
            self.assertIn("CHK-33-PREMORTEM", report["failures"])

    def test_evaluator_fails_self_review_and_author_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_iso", self_review=True, author_leak=True)
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-13-ANONYMIZATION", report["failures"])
            self.assertIn("CHK-21-NONOWN-REVIEW", report["failures"])

    def test_evaluator_fails_limited_pilot_missing_mandatory_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "bad_pilot", gate="two_way", limited_pilot=True, drop_pilot_field="stop_loss_signal")
            report = evaluate_v2_run(d)
            self.assertFalse(report["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", report["failures"])

    def test_evaluator_6fc351efa623_historical_fixture(self):
        if not HISTORICAL_6FC_DIR.is_dir():
            self.skipTest("6fc351efa623 historical run directory not present on disk")
        report = evaluate_v2_run(HISTORICAL_6FC_DIR)
        self.assertFalse(report["overall_pass"])
        self.assertEqual(report["mode_detected"], "split")
        self.assertEqual(report["phase"], "blocked")
        self.assertEqual(report["metrics"]["dispatched_calls"], 25)
        self.assertGreater(report["metrics"]["elapsed_seconds"], 720.0)
        for expected_fail in ("CHK-00-MODE", "CHK-01-BUDGET", "CHK-02-WALLCLOCK", "CHK-45-SHA256"):
            self.assertIn(expected_fail, report["failures"])

    def test_evaluator_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok_dir = build_synthetic_v2_run(Path(tmp) / "cli_ok")
            bad_dir = build_synthetic_v2_run(Path(tmp) / "cli_bad", dispatched_calls=16)

            res_ok = subprocess.run([sys.executable, "-B", __file__, "--eval", str(ok_dir)], capture_output=True, text=True)
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
            self.assertTrue(json.loads(res_ok.stdout)["overall_pass"])

            res_bad = subprocess.run([sys.executable, "-B", __file__, "--eval", str(bad_dir)], capture_output=True, text=True)
            self.assertEqual(res_bad.returncode, 1, res_bad.stdout + res_bad.stderr)
            self.assertFalse(json.loads(res_bad.stdout)["overall_pass"])

    def test_evaluator_fails_disguised_subjective_vetoes(self):
        for pat in ("该方案得分较低", "方案整体不如P2", "score is too low compared to P2"):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "subj")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                st["deliberate"]["gate_b"]["V1"] = {"status": "fail", "evidence": pat}
                st["review"]["verdict"] = "block"
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"], pat)
                self.assertIn("CHK-42-GATE-B", rep["failures"], pat)

    def test_evaluator_fails_gate_b_fail_with_pass_verdict_and_formal_seal(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "v1_fail_sealed")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["gate_b"]["V1"] = {"status": "fail", "evidence": "缺少核心压测基线数据"}
            st["review"]["verdict"] = "pass"
            st["deliberate"]["seal_status"] = "seal"
            st["deliberate"]["overridden_v_codes"] = []
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])

    def test_evaluator_fails_second_consecutive_override_same_vcode(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "repeat_override")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["gate_b"]["V1"] = {"status": "fail", "evidence": "连续缺少压测数字"}
            st["deliberate"]["seal_status"] = "conditional_seal"
            st["deliberate"]["overridden_v_codes"] = ["V1"]
            st["deliberate"]["override_history"] = ["V1", "V1"]
            st["deliberate"]["adr"].update({"residual_risk": "高", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "block", "sha256": st["report_sha256"], "reason": "V1 再失败", "gate_b": st["deliberate"]["gate_b"]}},
            }
            st["jobs"]["review/1"]["result"]["value"]["gate_b"] = st["deliberate"]["gate_b"]
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])

    def test_evaluator_fails_override_without_conditional_seal_or_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "override_no_cond")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["overridden_v_codes"] = ["V1"]
            st["deliberate"]["seal_status"] = "seal"
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])

    def test_evaluator_fails_one_way_unverified_non_baseline_seal(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "oneway_unverified_v2")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["gate_b"]["V1"] = {"status": "unverified", "evidence": "v2 复评超时未核验"}
            st["deliberate"]["adr"]["chosen_id"] = "v2"
            st["deliberate"]["seal_status"] = "seal"
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])


    def test_evaluator_fails_self_substitute_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "self_sub")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["jobs"]["review_substitute/P4"] = {"stage": "review_substitute", "result": {"member": "claude", "value": {"verdict": "pass"}}}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])


    def test_evaluator_fails_incomplete_stage2_nonown_reviews(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "incomplete_s2")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            # Only 1 review per reviewer, skipping P3 completely
            st["deliberate"]["stage2_reviews"] = [
                row for row in st["deliberate"]["stage2_reviews"]
                if (row["reviewer"], row["candidate_id"]) in {("codex", "P2"), ("deepseek", "P1"), ("qoder", "P1"), ("claude", "P1")}
            ]
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-21-NONOWN-REVIEW", rep["failures"])

    def test_evaluator_fails_corrupt_events_jsonl_tail_without_silent_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "corrupt_events", dispatched_calls=12)
            # Write 15 dispatched lines + corrupt tail to events.jsonl while status.events has 12
            lines = (d / "events.jsonl").read_text(encoding="utf-8").splitlines()
            extra = json.dumps({"seq": 99, "time": "2026-11-27T10:01:00+08:00", "type": "dispatched", "transport": "cli", "member": "codex"})
            lines_with_15 = [lines[0]] * 15 + lines[1:] + ["{CORRUPT_TAIL"]
            _ = extra
            (d / "events.jsonl").write_text("\n".join(lines_with_15) + "\n", encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-01-BUDGET", rep["failures"])

    def test_evaluator_fails_accumulated_active_seconds_over_720(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "active_800", elapsed_seconds=180.0)
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["budget"] = {"accumulated_active_seconds": 800.0, "wall_clock_seconds": 720, "budget_calls": 14, "total_calls": 12}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-02-WALLCLOCK", rep["failures"])

    def test_evaluator_passes_paused_host_initiator_within_active_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "paused_host", dispatched_calls=11, elapsed_seconds=900.0)
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["budget"] = {
                "total_calls": 11,
                "budget_calls": 14,
                "wall_clock_seconds": 720,
                "accumulated_active_seconds": 180.0,
                "paused_seconds": 720.0,
            }
            st["deliberate"]["budget"] = {"calls_used": 11, "calls_limit": 14, "wall_clock_limit": 720.0}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

    def test_evaluator_fails_omitted_stage3_triggers_on_convergent_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "omitted_triggers", gate="two_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            for m in st["deliberate"]["proposals"]:
                st["deliberate"]["proposals"][m]["proposal"] = "完全相同的趋同方案内容一二三四五"
                st["deliberate"]["proposals"][m]["mechanism"] = "identical_mech"
            for r in st["deliberate"]["stage2_reviews"]:
                r["scores"] = {"feasibility": 8.0, "risk": 8.0}
                r.pop("counterexample", None)
                r.pop("counterexamples", None)
            st["deliberate"]["stage3"] = {"path": "skip"}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-31-STAGE3-PATH", rep["failures"])

    def test_evaluator_fails_implicit_refactor_eq_top1_without_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "implicit_top1")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            # P1 (codex) is top-1 (8.1) in stage2_matrix; stage2_top1_author is omitted
            st["deliberate"]["stage3"]["lineage"]["refactor_author"] = "codex"
            st["deliberate"]["lineage"]["v2"]["refactor_author"] = "codex"
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-32-V2-LINEAGE", rep["failures"])

    def test_evaluator_fails_global_mean_imputation_in_stage4_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "global_impute")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["stage4_matrix"]["P4"]["dimensions"]["risk"] = {"mean": 5.0, "source": "global_mean_imputation"}
            st["deliberate"]["stage4_matrix"]["P4"]["weighted_score"] = 6.65
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-41-MATRIX-SENSITIVITY", rep["failures"])

    def test_evaluator_handles_non_dict_json_gracefully_no_crash(self):
        # 1) status.json = []
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "list_status")
            (d / "status.json").write_text("[]", encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-00-MODE", rep["failures"])
            res = subprocess.run([sys.executable, "-B", __file__, "--eval", str(d)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertFalse(json.loads(res.stdout)["overall_pass"])

        # 2) request.json = ["corrupt"], review = "str", seal = ["list"], deliberate = "str"
        for mutator in (
            lambda d, st: (d / "request.json").write_text('["corrupt"]', encoding="utf-8"),
            lambda d, st: st.__setitem__("review", "corrupted_string"),
            lambda d, st: st.__setitem__("seal", ["corrupted_list"]),
            lambda d, st: st.__setitem__("deliberate", "corrupted_deliberate"),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "nondict_field")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                mutator(d, st)
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"])

    def test_evaluator_handles_non_list_non_str_subtypes_no_crash(self):
        # B5c: non-numeric / non-finite similarity
        for bad_sim in ("bad", "nan", float("nan"), float("inf"), True, ["x"]):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "b5c")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                st["deliberate"]["stage3"]["similarity"] = bad_sim
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False, allow_nan=True), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"], f"Expected failure for similarity={bad_sim!r}")
                self.assertIn("CHK-32-V2-LINEAGE", rep["failures"], f"Expected CHK-32 failure for similarity={bad_sim!r}")

        # B8a: lineage[*].root_authors = 123
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b8a")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["lineage"]["P1"]["root_authors"] = 123
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-21-NONOWN-REVIEW", rep["failures"])

        # B8b: recused_routes = 123 on baseline route
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b8b")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = 123
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])


        # B8c: stage2_reviews[0].reviewer = {"bad": "dict"}
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b8c")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["stage2_reviews"][0]["reviewer"] = {"bad": "dict"}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-21-NONOWN-REVIEW", rep["failures"])

    def test_evaluator_fails_substitute_unverified_or_missing_review_execution(self):
        # B7: baseline P4 chosen on one_way with review_substitute/P4 verdict=block & V1=unverified while delib.gate_b/review say pass
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b7", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            st["jobs"]["review_substitute/P4"] = {
                "stage": "review_substitute",
                "result": {
                    "member": "deepseek",
                    "value": {
                        "verdict": "block",
                        "sha256": st["report_sha256"],
                        "reason": "替补复核发现缺少核验",
                        "gate_b": {
                            **st["deliberate"]["gate_b"],
                            "V1": {"status": "unverified", "evidence": "缺少核验"},
                        },
                    },
                },
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])

        # B15: zero review execution (jobs["review/1"] deleted and state["review"] = None)
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b15")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["jobs"].pop("review/1", None)
            st["review"] = None
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])
            self.assertIn("CHK-45-SHA256", rep["failures"])

    def test_evaluator_fails_v2_omitted_sim_dup_and_zero_mechanism_change(self):
        # B5b: omitted stage3.similarity while v2 copies Stage 1 P1 proposal + mechanism
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b5b")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["stage3"].pop("similarity", None)
            st["deliberate"]["stage3"]["v2"]["proposal"] = st["deliberate"]["proposals"]["codex"]["proposal"]
            st["deliberate"]["stage3"]["v2"]["mechanism"] = st["deliberate"]["proposals"]["codex"]["mechanism"]
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-32-V2-LINEAGE", rep["failures"])

        # B14: v2_accepted=True with replaced_mechanisms=[] and discarded_mechanisms=[]
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b14")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["stage3"]["v2"]["replaced_mechanisms"] = []
            st["deliberate"]["stage3"]["v2"]["discarded_mechanisms"] = []
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-32-V2-LINEAGE", rep["failures"])

    def test_evaluator_fails_omitted_top1_deviation_and_empty_matrix_dims(self):
        # B10: omitted matrix_top1 while chosen_id="P3" (7.4 vs v2 8.7) and deviation_rationale=None
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b10")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"].pop("matrix_top1", None)
            st["deliberate"]["adr"].pop("matrix_top1", None)
            st["deliberate"]["adr"]["chosen_id"] = "P3"
            st["deliberate"]["adr"]["deviation_rationale"] = None
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-44-GATE-A-ADR", rep["failures"])

        # B11: stage4_matrix rows missing dimensions with fabricated weighted_score=999.0
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b11")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            for row in st["deliberate"]["stage4_matrix"].values():
                row.pop("dimensions", None)
                row.pop("dims", None)
                row["weighted_score"] = 999.0
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-41-MATRIX-SENSITIVITY", rep["failures"])

    def test_evaluator_fails_unflagged_dispersion_and_nonlist_selected_disagreements(self):
        # B12: stage2_reviews spread 9.0 on P1 while high_dispersion=False and open_disagreements=[]
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b12")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            p1_revs = [r for r in st["deliberate"]["stage2_reviews"] if r["candidate_id"] == "P1"]
            p1_revs[0]["scores"]["risk"] = 10.0
            p1_revs[1]["scores"]["risk"] = 1.0
            st["deliberate"]["stage2_matrix"]["P1"]["dimensions"]["risk"]["high_dispersion"] = False
            st["deliberate"]["open_disagreements"] = []
            st["deliberate"]["selected_disagreements"] = []
            st["deliberate"]["stage3"]["selected_disagreements"] = []
            st["deliberate"]["adr"]["open_disagreements"] = []
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-23-DISPERSION-OPEN", rep["failures"])

        # B16b: selected_disagreements as non-list string
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b16b")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["selected_disagreements"] = "D1,D2,D3"
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-23-DISPERSION-OPEN", rep["failures"])

    def test_evaluator_fails_whitespace_or_empty_dict_items_in_lists(self):
        # B4b: limited_pilot with stop_loss_signals = ["   "]
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b4b", gate="two_way", limited_pilot=True)
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["adr"].pop("stop_loss_signal", None)
            st["deliberate"]["adr"]["stop_loss_signals"] = ["   "]
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])


        # B9a: adr.revisit_triggers = ["   "] and adr.rejected_alternatives = [{}] or missing reason
        for bad_alts in ([{}], [{"id": "P2"}], [{"id": "P2", "reason": "   "}]):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "b9a")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                st["deliberate"]["adr"]["revisit_triggers"] = ["   "]
                st["deliberate"]["adr"]["rejected_alternatives"] = bad_alts
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"])
                self.assertIn("CHK-44-GATE-A-ADR", rep["failures"])

    def test_evaluator_fails_host_driver_in_anon_matrix_or_stage3_lineage(self):
        # B6b: antigravity in anonymization / stage2_matrix / lineage
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b6b")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["anonymization"]["P5"] = "antigravity"
            st["deliberate"]["lineage"]["P5"] = {"root_authors": ["antigravity"], "derived_from_baseline": False}
            st["deliberate"]["stage2_matrix"]["P5"] = {"weighted_score": 7.0, "rater_count": 3, "missing_raters": [], "dimensions": {"feasibility": {"mean": 7.0, "dispersion": 0.1}}}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-11-INDEPENDENCE", rep["failures"])

        # B6c: antigravity as stage3.lineage.refactor_author
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "b6c")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["stage3"]["lineage"]["refactor_author"] = "antigravity"
            st["deliberate"]["lineage"]["v2"]["refactor_author"] = "antigravity"
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-11-INDEPENDENCE", rep["failures"])
            self.assertIn("CHK-32-V2-LINEAGE", rep["failures"])

    def test_evaluator_fails_conditional_seal_disguised_subjective_vetoes(self):
        # B13a-d: disguised subjective vetoes under conditional_seal
        for pat in ("该方案评分不高", "总分较低", "score lower than P2", "得分不及P2"):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "b13")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                st["deliberate"]["gate_b"]["V1"] = {"status": "fail", "evidence": pat}
                st["deliberate"]["seal_status"] = "conditional_seal"
                st["deliberate"]["overridden_v_codes"] = ["V1"]
                st["deliberate"]["adr"].update({"residual_risk": "低", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
                st["review"]["verdict"] = "block"
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"], pat)
                self.assertIn("CHK-42-GATE-B", rep["failures"], pat)

    def test_evaluator_residual_a_two_way_unverified_forbids_formal_and_conditional_seal(self):
        # Negative: two_way + V1="unverified" + seal / conditional_seal -> CHK-43-RECUSAL-FALLBACK fails
        for bad_seal in ("seal", "conditional_seal"):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / f"tw_{bad_seal}", gate="two_way")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                st["deliberate"]["gate_b"]["V1"] = {"status": "unverified", "evidence": "缺少独立复核"}
                st["deliberate"]["seal_status"] = bad_seal
                if bad_seal == "conditional_seal":
                    st["deliberate"]["overridden_v_codes"] = ["V2"]
                    st["deliberate"]["adr"].update({"residual_risk": "低", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"], bad_seal)
                self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"], bad_seal)

        # Negative: two_way + baseline P4 without review_substitute + seal -> CHK-43-RECUSAL-FALLBACK fails
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "tw_nosub", gate="two_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选 P4"
            st["deliberate"]["seal_status"] = "seal"
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])


        # Positive: two_way + V1="unverified" + deferred with unblock_conditions -> passes
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "tw_deferred", gate="two_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["gate_b"]["V1"] = {"status": "unverified", "evidence": "待补核验"}
            st["deliberate"]["seal_status"] = "deferred"
            st["deliberate"]["adr"]["unblock_conditions"] = ["补齐 V1 独立复核"]
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False))

    def test_evaluator_residual_b_forbids_v2_when_rejected_or_non_refactor(self):
        # Negative: v2_accepted=False + chosen_id="v2" / "V2" -> CHK-44-GATE-A-ADR fails
        for bad_choice in ("v2", "V2"):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / f"rej_{bad_choice}")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                st["deliberate"]["stage3"]["v2_accepted"] = False
                st["deliberate"]["stage3"]["v2_discarded_reason"] = "相似度 >= 0.90 舍弃"
                st["deliberate"]["adr"]["chosen_id"] = bad_choice
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"], bad_choice)
                self.assertIn("CHK-44-GATE-A-ADR", rep["failures"], bad_choice)

        # Positive: v2_accepted=False + chosen_id="P1" (with deviation_rationale if top1!=P1) -> passes
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "rej_p1")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["stage3"]["v2_accepted"] = False
            st["deliberate"]["stage3"]["v2_discarded_reason"] = "相似度 >= 0.90 舍弃"
            st["deliberate"]["stage4_matrix"].pop("v2", None)
            st["deliberate"]["stage4_matrix"]["P1"].pop("superseded_by", None)
            st["deliberate"]["matrix_top1"] = "P1"
            st["deliberate"]["adr"]["matrix_top1"] = "P1"
            st["deliberate"]["adr"]["chosen_id"] = "P1"
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False))

    def test_evaluator_residual_c_nonfinite_weighted_score_rejected(self):
        # Negative: NaN / +Inf / -Inf weighted_score -> fails CHK-41-MATRIX-SENSITIVITY & CHK-44-GATE-A-ADR
        for bad_ws in (float("nan"), float("inf"), float("-inf")):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "nonfinite_ws")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                st["deliberate"]["stage4_matrix"]["v2"]["weighted_score"] = bad_ws
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False, allow_nan=True), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"], repr(bad_ws))
                self.assertIn("CHK-41-MATRIX-SENSITIVITY", rep["failures"], repr(bad_ws))
                self.assertIn("CHK-44-GATE-A-ADR", rep["failures"], repr(bad_ws))

        # Positive: finite weighted_score passes
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "finite_ws")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False))

    def test_evaluator_residual_c_nonfinite_weights_and_means_rejected(self):
        # 1. Corrupt weights[dim1] in a 2-dim equal-means matrix -> fails BOTH CHK-41 & CHK-44
        for bad_w in (float("nan"), float("inf"), float("-inf"), True, False, "bad", None, 0.0, -0.5):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "bad_weight")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                for row in st["deliberate"]["stage4_matrix"].values():
                    row["weighted_score"] = 8.0
                    for dinfo in row["dimensions"].values():
                        dinfo["mean"] = 8.0
                st["deliberate"]["adr"]["weights"] = {"feasibility": bad_w, "risk": 0.5}
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False, allow_nan=True), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"], repr(bad_w))
                self.assertIn("CHK-41-MATRIX-SENSITIVITY", rep["failures"], repr(bad_w))
                self.assertIn("CHK-44-GATE-A-ADR", rep["failures"], repr(bad_w))

        # 2. Corrupt dimensions[*]["mean"] -> fails BOTH CHK-41 & CHK-44
        for bad_mean in (float("nan"), float("inf"), float("-inf"), True, False, "bad", None):
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "bad_mean")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                for row in st["deliberate"]["stage4_matrix"].values():
                    row["weighted_score"] = 8.0
                    for dinfo in row["dimensions"].values():
                        dinfo["mean"] = 8.0
                st["deliberate"]["stage4_matrix"]["v2"]["dimensions"]["feasibility"]["mean"] = bad_mean
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False, allow_nan=True), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertFalse(rep["overall_pass"], repr(bad_mean))
                self.assertIn("CHK-41-MATRIX-SENSITIVITY", rep["failures"], repr(bad_mean))
                self.assertIn("CHK-44-GATE-A-ADR", rep["failures"], repr(bad_mean))

    def test_evaluator_hybrid_prefix_review_and_substitute_parsing(self):
        # Positive: hybrid run with baseline P4 chosen, jobs["hybrid/review/1"] & jobs["hybrid/review_substitute/1"] passing
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "hybrid_sub_ok", mode="hybrid", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "hybrid 基线方案 P4 满足约束"
            rev_1 = st["jobs"].pop("review/1")
            st["jobs"]["hybrid/review/1"] = rev_1
            st["jobs"]["hybrid/review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {
                    "member": "deepseek",
                    "value": {
                        "verdict": "pass",
                        "sha256": st["report_sha256"],
                        "reason": "替补复核通过",
                        "gate_b": st["deliberate"]["gate_b"],
                    },
                },
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

        # Negative 1: hybrid/review_substitute/1 blocks/fails V1 under seal -> CHK-42 & CHK-43 fail
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "hybrid_sub_fail", mode="hybrid", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            rev_1 = st["jobs"].pop("review/1")
            st["jobs"]["hybrid/review/1"] = rev_1
            st["jobs"]["hybrid/review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {
                    "member": "deepseek",
                    "value": {
                        "verdict": "block",
                        "sha256": st["report_sha256"],
                        "reason": "替补发现 V1 缺少压测数字",
                        "gate_b": {
                            **st["deliberate"]["gate_b"],
                            "V1": {"status": "fail", "evidence": "缺少压测数据"},
                        },
                    },
                },
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])

        # Negative 2: hybrid/review/1 + hybrid/review/2 repeat V1 fail + hybrid/review_substitute/1 sha mismatch -> CHK-42 & CHK-45 fail
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "hybrid_repeat_sha", mode="hybrid", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            fail_gb = {**st["deliberate"]["gate_b"], "V1": {"status": "fail", "evidence": "连续缺少压测数字"}}
            st["deliberate"]["gate_b"] = fail_gb
            st["deliberate"]["seal_status"] = "conditional_seal"
            st["deliberate"]["overridden_v_codes"] = ["V1"]
            st["deliberate"]["adr"].update({"residual_risk": "高", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
            st["jobs"].pop("review/1", None)
            st["review"]["round"] = 2
            st["review"]["verdict"] = "block"
            st["review"]["gate_b"] = fail_gb
            st["jobs"]["hybrid/review/1"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1 V1 失败", "gate_b": fail_gb}},
            }
            st["jobs"]["hybrid/review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "block", "sha256": st["report_sha256"], "reason": "R2 V1 再失败", "gate_b": fail_gb}},
            }
            st["jobs"]["hybrid/review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R1 ok", "gate_b": st["deliberate"]["gate_b"]}},
            }
            st["jobs"]["hybrid/review_substitute/2"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "block", "sha256": "0" * 64, "reason": "R2 bad sha", "gate_b": fail_gb}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])
            self.assertIn("CHK-45-SHA256", rep["failures"])

    def test_evaluator_multiround_review_substitute_recovery_and_unrecovered_failure(self):
        # Positive: round 1 review_substitute/1 revise + V2="fail", round 2 review_substitute/2 pass + seal -> overall_pass=True
        for use_hybrid in (False, True):
            prefix = "hybrid/" if use_hybrid else ""
            mode = "hybrid" if use_hybrid else "deliberate"
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / f"sub_recover_{mode}", mode=mode, gate="one_way")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                st["deliberate"]["shortlist"] = ["v2", "P4"]
                st["deliberate"]["recused_routes"] = ["P4"]
                st["deliberate"]["adr"]["chosen_id"] = "P4"
                st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
                gb_pass = st["deliberate"]["gate_b"]
                gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "第1轮缺少回滚步骤"}}
                st["review"]["round"] = 2
                st["jobs"].pop("review/1", None)
                st["jobs"][f"{prefix}review/1"] = {
                    "stage": "review",
                    "result": {"member": "claude", "value": {"verdict": "pass", "sha256": "0" * 64, "reason": "R1 仅评估其余路线", "gate_b": gb_pass}},
                }
                st["jobs"][f"{prefix}review/2"] = {
                    "stage": "review",
                    "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2 通过", "gate_b": gb_pass}},
                }
                st["jobs"][f"{prefix}review_substitute/1"] = {
                    "stage": "review_substitute",
                    "result": {"member": "deepseek", "value": {"verdict": "revise", "sha256": "0" * 64, "reason": "第1轮缺少回滚步骤", "gate_b": gb_fail_v2}},
                }
                st["jobs"][f"{prefix}review_substitute/2"] = {
                    "stage": "review_substitute",
                    "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "第2轮已补齐回滚步骤", "gate_b": gb_pass}},
                }
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                rep = evaluate_v2_run(d)
                self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

        # Negative 1: unrecovered round 2 (review_substitute/2 still revise/fail V3) under seal -> CHK-42 & CHK-43 fail
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "sub_unrecovered_fail", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            gb_pass = st["deliberate"]["gate_b"]
            gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "第1轮缺少回滚步骤"}}
            gb_fail_v3 = {**gb_pass, "V3": {"status": "fail", "evidence": "第2轮仍缺分歧追踪"}}
            st["review"]["round"] = 2
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2", "gate_b": gb_pass}},
            }
            st["jobs"]["review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "第1轮 V2 失败", "gate_b": gb_fail_v2}},
            }
            st["jobs"]["review_substitute/2"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "第2轮 V3 仍失败", "gate_b": gb_fail_v3}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])

        # Negative 2: round 1 failed/unverified and round 2 missing review_substitute/2 -> CHK-43 fails
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "sub_missing_r2", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            gb_pass = st["deliberate"]["gate_b"]
            st["review"]["round"] = 2
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2", "gate_b": gb_pass}},
            }
            st["jobs"]["review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R1 ok", "gate_b": gb_pass}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])

    def test_evaluator_cross_stream_consecutive_repeat_override_rejected(self):
        # Both cross-stream directions (review/1 -> review_substitute/2 and review_substitute/1 -> review/2)
        # failing the same V-code consecutively under conditional_seal must fail CHK-42-GATE-B.
        for direction in ("rev_to_sub", "sub_to_rev"):
            with self.subTest(direction=direction):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / direction, gate="one_way")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    st["deliberate"]["shortlist"] = ["v2", "P4"]
                    st["deliberate"]["recused_routes"] = ["P4"]
                    st["deliberate"]["adr"]["chosen_id"] = "P4"
                    st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
                    gb_pass = st["deliberate"]["gate_b"]
                    gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "缺少可验证回滚步骤"}}
                    st["deliberate"]["gate_b"] = gb_fail_v2
                    st["deliberate"]["seal_status"] = "conditional_seal"
                    st["deliberate"]["overridden_v_codes"] = ["V2"]
                    st["deliberate"]["adr"].update({"residual_risk": "中", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
                    st["review"]["round"] = 2
                    st["review"]["verdict"] = "pass" if direction == "rev_to_sub" else "revise"
                    st["review"]["gate_b"] = gb_pass if direction == "rev_to_sub" else gb_fail_v2
                    st["jobs"]["review/1"] = {
                        "stage": "review",
                        "result": {"member": "claude", "value": {
                            "verdict": "revise" if direction == "rev_to_sub" else "pass",
                            "sha256": st["report_sha256"],
                            "reason": "R1",
                            "gate_b": gb_fail_v2 if direction == "rev_to_sub" else gb_pass,
                        }},
                    }
                    st["jobs"]["review_substitute/1"] = {
                        "stage": "review_substitute",
                        "result": {"member": "deepseek", "value": {
                            "verdict": "pass" if direction == "rev_to_sub" else "revise",
                            "sha256": st["report_sha256"],
                            "reason": "R1 sub",
                            "gate_b": gb_pass if direction == "rev_to_sub" else gb_fail_v2,
                        }},
                    }
                    st["jobs"]["review/2"] = {
                        "stage": "review",
                        "result": {"member": "claude", "value": {
                            "verdict": "pass" if direction == "rev_to_sub" else "revise",
                            "sha256": st["report_sha256"],
                            "reason": "R2",
                            "gate_b": gb_pass if direction == "rev_to_sub" else gb_fail_v2,
                        }},
                    }
                    st["jobs"]["review_substitute/2"] = {
                        "stage": "review_substitute",
                        "result": {"member": "deepseek", "value": {
                            "verdict": "revise" if direction == "rev_to_sub" else "pass",
                            "sha256": st["report_sha256"],
                            "reason": "R2 sub",
                            "gate_b": gb_fail_v2 if direction == "rev_to_sub" else gb_pass,
                        }},
                    }
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"], direction)
                    self.assertIn("CHK-42-GATE-B", rep["failures"], direction)

    def test_evaluator_delib_review_substitute_metadata_cannot_mask_missing_round2(self):
        # delib["review_substitute"] metadata without gate_b/verdict (or bare string) must NOT satisfy sub_ran
        # when review.round == 2 and numbered review_substitute/1 exists without review_substitute/2.
        for meta_sub in ({"member": "deepseek", "route": "P4"}, "deepseek"):
            with self.subTest(meta_sub=meta_sub):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / "sub_meta_mask", gate="one_way")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    st["deliberate"]["shortlist"] = ["v2", "P4"]
                    st["deliberate"]["recused_routes"] = ["P4"]
                    st["deliberate"]["adr"]["chosen_id"] = "P4"
                    st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
                    st["deliberate"]["review_substitute"] = meta_sub
                    gb_pass = st["deliberate"]["gate_b"]
                    st["review"]["round"] = 2
                    st["jobs"]["review/2"] = {
                        "stage": "review",
                        "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2", "gate_b": gb_pass}},
                    }
                    st["jobs"]["review_substitute/1"] = {
                        "stage": "review_substitute",
                        "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R1 ok", "gate_b": gb_pass}},
                    }
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"])
                    self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])

    def test_evaluator_chk45_checks_unnumbered_review_substitute_sha256_alongside_numbered_review(self):
        # Negative: unnumbered review_substitute/P4 (with or without hybrid/ prefix) having bad sha256
        # alongside numbered review/1 must fail CHK-45-SHA256.
        for mode, prefix in (("hybrid", "hybrid/"), ("deliberate", "")):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / f"sha_sub_{mode}", mode=mode, gate="one_way")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    st["deliberate"]["shortlist"] = ["v2", "P4"]
                    st["deliberate"]["recused_routes"] = ["P4"]
                    st["deliberate"]["adr"]["chosen_id"] = "P4"
                    st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
                    rev_1 = st["jobs"].pop("review/1")
                    st["jobs"][f"{prefix}review/1"] = rev_1
                    st["jobs"][f"{prefix}review_substitute/P4"] = {
                        "stage": "review_substitute",
                        "result": {
                            "member": "deepseek",
                            "value": {
                                "verdict": "pass",
                                "sha256": "0" * 64,
                                "reason": "bad sha",
                                "gate_b": st["deliberate"]["gate_b"],
                            },
                        },
                    }
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"])
                    self.assertIn("CHK-45-SHA256", rep["failures"])

        # Positive: matching sha256 on hybrid/review_substitute/P4 + hybrid/review/2 (ignoring stale hybrid/review/1) passes
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "sha_sub_ok", mode="hybrid", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            gb_pass = st["deliberate"]["gate_b"]
            st["jobs"].pop("review/1", None)
            st["review"]["round"] = 2
            st["jobs"]["hybrid/review/1"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": "0" * 64, "reason": "stale R1", "gate_b": gb_pass}},
            }
            st["jobs"]["hybrid/review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2 ok", "gate_b": gb_pass}},
            }
            st["jobs"]["hybrid/review_substitute/P4"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "sub ok", "gate_b": gb_pass}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

    def test_evaluator_chk43_rejects_metadata_only_delib_review_substitute_and_requires_executed_payload(self):
        # Negative 1: 0 review_substitute/* jobs + metadata-only delib["review_substitute"] -> CHK-43 fails
        for meta_sub in ("deepseek", {"member": "deepseek"}, {"member": "deepseek", "verdict": "pass"}):
            with self.subTest(meta_sub=meta_sub):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / "zero_sub_jobs", gate="one_way")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    st["deliberate"]["shortlist"] = ["v2", "P4"]
                    st["deliberate"]["recused_routes"] = ["P4"]
                    st["deliberate"]["adr"]["chosen_id"] = "P4"
                    st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
                    st["deliberate"]["review_substitute"] = meta_sub
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"])
                    self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])

        # Negative 2: review.round == 2, review_substitute/1 failed, review_substitute/2 missing,
        # and delib["review_substitute"] even with gate_b dict must NOT mask missing review_substitute/2
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "sub_missing_r2_fallback", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            gb_pass = st["deliberate"]["gate_b"]
            gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "R1 缺少回滚步骤"}}
            st["deliberate"]["review_substitute"] = {"member": "deepseek", "verdict": "pass", "gate_b": gb_pass}
            st["review"]["round"] = 2
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2", "gate_b": gb_pass}},
            }
            st["jobs"]["review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1 fail", "gate_b": gb_fail_v2}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])

        # Positive: executed review_substitute/2 with valid gate_b passes
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "sub_r2_ok", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            gb_pass = st["deliberate"]["gate_b"]
            gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "R1 缺少回滚步骤"}}
            st["review"]["round"] = 2
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2", "gate_b": gb_pass}},
            }
            st["jobs"]["review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1 fail", "gate_b": gb_fail_v2}},
            }
            st["jobs"]["review_substitute/2"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2 ok", "gate_b": gb_pass}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

    def test_evaluator_chk42_cross_seat_consecutive_v1_override_and_recovery(self):
        # Negative: both cross-seat directions (review/1 -> review_substitute/2 and review_substitute/1 -> review/2)
        # failing V1 consecutively under conditional_seal (with matching review.gate_b / review.verdict) must fail CHK-42-GATE-B.
        for direction in ("rev_to_sub", "sub_to_rev"):
            with self.subTest(direction=direction):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / f"cross_{direction}", gate="one_way")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    st["deliberate"]["shortlist"] = ["v2", "P4"]
                    st["deliberate"]["recused_routes"] = ["P4"]
                    st["deliberate"]["adr"]["chosen_id"] = "P4"
                    st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
                    gb_pass = st["deliberate"]["gate_b"]
                    gb_fail_v1 = {**gb_pass, "V1": {"status": "fail", "evidence": "缺少基线压测数据"}}
                    st["deliberate"]["gate_b"] = gb_fail_v1
                    st["deliberate"]["seal_status"] = "conditional_seal"
                    st["deliberate"]["overridden_v_codes"] = ["V1"]
                    st["deliberate"]["adr"].update({"residual_risk": "中", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
                    st["review"]["round"] = 2
                    st["review"]["verdict"] = "pass" if direction == "rev_to_sub" else "block"
                    st["review"]["gate_b"] = gb_pass if direction == "rev_to_sub" else gb_fail_v1
                    st["jobs"]["review/1"] = {
                        "stage": "review",
                        "result": {"member": "claude", "value": {
                            "verdict": "revise" if direction == "rev_to_sub" else "pass",
                            "sha256": st["report_sha256"],
                            "reason": "R1",
                            "gate_b": gb_fail_v1 if direction == "rev_to_sub" else gb_pass,
                        }},
                    }
                    st["jobs"]["review_substitute/1"] = {
                        "stage": "review_substitute",
                        "result": {"member": "deepseek", "value": {
                            "verdict": "pass" if direction == "rev_to_sub" else "revise",
                            "sha256": st["report_sha256"],
                            "reason": "R1 sub",
                            "gate_b": gb_pass if direction == "rev_to_sub" else gb_fail_v1,
                        }},
                    }
                    st["jobs"]["review/2"] = {
                        "stage": "review",
                        "result": {"member": "claude", "value": {
                            "verdict": "pass" if direction == "rev_to_sub" else "block",
                            "sha256": st["report_sha256"],
                            "reason": "R2",
                            "gate_b": gb_pass if direction == "rev_to_sub" else gb_fail_v1,
                        }},
                    }
                    st["jobs"]["review_substitute/2"] = {
                        "stage": "review_substitute",
                        "result": {"member": "deepseek", "value": {
                            "verdict": "block" if direction == "rev_to_sub" else "pass",
                            "sha256": st["report_sha256"],
                            "reason": "R2 sub",
                            "gate_b": gb_fail_v1 if direction == "rev_to_sub" else gb_pass,
                        }},
                    }
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"], direction)
                    self.assertIn("CHK-42-GATE-B", rep["failures"], direction)

        # Positive: review/1 fails V1, round 2 both review/2 and review_substitute/2 pass V1 -> passes
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "cross_recover", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            gb_pass = st["deliberate"]["gate_b"]
            gb_fail_v1 = {**gb_pass, "V1": {"status": "fail", "evidence": "R1 缺少压测数据"}}
            st["review"]["round"] = 2
            st["jobs"]["review/1"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1", "gate_b": gb_fail_v1}},
            }
            st["jobs"]["review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R1 sub", "gate_b": gb_pass}},
            }
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2", "gate_b": gb_pass}},
            }
            st["jobs"]["review_substitute/2"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2 sub", "gate_b": gb_pass}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

    def test_evaluator_stage4_matrix_row_weights_validated_when_present(self):
        bad_row_weights = (
            {},
            "bad",
            [],
            {"feasibility": float("nan"), "risk": 0.5},
            {"feasibility": float("inf"), "risk": 0.5},
            {"feasibility": float("-inf"), "risk": 0.5},
            {"feasibility": True, "risk": 0.5},
            {"feasibility": False, "risk": 0.5},
            {"feasibility": "bad", "risk": 0.5},
            {"feasibility": None, "risk": 0.5},
            {"feasibility": 0.0, "risk": 0.5},
            {"feasibility": -0.5, "risk": 0.5},
        )
        for bad_rw in bad_row_weights:
            with self.subTest(bad_rw=bad_rw):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / "row_weights")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    st["deliberate"]["stage4_matrix"]["v2"]["weights"] = bad_rw
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False, allow_nan=True), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"], repr(bad_rw))
                    self.assertIn("CHK-41-MATRIX-SENSITIVITY", rep["failures"], repr(bad_rw))
                    self.assertIn("CHK-44-GATE-A-ADR", rep["failures"], repr(bad_rw))

        # Positive: valid non-empty finite positive weights dict on stage4_matrix row passes
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "row_weights_ok")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["stage4_matrix"]["v2"]["weights"] = {"feasibility": 0.5, "risk": 0.5}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

    def test_evaluator_chk45_rejects_none_or_missing_sha256_on_review_and_substitute(self):
        # 1. review_substitute/1 with sha256: None -> CHK-45-SHA256 fails
        # 2. review_substitute/1 with missing sha256 -> CHK-45-SHA256 fails
        for mode_case in ("none", "missing"):
            with self.subTest(mode_case=mode_case):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / f"sub_sha_{mode_case}", gate="one_way")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    st["deliberate"]["shortlist"] = ["v2", "P4"]
                    st["deliberate"]["recused_routes"] = ["P4"]
                    st["deliberate"]["adr"]["chosen_id"] = "P4"
                    st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
                    sub_val = {"verdict": "pass", "reason": "ok", "gate_b": st["deliberate"]["gate_b"]}
                    if mode_case == "none":
                        sub_val["sha256"] = None
                    st["jobs"]["review_substitute/1"] = {
                        "stage": "review_substitute",
                        "result": {"member": "deepseek", "value": sub_val},
                    }
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"], mode_case)
                    self.assertIn("CHK-45-SHA256", rep["failures"], mode_case)

        # 3. review/1 with sha256: None when state["review"] is None -> CHK-45-SHA256 fails
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "rev_none_sha", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            st["review"] = None
            st["jobs"]["review/1"]["result"]["value"]["sha256"] = None
            st["jobs"]["review_substitute/1"] = {
                "stage": "review_substitute",
                "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": None, "reason": "ok", "gate_b": st["deliberate"]["gate_b"]}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-45-SHA256", rep["failures"])

    def test_evaluator_chk43_rejects_delib_review_substitute_gate_b_when_zero_sub_jobs_exist(self):
        # 0 review_substitute/* jobs + delib["review_substitute"] carrying gate_b must NOT satisfy sub_ran
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "jobless_sub_meta", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["adr"]["chosen_id"] = "P4"
            st["deliberate"]["adr"]["deviation_rationale"] = "选用 P4"
            st["review"]["round"] = 2
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2", "gate_b": st["deliberate"]["gate_b"]}},
            }
            st["deliberate"]["review_substitute"] = {
                "member": "deepseek", "route": "P4", "verdict": "pass", "gate_b": st["deliberate"]["gate_b"],
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep["failures"])

    def test_evaluator_chk42_empty_intermediate_gate_b_does_not_false_positive_repeat_override(self):
        # review/1 (V2 fail) -> review/2 (verdict=pass, gate_b={}) -> review/3 (V2 fail)
        # Must fail gate_b_complete=False (not falsely pair R1 & R3 as repeat_override=True).
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "empty_mid_gb", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            gb_pass = st["deliberate"]["gate_b"]
            gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "缺少回滚细节"}}
            st["deliberate"]["gate_b"] = gb_fail_v2
            st["deliberate"]["seal_status"] = "conditional_seal"
            st["deliberate"]["overridden_v_codes"] = ["V2"]
            st["deliberate"]["adr"].update({"residual_risk": "低", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
            st["review"] = {"member": "claude", "round": 3, "verdict": "revise", "sha256": st["report_sha256"], "gate_b": gb_fail_v2}
            st["jobs"]["review/1"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1 V2 fail", "gate_b": gb_fail_v2}},
            }
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2 empty gb", "gate_b": {}}},
            }
            st["jobs"]["review/3"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R3 V2 fail", "gate_b": gb_fail_v2}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])
            chk42 = next(c for c in rep["checks"] if c["id"] == "CHK-42-GATE-B")
            self.assertIn("gate_b_complete=False", chk42["detail"])
            self.assertIn("repeat_override=False", chk42["detail"])

    def test_evaluator_chk42_r1_plain_revise_then_r2_first_override_allowed_vs_r1_override_rejected(self):
        # (a) Engine _run_stage4_loop(): R1 plain revise (seal_intent="seal", V2="fail") -> R2 1st conditional_seal (V2="fail", override_v_codes=["V2"])
        # must complete as conditional_seal AND pass evaluate_v2_run() CHK-42-GATE-B.
        if not _has_v2():
            self.skipTest("V2-Core not implemented")
        import team_deliberate
        import team_engine

        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "probe1e_engine", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            req = json.loads((d / "request.json").read_text(encoding="utf-8"))
            req["host_initiator"] = False
            req["initiator"] = "codex"
            req["members"] = ["codex", "deepseek", "qoder", "claude"]
            st["jobs"].pop("review/1", None)
            st.pop("review", None)
            st.pop("seal", None)
            st["phase"] = "running"
            delib = st["deliberate"]
            delib["frozen"] = {
                "decision_question": req["topic"],
                "hard_constraints": ["C1"],
                "scoring_dims": [{"name": "feasibility", "desc": "d"}, {"name": "risk", "desc": "d"}],
                "weights": {"feasibility": 0.5, "risk": 0.5},
                "gate": "one_way",
                "revisit_triggers": ["p99 > 300ms"],
            }
            delib["stage4_analysis"] = {
                "top1": "v2",
                "hard_constraint_screen": {"passed": ["v2", "P1", "P4"], "failed": []},
                "matrix": delib["stage4_matrix"],
                "weights": {"feasibility": 0.5, "risk": 0.5},
                "sensitivity": {"perturbation_pct": 20, "rank_stable": True, "summary": delib["weight_sensitivity"]},
                "missing_evidence": [],
                "open_disagreements": delib["open_disagreements"],
            }
            delib["proposals"] = {
                "P1": {"title": "P1", "core_mechanism": "m1", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "P2": {"title": "P2", "core_mechanism": "m2", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "P3": {"title": "P3", "core_mechanism": "m3", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "V2": {"title": "V2", "core_mechanism": "m4", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
            }
            delib["stage3"]["v2_id"] = "V2"
            delib["stage3"]["v2_retained"] = True
            delib["lineage"]["V2"] = delib["lineage"].pop("v2")
            delib["stage4_matrix"]["V2"] = delib["stage4_matrix"].pop("v2")
            delib["stage4_analysis"]["matrix"] = delib["stage4_matrix"]
            delib["stage4_analysis"]["top1"] = "V2"
            delib["shortlist"] = ["V2", "P2"]
            delib["matrix_top1"] = "V2"
            delib["adr"]["chosen_id"] = "V2"
            delib["adr"]["matrix_top1"] = "V2"
            delib["overridden_v_codes"] = []
            delib.pop("seal_status", None)
            (d / "request.json").write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")

            adr_md = "# ADR\n\n第1轮普通退修后，第2轮对 V2 实施一次性条件豁免。\n"
            adr_sha = hashlib.sha256(adr_md.encode("utf-8")).hexdigest()
            gb_pass = {vc: {"status": "pass", "evidence": "核验完整"} for vc in V_CODES}
            gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "缺少分段回滚演练记录"}}

            t = team_engine.Team(d, req, st)
            t.s["budget"]["total_calls"] = 12
            t.s["budget"]["calls_used"] = 12
            delib["budget"]["total_calls"] = 12
            delib["budget"]["calls_used"] = 12
            t.jobs["synthesize/1"] = {
                "stage": "synthesize",
                "result": {"member": "codex", "value": {
                    "chosen_route": "V2", "seal_intent": "seal",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                    "open_disagreements": delib["open_disagreements"],
                    "rollback_plan": "立即切回旧库", "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": adr_md,
                }},
            }
            t.jobs["review/1"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {
                    "verdict": "revise", "sha256": adr_sha, "reason": "R1 V2 缺演练记录",
                    "gate_b": gb_fail_v2, "finding": {"issue": "V2 缺演练", "change": "补充或豁免"},
                }},
            }
            t.jobs["synthesize/2"] = {
                "stage": "synthesize",
                "result": {"member": "codex", "value": {
                    "chosen_route": "V2", "seal_intent": "conditional_seal", "override": True,
                    "override_v_codes": ["V2"], "residual_risk": "待上线后补演练",
                    "owner": "codex", "reopen_trigger": "上线 7 天未补演练",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                    "open_disagreements": delib["open_disagreements"],
                    "rollback_plan": "立即切回旧库", "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": adr_md,
                }},
            }
            t.jobs["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {
                    "verdict": "revise", "sha256": adr_sha, "reason": "R2 V2 仍待演练",
                    "gate_b": gb_fail_v2, "finding": {"issue": "V2 仍缺演练", "change": "补演练"},
                }},
            }
            with patch.object(t, "submit", side_effect=lambda k, stg, mems, data, **kw: t.jobs.setdefault(k, {"stage": stg, "pending": data, "attempts": []})):
                mid_state = team_deliberate._run_stage4_loop(
                    t, delib, synth_base_builder=lambda rnd, prev: {"round": rnd, "previous_review": prev},
                )
            self.assertIsNone(mid_state)
            self.assertEqual(delib["seal_status"], "conditional_seal")
            self.assertEqual(delib["overridden_v_codes"], ["V2"])
            self.assertEqual(delib["stage4_round_outcomes"]["1"]["action"], "revise")
            self.assertEqual(delib["stage4_round_outcomes"]["2"]["action"], "seal")
            t.jobs["seal"]["result"] = {
                "member": "codex", "session": "codex-s", "token": "tok-1",
                "value": {
                    "publish": True, "sha256": adr_sha, "seal_type": "conditional_seal",
                    "override": True, "override_v_codes": ["V2"],
                },
            }
            res_state = team_deliberate._run_stage4_loop(
                t, delib, synth_base_builder=lambda rnd, prev: {"round": rnd, "previous_review": prev},
            )
            self.assertEqual(res_state["phase"], "completed")
            self.assertEqual(res_state["deliberate"]["seal_status"], "conditional_seal")
            self.assertEqual(res_state["deliberate"]["overridden_v_codes"], ["V2"])
            (d / "status.json").write_text(json.dumps(res_state, ensure_ascii=False), encoding="utf-8")
            (d / "discussion.md").write_text(team_deliberate.render_deliberate_discussion(res_state, req), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

        # (b) R1 conditional_seal(V2="fail", override_v_codes=["V2"]) -> R2 V2="fail" across review or review_substitute
        # must still FAIL CHK-42-GATE-B!
        for cross_stream in (False, True):
            with self.subTest(cross_stream=cross_stream):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / f"r1_ov_{cross_stream}", gate="one_way")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    gb_pass = st["deliberate"]["gate_b"]
                    gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "缺少回滚演练记录"}}
                    st["deliberate"]["gate_b"] = gb_fail_v2
                    st["deliberate"]["seal_status"] = "conditional_seal"
                    st["deliberate"]["overridden_v_codes"] = ["V2"]
                    st["deliberate"]["stage4_round_outcomes"] = {"1": {"action": "revise", "payload": {"failed_v_codes": ["V2"]}}}
                    st["deliberate"]["adr"].update({"residual_risk": "中", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
                    st["review"] = {"member": "claude", "round": 2, "verdict": "block", "sha256": st["report_sha256"], "gate_b": gb_fail_v2}
                    st["jobs"]["synthesize/1"] = {
                        "stage": "synthesize",
                        "result": {"member": "codex", "value": {
                            "chosen_route": "v2", "seal_intent": "conditional_seal", "override": True, "override_v_codes": ["V2"],
                        }},
                    }
                    st["jobs"]["review/1"] = {
                        "stage": "review",
                        "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1 V2 fail", "gate_b": gb_fail_v2}},
                    }
                    st["jobs"]["synthesize/2"] = {
                        "stage": "synthesize",
                        "result": {"member": "codex", "value": {
                            "chosen_route": "v2", "seal_intent": "conditional_seal", "override": True, "override_v_codes": ["V2"],
                        }},
                    }
                    if cross_stream:
                        st["deliberate"]["shortlist"] = ["v2", "P4"]
                        st["deliberate"]["recused_routes"] = ["P4"]
                        st["deliberate"]["adr"]["chosen_id"] = "P4"
                        st["deliberate"]["adr"]["deviation_rationale"] = "选 P4"
                        st["review"]["verdict"] = "pass"
                        st["review"]["gate_b"] = gb_pass
                        st["jobs"]["review/2"] = {
                            "stage": "review",
                            "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2 ok", "gate_b": gb_pass}},
                        }
                        st["jobs"]["review_substitute/1"] = {
                            "stage": "review_substitute",
                            "result": {"member": "deepseek", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R1 sub ok", "gate_b": gb_pass}},
                        }
                        st["jobs"]["review_substitute/2"] = {
                            "stage": "review_substitute",
                            "result": {"member": "deepseek", "value": {"verdict": "block", "sha256": st["report_sha256"], "reason": "R2 sub V2 fail", "gate_b": gb_fail_v2}},
                        }
                    else:
                        st["jobs"]["review/2"] = {
                            "stage": "review",
                            "result": {"member": "claude", "value": {"verdict": "block", "sha256": st["report_sha256"], "reason": "R2 V2 fail", "gate_b": gb_fail_v2}},
                        }
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"])
                    self.assertIn("CHK-42-GATE-B", rep["failures"])

    def test_evaluator_chk42_intermediate_null_review_result_or_value_fails(self):
        # Iter 5 Challenge 1: review/1 (V2 fail) -> review/2 (result=None or value=None) -> review/3 (V2 fail)
        # MUST NOT insert an empty round_fails[2] = set() that masks consecutive pairing, and MUST fail gate_b_complete!
        for case_name, mid_job in (
            ("result_none", {"stage": "review", "result": None}),
            ("value_none", {"stage": "review", "result": {"member": "claude", "value": None}}),
            ("sub_value_none", {"stage": "review_substitute", "result": {"member": "deepseek", "value": None}}),
        ):
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    d = build_synthetic_v2_run(Path(tmp) / f"null_mid_{case_name}", gate="one_way")
                    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                    gb_pass = st["deliberate"]["gate_b"]
                    gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "缺少回滚演练记录"}}
                    st["deliberate"]["gate_b"] = gb_fail_v2
                    st["deliberate"]["seal_status"] = "conditional_seal"
                    st["deliberate"]["overridden_v_codes"] = ["V2"]
                    st["deliberate"]["adr"].update({"residual_risk": "低", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
                    st["review"] = {"member": "claude", "round": 3, "verdict": "revise", "sha256": st["report_sha256"], "gate_b": gb_fail_v2}
                    st["jobs"]["review/1"] = {
                        "stage": "review",
                        "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1 V2 fail", "gate_b": gb_fail_v2}},
                    }
                    mid_key = "review_substitute/2" if case_name == "sub_value_none" else "review/2"
                    st["jobs"][mid_key] = mid_job
                    st["jobs"]["review/3"] = {
                        "stage": "review",
                        "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R3 V2 fail", "gate_b": gb_fail_v2}},
                    }
                    (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                    rep = evaluate_v2_run(d)
                    self.assertFalse(rep["overall_pass"])
                    self.assertIn("CHK-42-GATE-B", rep["failures"])
                    chk42 = next(c for c in rep["checks"] if c["id"] == "CHK-42-GATE-B")
                    self.assertIn("gate_b_complete=False", chk42["detail"])
                    self.assertIn("repeat_override=True", chk42["detail"])

    def test_evaluator_and_engine_align_on_2f_contradictory_override_and_2g_mismatched_r1_override(self):
        # Iter 5 Challenge 3 (2f & 2g):
        # 2f: accept_deliberate("synthesize") rejects seal_intent="seal" + override=False + non-empty override_v_codes
        #     (and conditional_seal + override=False), while allowing empty override_v_codes=[].
        # 2g: R1 conditional_seal(override_v_codes=["V1"]) when review/1 fails V2 -> R2 conditional_seal(override_v_codes=["V2"])
        #     when review/2 fails V2 MUST block in engine AND fail CHK-42-GATE-B in evaluate_v2_run().
        if not _has_v2():
            self.skipTest("V2-Core not implemented")
        import team_deliberate
        import team_engine

        synth_data = {
            "gate": "one_way",
            "stage4_analysis": {"top1": "V2"},
            "proposals": {"V2": {}, "P2": {}},
            "open_disagreements": [],
        }
        base_synth = {
            "chosen_route": "V2",
            "seal_intent": "seal",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
            "open_disagreements": [],
            "rollback_plan": "立即切回旧库",
            "revisit_triggers": ["p99 > 300ms"],
            "adr_markdown": "# ADR\n\n测试正文。\n",
        }
        with self.assertRaises(team_engine.SchemaError) as err_2f:
            team_deliberate.accept_deliberate(
                "synthesize",
                json.dumps({**base_synth, "override": False, "override_v_codes": ["V2"]}, ensure_ascii=False),
                synth_data,
            )
        self.assertIn("override_v_codes", err_2f.exception.invalid_fields)

        with self.assertRaises(team_engine.SchemaError) as err_cond_false:
            team_deliberate.accept_deliberate(
                "synthesize",
                json.dumps({
                    **base_synth,
                    "seal_intent": "conditional_seal",
                    "override": False,
                    "override_v_codes": ["V2"],
                    "residual_risk": "低",
                    "owner": "codex",
                    "reopen_trigger": "7天复测",
                }, ensure_ascii=False),
                synth_data,
            )
        self.assertIn("override", err_cond_false.exception.invalid_fields)

        ok_empty = team_deliberate.accept_deliberate(
            "synthesize",
            json.dumps({**base_synth, "override": False, "override_v_codes": []}, ensure_ascii=False),
            synth_data,
        )
        self.assertEqual(ok_empty["seal_intent"], "seal")
        self.assertEqual(ok_empty["override_v_codes"], [])

        # 2g: Engine _run_stage4_loop() must reject R2 second override attempt after R1 attempted override on V1 while V2 failed
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "probe_2g_engine", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            req = json.loads((d / "request.json").read_text(encoding="utf-8"))
            req["host_initiator"] = False
            req["initiator"] = "codex"
            req["members"] = ["codex", "deepseek", "qoder", "claude"]
            st["jobs"].pop("review/1", None)
            st.pop("review", None)
            st.pop("seal", None)
            st["phase"] = "running"
            delib = st["deliberate"]
            delib["frozen"] = {
                "decision_question": req["topic"],
                "hard_constraints": ["C1"],
                "scoring_dims": [{"name": "feasibility", "desc": "d"}, {"name": "risk", "desc": "d"}],
                "weights": {"feasibility": 0.5, "risk": 0.5},
                "gate": "one_way",
                "revisit_triggers": ["p99 > 300ms"],
            }
            delib["proposals"] = {
                "P1": {"title": "P1", "core_mechanism": "m1", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "P2": {"title": "P2", "core_mechanism": "m2", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "P3": {"title": "P3", "core_mechanism": "m3", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "V2": {"title": "V2", "core_mechanism": "m4", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
            }
            delib["stage3"]["v2_id"] = "V2"
            delib["stage3"]["v2_retained"] = True
            delib["lineage"]["V2"] = delib["lineage"].pop("v2")
            delib["stage4_matrix"]["V2"] = delib["stage4_matrix"].pop("v2")
            delib["stage4_analysis"] = {
                "top1": "V2",
                "hard_constraint_screen": {"passed": ["V2", "P1", "P4"], "failed": []},
                "matrix": delib["stage4_matrix"],
                "weights": {"feasibility": 0.5, "risk": 0.5},
                "sensitivity": {"perturbation_pct": 20, "rank_stable": True, "summary": delib["weight_sensitivity"]},
                "missing_evidence": [],
                "open_disagreements": delib["open_disagreements"],
            }
            delib["shortlist"] = ["V2", "P2"]
            delib["matrix_top1"] = "V2"
            delib["adr"]["chosen_id"] = "V2"
            delib["adr"]["matrix_top1"] = "V2"
            delib["overridden_v_codes"] = []
            delib.pop("seal_status", None)

            adr_md = "# ADR 2g\n\nR1 尝试豁免 V1，R2 再次尝试豁免 V2。\n"
            adr_sha = hashlib.sha256(adr_md.encode("utf-8")).hexdigest()
            gb_pass = {vc: {"status": "pass", "evidence": "核验完整"} for vc in V_CODES}
            gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "缺少分段回滚演练记录"}}

            t = team_engine.Team(d, req, st)
            t.s["budget"]["total_calls"] = 12
            t.s["budget"]["calls_used"] = 12
            delib["budget"]["total_calls"] = 12
            delib["budget"]["calls_used"] = 12
            t.jobs["synthesize/1"] = {
                "stage": "synthesize",
                "result": {"member": "codex", "value": {
                    "chosen_route": "V2", "seal_intent": "conditional_seal", "override": True,
                    "override_v_codes": ["V1"], "residual_risk": "R1 风险",
                    "owner": "codex", "reopen_trigger": "7天复测",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                    "open_disagreements": delib["open_disagreements"],
                    "rollback_plan": "立即切回旧库", "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": adr_md,
                }},
            }
            t.jobs["review/1"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {
                    "verdict": "revise", "sha256": adr_sha, "reason": "R1 V2 缺演练",
                    "gate_b": gb_fail_v2, "finding": {"issue": "V2 缺演练", "change": "补演练"},
                }},
            }
            t.jobs["synthesize/2"] = {
                "stage": "synthesize",
                "result": {"member": "codex", "value": {
                    "chosen_route": "V2", "seal_intent": "conditional_seal", "override": True,
                    "override_v_codes": ["V2"], "residual_risk": "R2 风险",
                    "owner": "codex", "reopen_trigger": "7天复测",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                    "open_disagreements": delib["open_disagreements"],
                    "rollback_plan": "立即切回旧库", "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": adr_md,
                }},
            }
            t.jobs["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {
                    "verdict": "revise", "sha256": adr_sha, "reason": "R2 V2 仍缺演练",
                    "gate_b": gb_fail_v2, "finding": {"issue": "V2 仍缺演练", "change": "补演练"},
                }},
            }
            with self.assertRaises(team_engine.Blocked) as blk_ctx:
                team_deliberate._run_stage4_loop(
                    t, delib, synth_base_builder=lambda rnd, prev: {"round": rnd, "previous_review": prev},
                )
            self.assertEqual(blk_ctx.exception.category, "dispute")
            self.assertEqual(delib["overridden_v_codes"], ["V1"])

        # Synthetic completed 2g run must also fail CHK-42-GATE-B in evaluate_v2_run()
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "probe_2g_eval", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            gb_pass = st["deliberate"]["gate_b"]
            gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "缺少分段回滚演练记录"}}
            st["deliberate"]["gate_b"] = gb_fail_v2
            st["deliberate"]["seal_status"] = "conditional_seal"
            st["deliberate"]["overridden_v_codes"] = ["V2"]
            st["deliberate"]["adr"].update({"residual_risk": "中", "owner": "antigravity", "reopen_trigger": "p99 > 300ms"})
            st["review"] = {"member": "claude", "round": 2, "verdict": "revise", "sha256": st["report_sha256"], "gate_b": gb_fail_v2}
            st["jobs"]["synthesize/1"] = {
                "stage": "synthesize",
                "result": {"member": "codex", "value": {
                    "chosen_route": "v2", "seal_intent": "conditional_seal", "override": True, "override_v_codes": ["V1"],
                }},
            }
            st["jobs"]["review/1"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1 V2 fail", "gate_b": gb_fail_v2}},
            }
            st["jobs"]["synthesize/2"] = {
                "stage": "synthesize",
                "result": {"member": "codex", "value": {
                    "chosen_route": "v2", "seal_intent": "conditional_seal", "override": True, "override_v_codes": ["V2"],
                }},
            }
            st["jobs"]["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R2 V2 fail", "gate_b": gb_fail_v2}},
            }
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep["failures"])

    def test_evaluator_deferred_parity_after_mismatched_override_deviation_and_unblock_conditions(self):
        # Probes 2a, 2b, 2c (6b):
        # 2a: R1 mismatched conditional_seal(ov=["V1"]) when V2 fails -> R2 deferred clears overridden_v_codes and passes CHK-42/44.
        # 2b: deferred ADR with non-top1 chosen_route & empty deviation_rationale passes CHK-44-GATE-A-ADR.
        # 2c (6b): deferred ADR with chosen_route set but missing/empty unblock_conditions MUST fail CHK-44-GATE-A-ADR.
        if not _has_v2():
            self.skipTest("V2-Core not implemented")
        import team_deliberate
        import team_engine

        # Probe 2a + 2b: engine -> evaluate_v2_run() parity
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "probe_2a_2b", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            req = json.loads((d / "request.json").read_text(encoding="utf-8"))
            req["host_initiator"] = False
            req["initiator"] = "codex"
            req["members"] = ["codex", "deepseek", "qoder", "claude"]
            st["jobs"].pop("review/1", None)
            st.pop("review", None)
            st.pop("seal", None)
            st["phase"] = "running"
            delib = st["deliberate"]
            delib["frozen"] = {
                "decision_question": req["topic"],
                "hard_constraints": ["C1"],
                "scoring_dims": [{"name": "feasibility", "desc": "d"}, {"name": "risk", "desc": "d"}],
                "weights": {"feasibility": 0.5, "risk": 0.5},
                "gate": "one_way",
                "revisit_triggers": ["p99 > 300ms"],
            }
            delib["proposals"] = {
                "P1": {"title": "P1", "core_mechanism": "m1", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "P2": {"title": "P2", "core_mechanism": "m2", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "P3": {"title": "P3", "core_mechanism": "m3", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
                "V2": {"title": "V2", "core_mechanism": "m4", "alternatives_considered": [{"name": "A", "rejection_reason": "r"}]},
            }
            delib["stage3"]["v2_id"] = "V2"
            delib["stage3"]["v2_retained"] = True
            delib["lineage"]["V2"] = delib["lineage"].pop("v2")
            delib["stage4_matrix"]["V2"] = delib["stage4_matrix"].pop("v2")
            delib["stage4_analysis"] = {
                "top1": "V2",
                "hard_constraint_screen": {"passed": ["V2", "P1", "P4"], "failed": []},
                "matrix": delib["stage4_matrix"],
                "weights": {"feasibility": 0.5, "risk": 0.5},
                "sensitivity": {"perturbation_pct": 20, "rank_stable": True, "summary": delib["weight_sensitivity"]},
                "missing_evidence": [],
                "open_disagreements": delib["open_disagreements"],
            }
            delib["shortlist"] = ["V2", "P2"]
            delib["matrix_top1"] = "V2"
            delib["overridden_v_codes"] = []
            delib.pop("seal_status", None)

            adr_r1 = "# ADR R1\n\n尝试豁免 V1。\n"
            adr_r2 = "# ADR R2 Deferred\n\n暂缓采纳，等待现网基线补证。\n"
            sha_r1 = hashlib.sha256(adr_r1.encode("utf-8")).hexdigest()
            sha_r2 = hashlib.sha256(adr_r2.encode("utf-8")).hexdigest()
            gb_pass = {vc: {"status": "pass", "evidence": "核验完整"} for vc in V_CODES}
            gb_fail_v2 = {**gb_pass, "V2": {"status": "fail", "evidence": "缺少回滚演练记录"}}

            t = team_engine.Team(d, req, st)
            t.s["budget"]["total_calls"] = 12
            t.s["budget"]["calls_used"] = 12
            delib["budget"]["total_calls"] = 12
            delib["budget"]["calls_used"] = 12
            t.jobs["synthesize/1"] = {
                "stage": "synthesize",
                "result": {"member": "codex", "value": {
                    "chosen_route": "V2", "seal_intent": "conditional_seal", "override": True,
                    "override_v_codes": ["V1"], "residual_risk": "低", "owner": "codex", "reopen_trigger": "7天复测",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "成本高"}],
                    "open_disagreements": delib["open_disagreements"],
                    "rollback_plan": "立即切回旧库", "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": adr_r1,
                }},
            }
            t.jobs["review/1"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {
                    "verdict": "revise", "sha256": sha_r1, "reason": "V2 缺演练",
                    "gate_b": gb_fail_v2, "finding": {"issue": "V2", "change": "补演练"},
                }},
            }
            t.jobs["synthesize/2"] = {
                "stage": "synthesize",
                "result": {"member": "codex", "value": {
                    "chosen_route": "暂缓采纳（等待现网基线补证）", "seal_intent": "deferred",
                    "deviation_rationale": "",
                    "rejected_alternatives": [{"route": "P2", "rejection_reason": "条件不完备"}],
                    "open_disagreements": delib["open_disagreements"],
                    "unblock_conditions": ["补齐 V2 压测与回滚演练"],
                    "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": adr_r2,
                }},
            }
            t.jobs["review/2"] = {
                "stage": "review",
                "result": {"member": "claude", "value": {
                    "verdict": "revise", "sha256": sha_r2, "reason": "V2 仍缺演练",
                    "gate_b": gb_fail_v2, "finding": {"issue": "V2", "change": "补演练"},
                }},
            }
            with patch.object(t, "submit", side_effect=lambda k, stg, mems, data, **kw: t.jobs.setdefault(k, {"stage": stg, "pending": data, "attempts": []})):
                mid = team_deliberate._run_stage4_loop(t, delib, synth_base_builder=lambda rnd, prev: {"round": rnd})
            self.assertIsNone(mid)
            t.jobs["seal"]["result"] = {
                "member": "codex", "session": "codex-s", "token": "tok-def",
                "value": {"publish": True, "sha256": sha_r2, "seal_type": "deferred"},
            }
            done = team_deliberate._run_stage4_loop(t, delib, synth_base_builder=lambda rnd, prev: {"round": rnd})
            self.assertEqual(done["phase"], "completed")
            self.assertEqual(done["deliberate"]["seal_status"], "deferred")
            self.assertEqual(done["deliberate"]["overridden_v_codes"], [])
            (d / "request.json").write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
            (d / "status.json").write_text(json.dumps(done, ensure_ascii=False), encoding="utf-8")
            (d / "discussion.md").write_text(team_deliberate.render_deliberate_discussion(done, req), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

        # Probe 2c (6b): deferred ADR with non-empty chosen_id but missing unblock_conditions MUST fail CHK-44-GATE-A-ADR.
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "probe_6b", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["seal_status"] = "deferred"
            st["deliberate"]["adr"]["chosen_id"] = "暂缓采纳"
            st["deliberate"]["adr"].pop("unblock_conditions", None)
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertFalse(rep["overall_pass"])
            self.assertIn("CHK-44-GATE-A-ADR", rep["failures"])

    def test_evaluator_chk43_multi_round_route_switch_from_baseline_to_v2(self):
        # Probe 5 (Finding 5 / e8830a54 Probe 4):
        # R1 synthesize/1 chooses baseline P4 -> review_substitute/1 by codex (V2's refactor_author, valid for P4).
        # R2 synthesize/2 switches chosen_route to V2 -> review/2 passes V2 -> CHK-43 must PASS!
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "probe5_switch", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            st["deliberate"]["shortlist"] = ["v2", "P4"]
            st["deliberate"]["recused_routes"] = ["P4"]
            st["deliberate"]["lineage"]["v2"]["refactor_author"] = "codex"
            st["deliberate"]["lineage"]["v2"]["premortem_author"] = "deepseek"
            st["deliberate"]["lineage"]["P4"] = {"root_authors": ["claude"], "derived_from": [], "derived_from_baseline": True}
            st["deliberate"]["adr"]["chosen_id"] = "v2"
            st["review"]["round"] = 2
            gb_pass = st["deliberate"]["gate_b"]
            gb_fail = {**gb_pass, "V2": {"status": "fail", "evidence": "P4 缺验证"}}
            st["jobs"]["synthesize/1"] = {"stage": "synthesize", "result": {"member": "antigravity", "value": {"chosen_route": "P4", "seal_intent": "seal"}}}
            st["jobs"]["review/1"] = {"stage": "review", "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R1 ok", "gate_b": gb_pass}}}
            st["jobs"]["review_substitute/1"] = {"stage": "review_substitute", "result": {"member": "codex", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "P4 失败", "gate_b": gb_fail}}}
            st["jobs"]["synthesize/2"] = {"stage": "synthesize", "result": {"member": "antigravity", "value": {"chosen_route": "v2", "seal_intent": "seal"}}}
            st["jobs"]["review/2"] = {"stage": "review", "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R2 V2 ok", "gate_b": gb_pass}}}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep = evaluate_v2_run(d)
            self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

            # Negative control: if R1 review_substitute/1 was run by claude (forbidden for P4), CHK-43 must still FAIL!
            st["jobs"]["review_substitute/1"]["result"]["member"] = "claude"
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep_bad = evaluate_v2_run(d)
            self.assertFalse(rep_bad["overall_pass"])
            self.assertIn("CHK-43-RECUSAL-FALLBACK", rep_bad["failures"])

    def test_evaluator_aligns_on_3c_plain_recovery_and_3e_downgraded_subjective_veto(self):
        # e8830a54 Probes 3C & 3E evaluator alignment:
        # 3C: R1 conditional_seal(ov=["V2"]) with V1 fail -> R2 plain seal (V1 fail) -> R3 plain seal (all pass) passes CHK-42.
        with tempfile.TemporaryDirectory() as tmp:
            d = build_synthetic_v2_run(Path(tmp) / "probe_3c_eval", gate="one_way")
            st = json.loads((d / "status.json").read_text(encoding="utf-8"))
            gb_pass = st["deliberate"]["gate_b"]
            gb_fail_v1 = {**gb_pass, "V1": {"status": "fail", "evidence": "缺少核心压测基线数据"}}
            st["deliberate"]["seal_status"] = "seal"
            st["deliberate"]["overridden_v_codes"] = []
            st["deliberate"]["override_history"] = ["V2"]
            st["deliberate"]["stage4_round_outcomes"] = {
                "1": {"action": "revise", "payload": {}},
                "2": {"action": "revise", "payload": {}},
                "3": {"action": "seal", "payload": {"seal_type": "seal"}},
            }
            st["review"] = {"member": "claude", "round": 3, "verdict": "pass", "sha256": st["report_sha256"], "gate_b": gb_pass}
            st["jobs"]["synthesize/1"] = {"stage": "synthesize", "result": {"member": "antigravity", "value": {"chosen_route": "v2", "seal_intent": "conditional_seal", "override": True, "override_v_codes": ["V2"]}}}
            st["jobs"]["review/1"] = {"stage": "review", "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R1 V1 fail", "gate_b": gb_fail_v1}}}
            st["jobs"]["synthesize/2"] = {"stage": "synthesize", "result": {"member": "antigravity", "value": {"chosen_route": "v2", "seal_intent": "seal"}}}
            st["jobs"]["review/2"] = {"stage": "review", "result": {"member": "claude", "value": {"verdict": "revise", "sha256": st["report_sha256"], "reason": "R2 V1 fail", "gate_b": gb_fail_v1}}}
            st["jobs"]["synthesize/3"] = {"stage": "synthesize", "result": {"member": "antigravity", "value": {"chosen_route": "v2", "seal_intent": "seal"}}}
            st["jobs"]["review/3"] = {"stage": "review", "result": {"member": "claude", "value": {"verdict": "pass", "sha256": st["report_sha256"], "reason": "R3 pass", "gate_b": gb_pass}}}
            (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep_3c = evaluate_v2_run(d)
            self.assertTrue(rep_3c["overall_pass"], json.dumps(rep_3c, ensure_ascii=False, indent=2))

        # 3E: Subjective veto downgraded by accept_deliberate("review") must pass CHK-42-GATE-B.
        if _has_v2():
            import team_deliberate
            with tempfile.TemporaryDirectory() as tmp:
                d = build_synthetic_v2_run(Path(tmp) / "probe_3e_eval", gate="one_way")
                st = json.loads((d / "status.json").read_text(encoding="utf-8"))
                gb_subj = {**st["deliberate"]["gate_b"], "V1": {"status": "fail", "evidence": "该方案分低，得分不如 P2"}}
                accepted_rev = team_deliberate.accept_deliberate(
                    "review",
                    json.dumps({"verdict": "revise", "sha256": st["report_sha256"], "reason": "该方案分低，得分不如 P2", "gate_b": gb_subj}, ensure_ascii=False),
                    {"sha256": st["report_sha256"], "mode": "deliberate"},
                )
                self.assertTrue(accepted_rev["subjective_downgrade"])
                self.assertEqual(accepted_rev["verdict"], "pass")
                st["deliberate"]["gate_b"] = accepted_rev["gate_b"]
                st["review"] = {"member": "claude", "round": 1, **accepted_rev}
                st["jobs"]["review/1"] = {"stage": "review", "result": {"member": "claude", "value": accepted_rev}}
                (d / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
                rep_3e = evaluate_v2_run(d)
                self.assertTrue(rep_3e["overall_pass"], json.dumps(rep_3e, ensure_ascii=False, indent=2))


@unittest.skipUnless(_has_v2(), "V2-Core (M1/M2) not yet implemented")
class TestTier4RealWorldScenarios(unittest.TestCase):
    """Tier 4 Scenarios 1-4: Full simulated real-world workloads."""

    def test_scenario_1_core_database_migration_one_way(self):
        harness = FakeCliSubprocessHarness(self)
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--mode", "deliberate", "--gate", "one_way",
                "--topic", "核心订单库迁移：CockroachDB vs Vitess vs Postgres CDC",
                "--initiator", "codex", "--reviewer", "claude",
                "--scoring-dims", "consistency,ops_risk,cost,rollback",
                "--weights", "0.35,0.3,0.15,0.2",
                "--hard-constraints", "零订单丢失,15分钟内可回滚",
                "--revisit-triggers", "主从复制延迟 > 5s",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            report = evaluate_v2_run(run_dir)
            self.assertTrue(report["overall_pass"], json.dumps(report, ensure_ascii=False, indent=2))

    def test_scenario_2_canary_pricing_rollout_two_way_host_initiator(self):
        cfg = {
            "topic": "分级按量计费 5% 灰度发布决策",
            "mode": "deliberate",
            "gate": "two_way",
            "host_initiator": True,
            "allow_unreviewed_two_way_pilot": True,
            "members": ["antigravity", "codex", "deepseek", "qoder", "claude"],
            "initiator": "antigravity",
            "reviewer": "claude",
        }
        convergent_text = "全部采用完全相同的基于特性开关 5% 灰度计费发布路径，并配置错误率熔断自动回滚。"

        def conv_two_way_responder(member, stage, payload, attempt):
            if stage in ("propose", "proposal", "stage1_propose"):
                role_notes = {
                    "codex": ("网关层 5% 灰度计费方案", "在 API 网关层按租户哈希路由 5% 流量至新计费模块，保留实时核对旁路。", "高并发网关校验延迟"),
                    "deepseek": ("计费引擎 5% 灰度发布方案", "在计费微服务内部按白名单标签分流 5% 账单事件，同步记录差异日志。", "账单幂等重试窗口"),
                    "qoder": ("配置中心 5% 灰度切流方案", "通过动态配置中心统一下发 5% 灰度权重并在异常时秒级关闭开关。", "配置推送跨区同步延迟"),
                }
                t, summ, fm = role_notes.get(member, (f"{member} 灰度计费方案", convergent_text, "计费偏差"))
                return {
                    "title": t,
                    "core_mechanism": "same_canary_flag_mech",
                    "summary": summ,
                    "implementation_plan": [f"{member} 步骤1：启用 5% 灰度开关", f"{member} 步骤2：配置错误率熔断自动回滚"],
                    "alternatives_considered": [{"name": "全量切流", "rejection_reason": f"{member} 评估全量计费故障影响面过大"}],
                    "key_assumptions": [f"{member} 假设开关下发响应 < 1s"],
                    "cost_estimate": f"{member} 评估改造与观测成本低",
                    "failure_modes": [fm],
                    "exit_path": f"{member} 方案关闭灰度开关并回切旧计费路径",
                    "evidence_anchors": [f"{member} 特性开关演练记录"],
                }
            if stage in ("blind_review", "stage2_review", "peer_review"):
                cands = payload.get("proposals") or {}
                cids = list(payload.get("expected_proposal_ids") or list(cands.keys()))
                raw_dims = ((payload.get("frozen") or {}).get("scoring_dims")) or ["feasibility", "risk", "cost"]
                dims = [dim["name"] if isinstance(dim, dict) else dim for dim in raw_dims]
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 利用可逆特性开关实现低风险验证与快速回滚。",
                            "dim_scores": {dim: {"score": 8.2, "evidence_anchor": f"{cid} {dim} 开关退出路径"} for dim in dims},
                            "counterexamples_or_gaps": [],
                            "flip_condition": "若计费误差 > 0.5% 改判",
                            "verdict_note": f"{cid} 可逆性好，但因无反例仍须事前验尸。",
                        }
                        for cid in cids
                    ]
                }
            return None

        d, state, _ = run_scripted_deliberate(
            self, cfg,
            responder=conv_two_way_responder,
            host_responder=lambda jk, st, td: json.dumps({"selected_ids": [], "rationale": "无关键分歧"}, ensure_ascii=False) if "disagree" in st else None,
        )
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        s3 = state["deliberate"]["stage3"]
        self.assertEqual(s3["branch"], "premortem_only")
        pm_chains = (s3.get("premortem") or {}).get("failure_chains") or []
        self.assertGreaterEqual(len(pm_chains), 3)
        report = evaluate_v2_run(d)
        self.assertTrue(report["overall_pass"], json.dumps(report, ensure_ascii=False, indent=2))

    def test_scenario_3_baseline_wins_security_audit_local_recusal(self):
        harness = FakeCliSubprocessHarness(self, spec={
            "baseline": {
                "assessment": "独立基线提出零信任 mTLS + OPA 方案",
                "checks": ["核对 mTLS 延迟", "核对策略回滚"],
                "executable_proposal": {
                    "title": "claude 基线：零信任 mTLS + OPA 策略中心",
                    "summary": "claude 基线：零信任 mTLS + OPA 策略中心",
                    "rejected_alternatives": [{"name": "静态 IP 白名单", "rejection_reason": "无法防御横向越权"}],
                    "exit_path": "降级回切旧网关",
                },
            },
            "blind_review_scores": {"__BASELINE__": {"score": 9.2}},
        })
        with harness.enter(detected_initiator="codex"):
            code, out, err = harness.run_cli([
                "start", "--mode", "deliberate", "--gate", "one_way",
                "--topic", "多租户 API 网关零信任安全边界",
                "--initiator", "codex", "--reviewer", "claude",
                "--member-config", str(harness.config_path),
            ])
            self.assertEqual(code, 0, err)
            run_dir = Path(out.strip().splitlines()[-1])
            state = team.read(run_dir / "status.json")
            self.assertEqual(state["phase"], "completed", state.get("reason"))
            delib = state["deliberate"]
            base_pids = [pid for pid, lin in delib["lineage"].items() if lin.get("derived_from_baseline")]
            self.assertTrue(base_pids)
            for bpid in base_pids:
                self.assertIn(bpid, delib.get("recused_routes", []))
            sub_jobs = [j for jk, j in state["jobs"].items() if isinstance(j, dict) and (j.get("stage") == "review_substitute" or str(jk).startswith("review_substitute"))]
            self.assertTrue(sub_jobs or delib.get("review_substitute"), "Expected review_substitute when baseline is shortlisted")
            for j in sub_jobs:
                self.assertNotEqual((j.get("result") or {}).get("member"), "claude")
            self.assertIn("blind_review/claude", state["jobs"])
            report = evaluate_v2_run(run_dir)
            self.assertTrue(report["overall_pass"], json.dumps(report, ensure_ascii=False, indent=2))

    def test_scenario_4_hybrid_q3_launch_kit_local_escalation(self):
        cfg = {
            "topic": "Q3 产品发布套件与渠道定价冲突",
            "mode": "hybrid",
            "gate": "one_way",
            "hybrid_subtopics": ["T2"],
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
        }
        d, state, calls = run_scripted_deliberate(self, cfg)
        self.assertEqual(state["phase"], "completed", state.get("reason"))
        delib = state["deliberate"]
        self.assertEqual(delib["mode"], "hybrid")
        self.assertIn("draft/T1", state["jobs"])
        self.assertTrue(delib.get("escalated"))
        self.assertEqual(delib.get("subtopic"), "T2")
        self.assertGreaterEqual(len(delib.get("proposals") or {}), 2)
        self.assertTrue(
            any(st in ("propose", "proposal", "stage1_propose", "blind_review", "premortem") for _, st, _, _ in calls)
            or any(
                str(src).startswith("split_draft/")
                for lin in (delib.get("lineage") or {}).values()
                for src in (lin.get("merged_sources") or [])
            )
        )
        self.assertTrue(delib.get("stage2_matrix"))
        self.assertTrue(delib.get("adr"))
        actual_sha = hashlib.sha256((d / "report.md").read_bytes()).hexdigest()
        self.assertEqual(actual_sha, state["report_sha256"])
        self.assertEqual(actual_sha, state["seal"]["sha256"])
        self.assertEqual(actual_sha, state["review"]["sha256"])
        events = _read_events_safe(d, state)
        dispatched = sum(1 for e in events if e.get("type") == "dispatched" and e.get("transport") != "host")
        self.assertLessEqual(dispatched, 14)

    def test_evaluator_n3_limited_pilot_rejects_objective_gate_b_fail_and_allows_unverified_only(self):
        # Probe N3: limited_pilot on two_way must fail CHK-42-GATE-B if any V-code has status="fail"
        # (while continuing to pass when V1="unverified" and V2..V5="pass").
        with tempfile.TemporaryDirectory() as tmp:
            d_ok = build_synthetic_v2_run(Path(tmp) / "pilot_unverified_only", gate="two_way", limited_pilot=True)
            rep_ok = evaluate_v2_run(d_ok)
            self.assertTrue(rep_ok["overall_pass"], json.dumps(rep_ok, ensure_ascii=False, indent=2))

            d_bad = build_synthetic_v2_run(Path(tmp) / "pilot_with_v2_fail", gate="two_way", limited_pilot=True)
            st_bad = json.loads((d_bad / "status.json").read_text(encoding="utf-8"))
            st_bad["deliberate"]["gate_b"]["V2"] = {"status": "fail", "evidence": "缺少具体回滚演练记录"}
            st_bad["deliberate"]["last_failed_v_codes"] = ["V2"]
            st_bad["review"]["verdict"] = "revise"
            st_bad["review"]["gate_b"] = copy.deepcopy(st_bad["deliberate"]["gate_b"])
            st_bad["jobs"]["review/1"]["result"]["value"]["verdict"] = "revise"
            st_bad["jobs"]["review/1"]["result"]["value"]["gate_b"] = copy.deepcopy(st_bad["deliberate"]["gate_b"])
            (d_bad / "status.json").write_text(json.dumps(st_bad, ensure_ascii=False), encoding="utf-8")
            rep_bad = evaluate_v2_run(d_bad)
            self.assertFalse(rep_bad["overall_pass"])
            self.assertIn("CHK-42-GATE-B", rep_bad["failures"])

    def test_c1_objective_score_mention_and_mixed_reason_parity_e2e(self):
        # Cycle 3 Finding C1: Engine (accept_deliberate("review")) and evaluator (evaluate_v2_run())
        # must agree on (a) objective V-code rejections mentioning score, and (b) mixed subjective+objective reviews
        # with combined reason/finding, while still catching pure subjective-only vetoes in CHK-42-GATE-B.
        if not _has_v2():
            self.skipTest("V2-Core not installed")
        base_cfg = {
            "topic": "C1 客观得分锚点与混合否决前后端对齐验证",
            "mode": "deliberate",
            "gate": "one_way",
            "host_initiator": False,
            "budget_calls": 14,
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "scoring_dims": ["feasibility", "risk", "cost"],
            "weights": {"feasibility": 0.4, "risk": 0.4, "cost": 0.2},
            "hard_constraints": ["零数据丢失"],
            "revisit_triggers": ["p99 > 300ms"],
        }

        def _minor_blind_review(payload):
            cands = payload.get("proposals") or {}
            cids = sorted(payload.get("expected_proposal_ids") or list(cands.keys()))
            dims = ["feasibility", "risk", "cost"]
            return {
                "reviews": [
                    {
                        "proposal_id": cid,
                        "steelman": f"{cid} 的核心优势在于架构边界清晰且具备可观察的快速回滚路径。",
                        "dim_scores": {
                            dim: {"score": (9.0 if idx == 0 else 7.2), "evidence_anchor": f"{cid} {dim} 退出路径与关键假设锚点"}
                            for dim in dims
                        },
                        "counterexamples_or_gaps": [
                            {"detail": f"{cid} 需补充常规监控告警细节", "evidence_anchor": f"{cid} 监控假设", "impact_scope": "minor"}
                        ],
                        "flip_condition": "若实测恢复时间超过 5 分钟则下调评分",
                        "verdict_note": f"{cid} 论证逻辑自洽且具备可核验锚点。",
                    }
                    for idx, cid in enumerate(cids)
                ]
            }

        # (a) Objective rejection mentioning score ("缺少 V1 压测基准锚点，评分偏低")
        def responder_obj_score(member, stage, payload, attempt):
            if stage == "blind_review":
                return _minor_blind_review(payload)
            if stage == "review" and payload.get("round") == 1:
                return {
                    "verdict": "revise",
                    "sha256": payload["sha256"],
                    "reason": "V1 缺少量化基准，且评分偏低",
                    "gate_b": {
                        "V1": {"status": "fail", "evidence": "缺少 V1 压测基准锚点，评分偏低"},
                        "V2": {"status": "pass", "evidence": "已核验回滚步骤"},
                        "V3": {"status": "pass", "evidence": "已核验归属"},
                        "V4": {"status": "pass", "evidence": "已核验口径"},
                        "V5": {"status": "pass", "evidence": "已核验条件"},
                    },
                    "finding": {"issue": "缺少 V1 压测基准", "change": "补充压测数据"},
                }
            return None

        d_obj, st_obj, _ = run_scripted_deliberate(self, base_cfg, responder=responder_obj_score)
        self.assertEqual(st_obj["phase"], "completed", st_obj.get("reason"))
        self.assertEqual(st_obj["deliberate"]["seal_status"], "seal")
        self.assertEqual(st_obj["review"]["round"], 2)
        self.assertNotIn("subjective_downgrade", st_obj["jobs"]["review/1"]["result"]["value"])
        rep_obj = evaluate_v2_run(d_obj)
        self.assertTrue(rep_obj["overall_pass"], json.dumps(rep_obj, ensure_ascii=False, indent=2))

        # (b) Mixed review: V1 subjective + V2 objective, combined reason & combined finding
        def responder_mixed(member, stage, payload, attempt):
            if stage == "blind_review":
                return _minor_blind_review(payload)
            if stage == "review" and payload.get("round") == 1:
                return {
                    "verdict": "revise",
                    "sha256": payload["sha256"],
                    "reason": "该方案评分太低，且缺少具体回滚演练记录",
                    "gate_b": {
                        "V1": {"status": "fail", "evidence": "该方案评分太低，不如 P2"},
                        "V2": {"status": "fail", "evidence": "缺少具体回滚演练记录"},
                        "V3": {"status": "pass", "evidence": "已核验归属"},
                        "V4": {"status": "pass", "evidence": "已核验口径"},
                        "V5": {"status": "pass", "evidence": "已核验条件"},
                    },
                    "findings": [
                        {"issue": "该方案评分太低，且缺少具体回滚演练记录", "change": "换用 P2，且补充回滚演练时间与验证步骤"},
                    ],
                }
            return None

        d_mix, st_mix, _ = run_scripted_deliberate(self, base_cfg, responder=responder_mixed)
        self.assertEqual(st_mix["phase"], "completed", st_mix.get("reason"))
        r1_val = st_mix["jobs"]["review/1"]["result"]["value"]
        self.assertIs(r1_val.get("subjective_downgrade"), True)
        self.assertEqual(r1_val["gate_b"]["V1"]["status"], "pass")
        self.assertEqual(r1_val["gate_b"]["V2"]["status"], "fail")
        self.assertNotIn("评分太低", r1_val["reason"])
        self.assertNotIn("评分太低", r1_val["finding"]["issue"])
        self.assertIn("回滚演练", r1_val["reason"])
        rep_mix = evaluate_v2_run(d_mix)
        self.assertTrue(rep_mix["overall_pass"], json.dumps(rep_mix, ensure_ascii=False, indent=2))

        # (c) Pure subjective veto injected directly into saved artifact still fails CHK-42-GATE-B
        st_bad = json.loads((d_obj / "status.json").read_text(encoding="utf-8"))
        st_bad["jobs"]["review/1"]["result"]["value"]["reason"] = "该方案评分太低，不如 P2"
        st_bad["jobs"]["review/1"]["result"]["value"]["gate_b"]["V1"] = {"status": "fail", "evidence": "该方案评分太低，不如 P2"}
        (d_obj / "status.json").write_text(json.dumps(st_bad, ensure_ascii=False), encoding="utf-8")
        rep_bad = evaluate_v2_run(d_obj)
        self.assertFalse(rep_bad["overall_pass"])
        self.assertIn("CHK-42-GATE-B", rep_bad["failures"])

    def test_c2_cli_conditional_seal_override_mismatch_repairs_cleanly_e2e(self):
        # Cycle 3 Finding C2: CLI-mode conditional_seal with mismatched override_v_codes triggers R2 targeted repair
        # and passes evaluate_v2_run() cleanly instead of crashing Team.run().
        if not _has_v2():
            self.skipTest("V2-Core not installed")
        cfg = {
            "topic": "C2 CLI 条件签收 override_v_codes 不一致修复验证",
            "mode": "deliberate",
            "gate": "one_way",
            "host_initiator": False,
            "budget_calls": 14,
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "scoring_dims": ["feasibility", "risk", "cost"],
            "weights": {"feasibility": 0.4, "risk": 0.4, "cost": 0.2},
            "hard_constraints": ["零数据丢失"],
            "revisit_triggers": ["p99 > 300ms"],
        }
        seal_attempts = []

        def responder_c2(member, stage, payload, attempt):
            if stage == "blind_review":
                cands = payload.get("proposals") or {}
                cids = sorted(payload.get("expected_proposal_ids") or list(cands.keys()))
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 的核心优势在于架构边界清晰且具备可观察的快速回滚路径。",
                            "dim_scores": {
                                dim: {"score": (9.0 if idx == 0 else 7.2), "evidence_anchor": f"{cid} {dim} 退出路径与关键假设锚点"}
                                for dim in ("feasibility", "risk", "cost")
                            },
                            "counterexamples_or_gaps": [
                                {"detail": f"{cid} 需补充常规监控告警细节", "evidence_anchor": f"{cid} 监控假设", "impact_scope": "minor"}
                            ],
                            "flip_condition": "若实测恢复时间超过 5 分钟则下调评分",
                            "verdict_note": f"{cid} 论证逻辑自洽且具备可核验锚点。",
                        }
                        for idx, cid in enumerate(cids)
                    ]
                }
            if stage == "synthesize":
                props = payload.get("proposals") or {}
                top1 = (payload.get("stage4_analysis") or {}).get("top1") or next(iter(props))
                other = [k for k in props if k != top1][0]
                return {
                    "chosen_route": top1,
                    "seal_intent": "conditional_seal",
                    "override": True,
                    "override_v_codes": ["V1"],
                    "residual_risk": "V1 压测待补全",
                    "owner": "codex",
                    "reopen_trigger": "7天内补齐压测",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "综合不如首选"}],
                    "open_disagreements": payload.get("open_disagreements") or [],
                    "rollback_plan": "立即切回只读基线",
                    "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": f"# ADR C2\n\n选择 {top1}（条件豁免 V1）。\n",
                }
            if stage == "review":
                return {
                    "verdict": "revise",
                    "sha256": payload["sha256"],
                    "reason": "V1 缺少压测基线",
                    "gate_b": {
                        "V1": {"status": "fail", "evidence": "缺少 V1 压测基准"},
                        "V2": {"status": "pass", "evidence": "已核验回滚步骤"},
                        "V3": {"status": "pass", "evidence": "已核验归属"},
                        "V4": {"status": "pass", "evidence": "已核验口径"},
                        "V5": {"status": "pass", "evidence": "已核验条件"},
                    },
                    "finding": {"issue": "缺少 V1 压测基准", "change": "补充压测基准或申请条件豁免"},
                }
            if stage == "seal":
                seal_attempts.append((attempt, bool(payload.get("format_repair")), payload.get("invalid_fields")))
                ov = ["V2"] if attempt == 1 else ["V1"]
                return {
                    "publish": True,
                    "sha256": payload["sha256"],
                    "seal_type": "conditional_seal",
                    "override": True,
                    "override_v_codes": ov,
                }
            return None

        d, st, _ = run_scripted_deliberate(self, cfg, responder=responder_c2)
        self.assertEqual(st["phase"], "completed", st.get("reason"))
        self.assertEqual(st["deliberate"]["seal_status"], "conditional_seal")
        self.assertEqual(st["deliberate"]["overridden_v_codes"], ["V1"])
        self.assertEqual(len(seal_attempts), 2)
        self.assertFalse(seal_attempts[0][1])
        self.assertTrue(seal_attempts[1][1])
        self.assertIn("override_v_codes", seal_attempts[1][2] or {})
        rep = evaluate_v2_run(d)
        self.assertTrue(rep["overall_pass"], json.dumps(rep, ensure_ascii=False, indent=2))

    def test_d1_d2_objective_fail_subjective_reason_clause_parity_and_seal_override_e2e(self):
        # Cycle 4 Findings D1a, D1b, D2:
        # 1. D1b: _matches_subjective_veto() handles multi-clause strings with objective non-keyword clauses consistently.
        # 2. D1a: Objective V2 fail + purely subjective reason="该方案评分太低" (followed by review/2 pass)
        #         completes Team.run() + materialize_terminal() + evaluate_v2_run() with overall_pass=True.
        # 3. D2: conditional_seal + override=False triggers R2 targeted repair in CLI mode and passes evaluate_v2_run().
        if not _has_v2():
            self.skipTest("V2-Core not installed")

        for non_kw_mixed in (
            "该方案回滚超时，导致评分太低",
            "该方案评分太低，且回滚超时未覆盖",
            "The score is too low, and it lacks rollback evidence",
        ):
            self.assertFalse(_matches_subjective_veto(non_kw_mixed), non_kw_mixed)
        for pure_subj in (
            "该方案评分太低，不如 P2",
            "该方案总分较低，不建议采纳",
        ):
            self.assertTrue(_matches_subjective_veto(pure_subj), pure_subj)

        base_cfg = {
            "topic": "D1a D2 客观失败主观理由净化与签收布尔一致性验证",
            "mode": "deliberate",
            "gate": "one_way",
            "host_initiator": False,
            "budget_calls": 18,
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "scoring_dims": ["feasibility", "risk", "cost"],
            "weights": {"feasibility": 0.4, "risk": 0.4, "cost": 0.2},
            "hard_constraints": ["零数据丢失"],
            "revisit_triggers": ["p99 > 300ms"],
        }

        def _minor_blind_review(payload):
            cands = payload.get("proposals") or {}
            cids = sorted(payload.get("expected_proposal_ids") or list(cands.keys()))
            return {
                "reviews": [
                    {
                        "proposal_id": cid,
                        "steelman": f"{cid} 的核心优势在于架构边界清晰且具备可观察的快速回滚路径。",
                        "dim_scores": {
                            dim: {"score": (9.0 if idx == 0 else 7.2), "evidence_anchor": f"{cid} {dim} 退出路径与关键假设锚点"}
                            for dim in ("feasibility", "risk", "cost")
                        },
                        "counterexamples_or_gaps": [
                            {"detail": f"{cid} 需补充常规监控告警细节", "evidence_anchor": f"{cid} 监控假设", "impact_scope": "minor"}
                        ],
                        "flip_condition": "若实测恢复时间超过 5 分钟则下调评分",
                        "verdict_note": f"{cid} 论证逻辑自洽且具备可核验锚点。",
                    }
                    for idx, cid in enumerate(cids)
                ]
            }

        # D1a: V2 objective fail + subjective reason="该方案评分太低" -> R2 pass -> evaluate_v2_run() passes
        def responder_d1a(member, stage, payload, attempt):
            if stage == "blind_review":
                return _minor_blind_review(payload)
            if stage == "review" and payload.get("round") == 1:
                return {
                    "verdict": "revise",
                    "sha256": payload["sha256"],
                    "reason": "该方案评分太低",
                    "gate_b": {
                        "V1": {"status": "pass", "evidence": "已核验基线"},
                        "V2": {"status": "fail", "evidence": "缺少具体回滚演练记录"},
                        "V3": {"status": "pass", "evidence": "已核验归属"},
                        "V4": {"status": "pass", "evidence": "已核验口径"},
                        "V5": {"status": "pass", "evidence": "已核验条件"},
                    },
                    "finding": {"issue": "该方案评分太低", "change": "换用 P2，且补充回滚演练记录"},
                }
            return None

        d_d1a, st_d1a, _ = run_scripted_deliberate(self, base_cfg, responder=responder_d1a)
        self.assertEqual(st_d1a["phase"], "completed", st_d1a.get("reason"))
        self.assertEqual(st_d1a["review"]["round"], 2)
        r1_d1a = st_d1a["jobs"]["review/1"]["result"]["value"]
        self.assertNotIn("subjective_downgrade", r1_d1a)
        self.assertNotIn("评分太低", r1_d1a["reason"])
        self.assertIn("V2", r1_d1a["reason"])
        self.assertNotIn("评分太低", r1_d1a["finding"]["issue"])
        self.assertIn("评分太低", r1_d1a.get("subjective_objection", ""))
        team.materialize_terminal(d_d1a, st_d1a)
        rep_d1a = evaluate_v2_run(d_d1a)
        self.assertTrue(rep_d1a["overall_pass"], json.dumps(rep_d1a, ensure_ascii=False, indent=2))

        # D2: conditional_seal + override=False triggers R2 targeted repair and recovers cleanly
        d2_seal_attempts = []

        def responder_d2(member, stage, payload, attempt):
            if stage == "blind_review":
                return _minor_blind_review(payload)
            if stage == "synthesize":
                props = payload.get("proposals") or {}
                top1 = (payload.get("stage4_analysis") or {}).get("top1") or next(iter(props))
                other = [k for k in props if k != top1][0]
                return {
                    "chosen_route": top1,
                    "seal_intent": "conditional_seal",
                    "override": True,
                    "override_v_codes": ["V1"],
                    "residual_risk": "V1 压测待补全",
                    "owner": "codex",
                    "reopen_trigger": "7天内补齐压测",
                    "rejected_alternatives": [{"route": other, "rejection_reason": "综合不如首选"}],
                    "open_disagreements": payload.get("open_disagreements") or [],
                    "rollback_plan": "立即切回只读基线",
                    "revisit_triggers": ["p99 > 300ms"],
                    "adr_markdown": f"# ADR D2\n\n选择 {top1}（条件豁免 V1）。\n",
                }
            if stage == "review":
                return {
                    "verdict": "revise",
                    "sha256": payload["sha256"],
                    "reason": "V1 缺少压测基线",
                    "gate_b": {
                        "V1": {"status": "fail", "evidence": "缺少 V1 压测基准"},
                        "V2": {"status": "pass", "evidence": "已核验回滚步骤"},
                        "V3": {"status": "pass", "evidence": "已核验归属"},
                        "V4": {"status": "pass", "evidence": "已核验口径"},
                        "V5": {"status": "pass", "evidence": "已核验条件"},
                    },
                    "finding": {"issue": "缺少 V1 压测基准", "change": "补充压测基准或申请条件豁免"},
                }
            if stage == "seal":
                d2_seal_attempts.append((attempt, bool(payload.get("format_repair")), payload.get("invalid_fields")))
                return {
                    "publish": True,
                    "sha256": payload["sha256"],
                    "seal_type": "conditional_seal",
                    "override": False if attempt == 1 else True,
                    "override_v_codes": ["V1"],
                }
            return None

        d_d2, st_d2, _ = run_scripted_deliberate(self, base_cfg, responder=responder_d2)
        self.assertEqual(st_d2["phase"], "completed", st_d2.get("reason"))
        self.assertEqual(st_d2["deliberate"]["seal_status"], "conditional_seal")
        self.assertEqual(len(d2_seal_attempts), 2)
        self.assertFalse(d2_seal_attempts[0][1])
        self.assertTrue(d2_seal_attempts[1][1])
        self.assertIn("override", d2_seal_attempts[1][2] or {})
        team.materialize_terminal(d_d2, st_d2)
        rep_d2 = evaluate_v2_run(d_d2)
        self.assertTrue(rep_d2["overall_pass"], json.dumps(rep_d2, ensure_ascii=False, indent=2))

    def test_e1_e2_e3_mixed_gate_b_pass_reason_and_filler_parity_e2e(self):
        # Cycle 5 Findings E1, E2, E3:
        # 1. E3: _strip_subjective_clauses("该方案评分太低，不建议采纳") -> ("", ["该方案评分太低", "不建议采纳"]),
        #        synthesizing grounded V2 objective reason on objective V2 fail + filler reason.
        # 2. E1: Mixed gate_b.V2.evidence ("该方案评分太低，且回滚超时未覆盖") preserves V2 fail + verdict="revise",
        #        strips subjective clause, records OD-SUBJ-1, triggers review/2, and passes evaluate_v2_run().
        # 3. E2: verdict="pass" (and review_substitute) with subjective reason ("该方案评分太低" / "虽然该方案评分偏低但核验通过")
        #        sanitizes reason cleanly, records OD-SUBJ-*, and passes evaluate_v2_run(); unsanitized injection fails CHK-42-GATE-B.
        if not _has_v2():
            self.skipTest("V2-Core not installed")
        td = _load_deliberate()
        self.assertEqual(
            td._strip_subjective_clauses("该方案评分太低，不建议采纳"),
            ("", ["该方案评分太低", "不建议采纳"]),
        )
        self.assertTrue(_matches_subjective_veto("该方案评分太低，不建议采纳"))
        self.assertFalse(_has_factual_evidence("该方案评分太低，不建议采纳"))

        base_cfg = {
            "topic": "E1 E2 E3 条款级门B、pass理由净化与填充词对齐验证",
            "mode": "deliberate",
            "gate": "one_way",
            "host_initiator": False,
            "budget_calls": 18,
            "members": ["codex", "deepseek", "qoder", "claude"],
            "initiator": "codex",
            "reviewer": "claude",
            "scoring_dims": ["feasibility", "risk", "cost"],
            "weights": {"feasibility": 0.4, "risk": 0.4, "cost": 0.2},
            "hard_constraints": ["零数据丢失"],
            "revisit_triggers": ["p99 > 300ms"],
        }

        def _minor_blind_review(payload):
            cands = payload.get("proposals") or {}
            cids = sorted(payload.get("expected_proposal_ids") or list(cands.keys()))
            return {
                "reviews": [
                    {
                        "proposal_id": cid,
                        "steelman": f"{cid} 的核心优势在于架构边界清晰且具备可观察的快速回滚路径。",
                        "dim_scores": {
                            dim: {"score": (9.0 if idx == 0 else 7.2), "evidence_anchor": f"{cid} {dim} 退出路径与关键假设锚点"}
                            for dim in ("feasibility", "risk", "cost")
                        },
                        "counterexamples_or_gaps": [
                            {"detail": f"{cid} 需补充常规监控告警细节", "evidence_anchor": f"{cid} 监控假设", "impact_scope": "minor"}
                        ],
                        "flip_condition": "若实测恢复时间超过 5 分钟则下调评分",
                        "verdict_note": f"{cid} 论证逻辑自洽且具备可核验锚点。",
                    }
                    for idx, cid in enumerate(cids)
                ]
            }

        # E1: mixed V2 evidence ("该方案评分太低，且回滚超时未覆盖")
        def responder_e1(member, stage, payload, attempt):
            if stage == "blind_review":
                return _minor_blind_review(payload)
            if stage == "review" and payload.get("round") == 1:
                return {
                    "verdict": "revise",
                    "sha256": payload["sha256"],
                    "reason": "该方案评分太低，且回滚超时未覆盖",
                    "gate_b": {
                        "V1": {"status": "pass", "evidence": "已核验基线"},
                        "V2": {"status": "fail", "evidence": "该方案评分太低，且回滚超时未覆盖"},
                        "V3": {"status": "pass", "evidence": "已核验归属"},
                        "V4": {"status": "pass", "evidence": "已核验口径"},
                        "V5": {"status": "pass", "evidence": "已核验条件"},
                    },
                    "finding": {"issue": "回滚超时未覆盖", "change": "补充超时测试"},
                }
            return None

        d_e1, st_e1, _ = run_scripted_deliberate(self, base_cfg, responder=responder_e1)
        self.assertEqual(st_e1["phase"], "completed", st_e1.get("reason"))
        self.assertEqual(st_e1["review"]["round"], 2)
        r1_e1 = st_e1["jobs"]["review/1"]["result"]["value"]
        self.assertEqual(r1_e1["verdict"], "revise")
        self.assertEqual(r1_e1["gate_b"]["V2"]["status"], "fail")
        self.assertEqual(r1_e1["gate_b"]["V2"]["evidence"], "回滚超时未覆盖")
        self.assertIn("OD-SUBJ-1", [x.get("id") for x in st_e1["deliberate"]["open_disagreements"] if isinstance(x, dict)])
        team.materialize_terminal(d_e1, st_e1)
        rep_e1 = evaluate_v2_run(d_e1)
        self.assertTrue(rep_e1["overall_pass"], json.dumps(rep_e1, ensure_ascii=False, indent=2))

        # E3: objective V2 fail + subjective reason with filler ("该方案评分太低，不建议采纳")
        def responder_e3(member, stage, payload, attempt):
            if stage == "blind_review":
                return _minor_blind_review(payload)
            if stage == "review" and payload.get("round") == 1:
                return {
                    "verdict": "revise",
                    "sha256": payload["sha256"],
                    "reason": "该方案评分太低，不建议采纳",
                    "gate_b": {
                        "V1": {"status": "pass", "evidence": "已核验基线"},
                        "V2": {"status": "fail", "evidence": "缺少具体回滚演练记录"},
                        "V3": {"status": "pass", "evidence": "已核验归属"},
                        "V4": {"status": "pass", "evidence": "已核验口径"},
                        "V5": {"status": "pass", "evidence": "已核验条件"},
                    },
                    "finding": {"issue": "该方案评分太低，不建议采纳", "change": "补充回滚演练记录"},
                }
            return None

        d_e3, st_e3, _ = run_scripted_deliberate(self, base_cfg, responder=responder_e3)
        self.assertEqual(st_e3["phase"], "completed", st_e3.get("reason"))
        self.assertEqual(st_e3["review"]["round"], 2)
        r1_e3 = st_e3["jobs"]["review/1"]["result"]["value"]
        self.assertIn("V2", r1_e3["reason"])
        self.assertIn("缺少具体回滚演练记录", r1_e3["reason"])
        self.assertNotIn("不建议采纳", r1_e3["reason"])
        self.assertNotIn("不建议采纳", r1_e3["finding"]["issue"])
        team.materialize_terminal(d_e3, st_e3)
        rep_e3 = evaluate_v2_run(d_e3)
        self.assertTrue(rep_e3["overall_pass"], json.dumps(rep_e3, ensure_ascii=False, indent=2))

        # E2: verdict="pass" with subjective reason (+ baseline review_substitute parity)
        for pass_reason in ("该方案评分太低", "虽然该方案评分偏低但核验通过"):
            with self.subTest(pass_reason=pass_reason):
                def responder_e2(member, stage, payload, attempt, _reason=pass_reason):
                    if stage == "blind_review":
                        return _minor_blind_review(payload)
                    if stage == "review":
                        return {
                            "verdict": "pass",
                            "sha256": payload["sha256"],
                            "reason": _reason,
                            "gate_b": {vc: {"status": "pass", "evidence": f"{vc} 已核验"} for vc in V_CODES},
                        }
                    return None

                d_e2, st_e2, _ = run_scripted_deliberate(self, base_cfg, responder=responder_e2)
                self.assertEqual(st_e2["phase"], "completed", st_e2.get("reason"))
                self.assertEqual(st_e2["review"]["reason"], "Gate B V1–V5 客观条款核验通过")
                self.assertIn("OD-SUBJ-1", [x.get("id") for x in st_e2["deliberate"]["open_disagreements"] if isinstance(x, dict)])
                team.materialize_terminal(d_e2, st_e2)
                rep_e2 = evaluate_v2_run(d_e2)
                self.assertTrue(rep_e2["overall_pass"], json.dumps(rep_e2, ensure_ascii=False, indent=2))

        # E2 negative parity: unsanitized subjective reason on verdict="pass" injected into status.json still fails CHK-42-GATE-B
        st_bad = json.loads((d_e2 / "status.json").read_text(encoding="utf-8"))
        st_bad["review"]["reason"] = "该方案评分太低"
        st_bad["jobs"]["review/1"]["result"]["value"]["reason"] = "该方案评分太低"
        (d_e2 / "status.json").write_text(json.dumps(st_bad, ensure_ascii=False), encoding="utf-8")
        rep_bad = evaluate_v2_run(d_e2)
        self.assertFalse(rep_bad["overall_pass"])
        self.assertIn("CHK-42-GATE-B", rep_bad["failures"])

        # E2 review_substitute parity: baseline-derived chosen route with subjective pass reason on review & review_substitute
        def responder_e2_sub(member, stage, payload, attempt):
            if stage == "baseline_proposal":
                return {
                    "assessment": "独立基线可执行",
                    "checks": ["基线核查项"],
                    "has_executable_route": True,
                    "title": "独立基线可执行方案",
                    "core_mechanism": "完全独立的基线只读快照校验路由机制",
                    "summary": "基线提供独立可执行路由方案供盲评与对比。",
                    "implementation_plan": ["步骤1：只读预检", "步骤2：灰度切换"],
                    "alternatives_considered": [{"name": "直接全量替换", "rejection_reason": "风险过高"}],
                    "key_assumptions": ["接口兼容"],
                    "cost_estimate": "2人日",
                    "failure_modes": ["快照延迟"],
                    "exit_path": "切回旧静态配置",
                    "evidence_anchors": ["基线压测节选"],
                    "applicable_conditions": "中等流量",
                }
            if stage == "blind_review":
                cands = payload.get("proposals") or {}
                cids = sorted(payload.get("expected_proposal_ids") or list(cands.keys()))
                return {
                    "reviews": [
                        {
                            "proposal_id": cid,
                            "steelman": f"{cid} 的核心优势在于架构边界清晰且具备可观察的快速回滚路径。",
                            "dim_scores": {
                                dim: {"score": (9.5 if "基线" in (cands.get(cid) or {}).get("title", "") else 7.0), "evidence_anchor": f"{cid} {dim} 退出路径与关键假设锚点"}
                                for dim in ("feasibility", "risk", "cost")
                            },
                            "counterexamples_or_gaps": [
                                {"detail": f"{cid} 需补充常规监控告警细节", "evidence_anchor": f"{cid} 监控假设", "impact_scope": "minor"}
                            ],
                            "flip_condition": "若实测恢复时间超过 5 分钟则下调评分",
                            "verdict_note": f"{cid} 论证逻辑自洽且具备可核验锚点。",
                        }
                        for cid in cids
                    ]
                }
            if stage in ("review", "review_substitute"):
                return {
                    "verdict": "pass",
                    "sha256": payload["sha256"],
                    "reason": "虽然该方案评分偏低但核验通过",
                    "gate_b": {vc: {"status": "pass", "evidence": f"{vc} 已核验"} for vc in V_CODES},
                }
            return None

        d_sub, st_sub, _ = run_scripted_deliberate(self, base_cfg, responder=responder_e2_sub)
        self.assertEqual(st_sub["phase"], "completed", st_sub.get("reason"))
        od_sub_ids = [x.get("id") for x in st_sub["deliberate"]["open_disagreements"] if isinstance(x, dict)]
        self.assertIn("OD-SUBJ-1", od_sub_ids)
        self.assertIn("OD-SUB-SUBJ-1", od_sub_ids)
        team.materialize_terminal(d_sub, st_sub)
        rep_sub = evaluate_v2_run(d_sub)
        self.assertTrue(rep_sub["overall_pass"], json.dumps(rep_sub, ensure_ascii=False, indent=2))


@unittest.skipUnless(os.environ.get("TEAM_RUN_LIVE_E2E") == "1" and _has_v2(), "Set TEAM_RUN_LIVE_E2E=1 (and complete M2) to run live CLI E2E")
class TestTier4LiveTeamE2E(unittest.TestCase):
    """Tier 4 Scenario 5: Real team.py CLI execution graded by evaluate_v2_run()."""

    def test_live_team_cli_deliberate_one_way_end_to_end(self):
        team_py = WORKFLOW_DIR / "team.py"
        start_proc = subprocess.run(
            [
                sys.executable, "-B", str(team_py), "start",
                "--mode", "deliberate", "--gate", "one_way",
                "--initiator", "codex", "--reviewer", "claude",
                "--members", "codex,deepseek,qoder,claude",
                "--timeout", "120", "--budget-calls", "14", "--wall-clock", "720",
                "--topic", "生产服务配置中心选型：etcd vs Consul vs Nacos",
                "--scoring-dims", "consistency,ops_cost,rollback",
                "--weights", "0.4,0.3,0.3",
                "--hard-constraints", "支持跨区容灾与秒级回滚",
                "--revisit-triggers", "配置同步延迟超过 2 秒",
            ],
            capture_output=True, text=True, check=True, timeout=60,
        )
        run_dir = Path(start_proc.stdout.strip().splitlines()[-1])
        run_id = run_dir.name
        print(f"\nLIVE_RUN_DIR={run_dir}", flush=True)
        wait_proc = subprocess.run(
            [sys.executable, "-B", str(team_py), "wait", run_id, "--poll", "4"],
            capture_output=True, text=True, check=True, timeout=780,
        )
        wait_info = json.loads(wait_proc.stdout)
        self.assertEqual(wait_info["phase"], "completed", wait_info)
        subprocess.run([sys.executable, "-B", str(team_py), "report", run_id], capture_output=True, text=True, check=True, timeout=30)
        subprocess.run([sys.executable, "-B", str(team_py), "trace", run_id], capture_output=True, text=True, check=True, timeout=30)
        report = evaluate_v2_run(run_dir)
        self.assertTrue(report["overall_pass"], json.dumps(report, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--eval", dest="eval_dir", type=Path)
    known, remaining = parser.parse_known_args()
    if known.eval_dir is not None:
        report = evaluate_v2_run(known.eval_dir)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        sys.exit(0 if report["overall_pass"] else 1)
    unittest.main(argv=[sys.argv[0], *remaining])


if __name__ == "__main__":
    main()
