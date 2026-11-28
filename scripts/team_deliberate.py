"""V2-Core deliberate and hybrid multi-agent decision engine (pure Python stdlib)."""
import copy
from difflib import SequenceMatcher
import math
import re
import statistics

from team_engine import (
    Blocked,
    BudgetExhausted,
    SchemaError,
    _to_finite_float,
    accept as split_accept,
    digest,
    encode,
    nonempty,
    parse_object,
    require,
)


V_CODES = ("V1", "V2", "V3", "V4", "V5")
SEAL_TYPES = ("seal", "conditional_seal", "limited_pilot", "deferred")

_SYCOPHANCY_MARKERS = {
    "同意", "赞同", "支持", "很好", "不错", "没问题", "没有问题", "无异议", "无意见",
    "完全同意", "完全赞同", "写得很好", "同意该方案", "同意上述方案", "可行", "通过",
    "agree", "lgtm", "looksgood", "good", "ok", "okay", "noissue", "noissues",
    "none", "na", "null", "无", "没有", "暂无", "不会改判", "无需改判", "不可能改变",
}

_EMPTY_ANCHOR_MARKERS = {"无", "暂无", "没有", "none", "n/a", "na", "null", "无锚点", "略"}

_HIGH_IMPACT_KEYWORDS = (
    "硬约束", "约束", "排序", "排名", "否决", "不可逆", "回滚", "可逆",
    "hard_constraint", "constraint", "ranking", "reversibility", "rollback",
)

_CONFLICT_KEYWORDS = (
    ("方案a", "方案b"),
    ("保留", "替换"),
    ("分阶段", "一次性"),
    ("互斥", "路线冲突"),
)

DELIBERATE_GUIDE = {
    "freeze_issue": (
        "你是本轮决策的唯一实体拍板人（Driver/Approver）。开稿前请先冻结决策问题、"
        "现状基线对照、硬约束、评分维度（1至10项）、归一化权重、门类型（one_way 或 two_way）"
        "以及可观察重评触发器（revisit_triggers）。禁止在此阶段代写方案或打分。"
        '返回 {"decision_question":"...","current_baseline_context":"...","hard_constraints":["..."],'
        '"scoring_dims":[{"name":"...","description":"..."}],"weights":{"...":0.25},'
        '"gate":"one_way","revisit_triggers":["..."]}。'
    ),
    "proposal": (
        "你是独立提案作者。请围绕 frozen 中的同一决策问题独立产出完整候选方案，严禁假设看到他人草稿。"
        "必须包含主方案与至少 1 个淘汰备选及淘汰理由、关键假设、成本估算、失败情形、退出路径和证据锚点。"
        '返回 {"title":"...","core_mechanism":"...","summary":"...","implementation_plan":["..."],'
        '"alternatives_considered":[{"name":"...","rejection_reason":"..."}],"key_assumptions":["..."],'
        '"cost_estimate":"...","failure_modes":["..."],"exit_path":"...","evidence_anchors":["..."],'
        '"applicable_conditions":"..."}。'
    ),
    "baseline_proposal": (
        "你是独立复核席。在看到任何作者提案前，先封存独立基线判断与核查判据。"
        "若基线具备独立可执行机制或实质不同的适用条件，可将 has_executable_route 设为 true 并按完整方案字段输出以匿名参评。"
        '返回 {"assessment":"...","checks":["..."],"has_executable_route":false}（若为 true 须补全 title、core_mechanism、summary、'
        'implementation_plan:["..."]、alternatives_considered:[{"name":"...","rejection_reason":"..."}]、'
        'key_assumptions:["..."]、cost_estimate、failure_modes:["..."]、exit_path、evidence_anchors:["..."]）。'
    ),
    "baseline": (
        "你是独立复核席。在看到任何作者提案前，独立分析用户原始材料，写出初步判断与核查判据。"
        "若基线具备独立可执行路线，可将 has_executable_route 设为 true 并补全完整方案字段以便局部升级研讨时匿名入围。"
        '返回 {"assessment":"有来源的初步判断","checks":["具体判据"],"has_executable_route":false}。'
    ),
    "blind_review": (
        "你是匿名盲评评审者。只依据已剥离身份的 proposals 与 frozen 量表，一次性批量评审全部 expected_proposal_ids。"
        "每份方案必须先完成非敷衍的 Steelman 最强逻辑复述（steelman>=15字），再按 frozen.scoring_dims 中的精确维度名（严禁翻译或改写英文键名）逐维给出 0–10 分与具体证据锚点，"
        "给出 counterexamples_or_gaps（无实质反例时可填 []，有则填含 detail 与 evidence_anchor 的对象列表）、改判条件（flip_condition>=8字）及综合评价（verdict_note>=10字）。"
        '返回 {"reviews":[{"proposal_id":"P1","steelman":"...（>=15字）","dim_scores":{"<exact_scoring_dim>":{"score":8,"evidence_anchor":"..."}},'
        '"counterexamples_or_gaps":[{"detail":"...","evidence_anchor":"...","impact_scope":"ranking|hard_constraint|reversibility|minor"}],'
        '"flip_condition":"...（>=8字）","verdict_note":"...（>=10字）"}]}。'
    ),
    "select_disagreements": (
        "你是前台主持。所有盲评已统一揭示并算出离散度。请最多挑选 2 条会改变排序、触碰硬约束或影响可逆性的关键分歧进入重构；"
        "若无须修订可返回空列表。"
        '返回 {"selected_ids":["D1"],"rationale":"..."}。'
    ),
    "v2_refactor": (
        "你是第二版重构作者。请综合选定分歧与各方优势，针对 top1_id / all_proposals 中的目标方案（parent_proposal_id 必须取自 top1_id 或 all_proposals 键名）提交实质演化的完整 v2 方案。"
        "inherited_mechanisms 与 replaced_mechanisms 均须为非空列表（不可为 []）；"
        "changed_dimensions 须为非空列表且严格使用 frozen.scoring_dims 中的精确维度名（严禁翻译或改写）；"
        "同时标明 discarded_mechanisms、remaining_issues、addressed_disagreements，并满足核心机制/实施计划/退出路径/适用条件至少一项实质改变。"
        '返回 {"parent_proposal_id":"P1","title":"...","core_mechanism":"...","summary":"...",'
        '"implementation_plan":["..."],"alternatives_considered":[{"name":"...","rejection_reason":"..."}],'
        '"key_assumptions":["..."],"cost_estimate":"...","failure_modes":["..."],"exit_path":"...",'
        '"evidence_anchors":["..."],"applicable_conditions":"...","inherited_mechanisms":["..."],'
        '"replaced_mechanisms":["..."],"discarded_mechanisms":["..."],"remaining_issues":["..."],'
        '"addressed_disagreements":["D1"],"changed_dimensions":["<exact_scoring_dim>"]}。'
    ),
    "premortem": (
        "你是低温红队事前验尸官。假设所审方案上线 6 个月后已彻底失败，请给出至少 3 条可验证的失败链，"
        "数组每一项均须完整包含 5 个非空字段：chain、trigger_condition、severity（必须为 critical|high|medium|low，每条均不可遗漏）、early_signal 与 stop_loss_action。"
        '返回 {"target_proposal_id":"...","failure_chains":[{"chain":"...","trigger_condition":"...",'
        '"severity":"critical|high|medium|low","early_signal":"...","stop_loss_action":"..."}],'
        '"overall_risk_summary":"..."}。'
    ),
    "v2_rereview": (
        "你是未参与 v2 重构与事前验尸的增量复评人。请仅对 changed_dimensions 中的精确维度名重新打分（严禁翻译或改写键名，附具体证据锚点），"
        "列出 unchanged_dims，先做 Steelman 复述（steelman>=15字）并给出反例或缺口（counterexamples_or_gaps 可为 [] 或含 detail 与 evidence_anchor 的对象列表）、"
        "改判条件（flip_condition>=8字）与复评结论（verdict_note>=10字）。若载荷中存在 conflict_disclosure 提示须如实披露。"
        '返回 {"v2_id":"V2","steelman":"...（>=15字）","changed_dim_scores":{"<exact_changed_dim>":{"score":8,"evidence_anchor":"..."}},'
        '"unchanged_dims":["..."],"counterexamples_or_gaps":[],"flip_condition":"...（>=8字）",'
        '"verdict_note":"...（>=10字）","conflict_disclosure":"..."}。'
    ),
    "synthesize": (
        "你是决策研讨的汇总人/拍板人。请对照硬约束筛选、加权矩阵、权重敏感性、缺证清单与事前验尸，生成结构化 ADR 与完整中文 adr_markdown。"
        "必须原样保留输入载荷 open_disagreements 中的全部条目及其 id 字段（如 \"D1\"），严禁丢弃或改写已有 id（无输入分歧时才填 []）；"
        "若偏离矩阵首选须填 deviation_rationale；单向门须填 rollback_plan（除非 deferred）；"
        "conditional_seal 须填 override_v_codes/residual_risk/owner/reopen_trigger；"
        "limited_pilot 须填 unreviewed_notice=true/v1_v5_passed=false/pilot_scope/stop_loss_signals/rollback_condition/deviation_rationale/revisit_triggers；"
        "deferred 须填 unblock_conditions 与 revisit_triggers。"
        '返回 {"chosen_route":"P1","seal_intent":"seal|conditional_seal|limited_pilot|deferred",'
        '"deviation_rationale":"","rejected_alternatives":[{"route":"P2","rejection_reason":"..."}],'
        '"open_disagreements":[{"id":"D1","summary":"...","affected_decision":"...","missing_evidence":"...","revisit_trigger":"..."}],'
        '"rollback_plan":"...","revisit_triggers":["..."],"adr_markdown":"# 决策记录..."}。'
    ),
    "review": (
        "你是独立终审复核人（RAPID Agree 门）。禁止以“分低/得分不如”等主观优劣作为否决理由（主观偏好仅转 open_disagreements）。"
        "若己方基线或其衍生方案在 recused_routes 中，仅回避该路线本身，对其余方案与 ADR 程序合规照常核验。"
        "必须按封闭清单 V1–V5 逐项核查并合并输出 gate_b（每项 status 为 pass|fail|unverified 并附具体证据）："
        "V1 核心结论缺证据锚点；V2 必填字段敷衍；V3 关键未解分歧未登记或无归属；V4 未说明淘汰备选理由；V5 单向门缺可观察重评触发器。"
        '存在任一 fail 时 verdict 不得为 pass，且退修/阻断（revise/block）须附 finding（{"issue":"具体问题","change":"具体修改要求"}，均须非空）或 findings 数组。'
        '返回 {"verdict":"pass|revise|block","sha256":"给定散列","reason":"...",'
        '"gate_b":{"V1":{"status":"pass","evidence":"..."},"V2":{"status":"pass","evidence":"..."},'
        '"V3":{"status":"pass","evidence":"..."},"V4":{"status":"pass","evidence":"..."},'
        '"V5":{"status":"pass","evidence":"..."}},"finding":{"issue":"revise/block 时必填","change":"revise/block 时必填"}}。'
    ),
    "review_substitute": (
        "你是基线入围时的合格替补复核作者（未参与该路线提案、重构或事前验尸）。"
        "请按同一冻结量表与封闭清单 V1–V5 独立核查该基线衍生路线，继承规则化 V1–V5 底线阻断权；禁止以“分低”作为否决依据。"
        '存在任一 fail 时 verdict 不得为 pass，且退修/阻断（revise/block）须附 finding（{"issue":"具体问题","change":"具体修改要求"}，均须非空）或 findings 数组。'
        '返回 {"verdict":"pass|revise|block","sha256":"给定散列","reason":"...",'
        '"gate_b":{"V1":{"status":"pass","evidence":"..."},"V2":{"status":"pass","evidence":"..."},'
        '"V3":{"status":"pass","evidence":"..."},"V4":{"status":"pass","evidence":"..."},'
        '"V5":{"status":"pass","evidence":"..."}},"finding":{"issue":"revise/block 时必填","change":"revise/block 时必填"}}。'
    ),
    "seal": (
        "你是唯一实体签收人。门 A 机械校验已执行，请核对最终 ADR 散列与输入载荷中指定的 seal_type"
        "（seal_type 必须与输入给定的 seal_type 完全一致：seal/conditional_seal/limited_pilot/deferred）并确认签收。"
        '返回 {"publish":true,"sha256":"给定散列","seal_type":"输入指定的seal_type"}。'
    ),
}

_DELIBERATE_ALLOWED = {
    "freeze_issue": frozenset({
        "decision_question", "current_baseline_context", "hard_constraints",
        "scoring_dims", "weights", "gate", "revisit_triggers", "blocked",
    }),
    "proposal": frozenset({
        "title", "core_mechanism", "summary", "implementation_plan",
        "alternatives_considered", "key_assumptions", "cost_estimate",
        "failure_modes", "exit_path", "evidence_anchors", "applicable_conditions", "blocked",
    }),
    "baseline_proposal": frozenset({
        "assessment", "checks", "has_executable_route",
        "title", "core_mechanism", "summary", "implementation_plan",
        "alternatives_considered", "key_assumptions", "cost_estimate",
        "failure_modes", "exit_path", "evidence_anchors", "applicable_conditions", "blocked",
    }),
    "baseline": frozenset({
        "assessment", "checks", "has_executable_route",
        "title", "core_mechanism", "summary", "implementation_plan",
        "alternatives_considered", "key_assumptions", "cost_estimate",
        "failure_modes", "exit_path", "evidence_anchors", "applicable_conditions", "blocked",
    }),
    "blind_review": frozenset({"reviews", "blocked"}),
    "select_disagreements": frozenset({"selected_ids", "rationale", "blocked"}),
    "v2_refactor": frozenset({
        "parent_proposal_id", "title", "core_mechanism", "summary", "implementation_plan",
        "alternatives_considered", "key_assumptions", "cost_estimate", "failure_modes",
        "exit_path", "evidence_anchors", "applicable_conditions",
        "inherited_mechanisms", "replaced_mechanisms", "discarded_mechanisms",
        "remaining_issues", "addressed_disagreements", "changed_dimensions", "blocked",
    }),
    "premortem": frozenset({"target_proposal_id", "failure_chains", "overall_risk_summary", "blocked"}),
    "v2_rereview": frozenset({
        "v2_id", "steelman", "changed_dim_scores", "unchanged_dims",
        "counterexamples_or_gaps", "flip_condition", "verdict_note", "conflict_disclosure", "blocked",
    }),
    "synthesize": frozenset({
        "chosen_route", "seal_intent", "deviation_rationale", "rejected_alternatives",
        "open_disagreements", "rollback_plan", "revisit_triggers", "adr_markdown",
        "override", "override_v_codes", "residual_risk", "owner", "reopen_trigger",
        "unreviewed_notice", "v1_v5_passed", "pilot_scope", "stop_loss_signals",
        "rollback_condition", "unblock_conditions", "blocked",
    }),
    "review": frozenset({"verdict", "sha256", "reason", "gate_b", "finding", "findings", "blocked"}),
    "review_substitute": frozenset({"verdict", "sha256", "reason", "gate_b", "finding", "findings", "blocked"}),
    "seal": frozenset({"publish", "sha256", "seal_type", "override", "override_v_codes", "blocked"}),
}

_SPLIT_ONLY_STAGES = frozenset({
    "plan", "revise_plan", "claim", "draft", "question", "reply",
    "resolve", "adjudicate", "roundtable_nom", "roundtable_debate",
})

_SHARED_STAGES = frozenset({"synthesize", "review", "seal"})


def _deliberate_active_from_context(data, cfg):
    mode = (cfg or {}).get("mode") or (data or {}).get("mode") or "deliberate"
    if mode == "deliberate":
        return True
    if mode == "hybrid":
        d = (data or {}).get("deliberate")
        return bool((isinstance(d, dict) and d.get("escalated")) or (data or {}).get("_deliberate_escalated"))
    return False


def _norm_text(value):
    return re.sub(r"[^\w]", "", str(value or "").casefold())


def _as_text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "\n".join(_as_text(x) for x in value if _as_text(x))
    if isinstance(value, dict):
        return encode(value)
    return str(value or "").strip()


def _proposal_body_text(prop):
    parts = [
        prop.get("title", ""),
        prop.get("core_mechanism", ""),
        prop.get("summary", ""),
        _as_text(prop.get("implementation_plan", "")),
        _as_text(prop.get("key_assumptions", "")),
        _as_text(prop.get("cost_estimate", "")),
        _as_text(prop.get("failure_modes", "")),
        prop.get("exit_path", ""),
        prop.get("applicable_conditions", ""),
    ]
    return "\n".join(str(p).strip() for p in parts if str(p or "").strip())


def _is_sycophantic(text, *, min_len=6):
    if not nonempty(text):
        return True
    stripped = text.strip()
    if len(stripped) < min_len:
        return True
    norm = _norm_text(stripped)
    return len(norm) < min_len or norm in _SYCOPHANCY_MARKERS


def _is_empty_anchor(text):
    if not nonempty(text):
        return True
    stripped = text.strip()
    return len(stripped) < 2 or stripped.casefold() in _EMPTY_ANCHOR_MARKERS or _norm_text(stripped) in _EMPTY_ANCHOR_MARKERS


_SUBJECTIVE_VETO_PATTERNS = (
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
_SUBJECTIVE_DOWNGRADE_EVIDENCE = "主观评价异议已降级记入未解分歧（无 V1–V5 客观缺陷锚点，不构成否决）"


_CONCRETE_OBJECTIVE_TERMS = ("缺少", "未提供", "未说明", "无证据", "锚点", "触发器", "淘汰", "敷衍", "v1", "v2", "v3", "v4", "v5")
_NON_EVIDENCE_FILLER_CLAUSES = frozenset({"不建议采纳", "不推荐", "不建议通过", "不予通过", "不采纳", "not recommended", "do not adopt"})


def _is_subjective_score_only(text):
    if not nonempty(text):
        return False
    low = text.casefold()
    matched = any(t in low for t in _SUBJECTIVE_VETO_PATTERNS) or any(rx.search(low) for rx in _SUBJECTIVE_VETO_REGEXES)
    if not matched:
        return False
    return not any(t in low for t in _CONCRETE_OBJECTIVE_TERMS)


def _strip_subjective_clauses(text):
    if not nonempty(text):
        return "", []
    stripped = text.strip()
    parts = [p.strip() for p in re.split(r"[，,；;。]+", stripped) if p.strip()]
    if len(parts) <= 1:
        if _is_subjective_score_only(stripped):
            return "", [stripped]
        return stripped, []
    candidates = []
    removed = []
    for part in parts:
        if _is_subjective_score_only(part):
            removed.append(part)
        else:
            cleaned = re.sub(r"^(?:且|并且|并|以及|同时|and\s+|but\s+)", "", part, flags=re.IGNORECASE).strip() or part
            candidates.append((part, cleaned))
    if not removed:
        return stripped, []
    kept = []
    for part, cleaned in candidates:
        if cleaned.casefold() in _NON_EVIDENCE_FILLER_CLAUSES:
            removed.append(part)
        else:
            kept.append(cleaned)
    return ("；".join(kept) if kept else ""), removed


def _unexpected(obj, stage):
    allowed = _DELIBERATE_ALLOWED.get(stage, frozenset())
    if not isinstance(obj, dict) or not allowed:
        return []
    return sorted(str(k) for k in obj if k not in allowed)


def _fail(stage, message, obj=None, data=None, *, missing_keys=None, invalid_fields=None):
    raise SchemaError(
        message,
        stage=stage,
        missing_keys=list(missing_keys or []),
        unexpected_keys=_unexpected(obj, stage),
        invalid_fields=dict(invalid_fields or {}),
        expected_schema=repair_schema_for_stage(stage, data),
    )


def validate_deliberate_config(cfg):
    require(isinstance(cfg, dict), "配置须为对象")
    mode = cfg.get("mode", "split")
    require(mode in ("split", "deliberate", "hybrid"), "mode 须为 split、deliberate 或 hybrid")
    if mode in ("deliberate", "hybrid"):
        gate = cfg.get("gate", "one_way")
        require(gate in ("one_way", "two_way"), "gate 须为 one_way 或 two_way")
        dims = cfg.get("scoring_dims")
        weights = cfg.get("weights")
        require(isinstance(dims, list) and 1 <= len(dims) <= 10, "scoring_dims 须为 1 至 10 项")
        require(isinstance(weights, dict) and len(weights) == len(dims), "weights 须与 scoring_dims 一一对应")
        total = sum(_to_finite_float(v, "weights 须为正有限数值") for v in weights.values())
        require(math.isfinite(total) and abs(total - 1.0) <= 1e-6, "weights 须已归一化为 1.0")
        members = cfg.get("members", [])
        host_init = bool(cfg.get("host_initiator", False))
        authors = [
            m for m in members
            if m != cfg.get("reviewer") and (not host_init or m != cfg.get("initiator"))
        ]
        require(len(authors) >= 2, f"{mode} 模式至少需要 2 位协作作者")


def repair_schema_for_stage(stage, data=None):
    data = data or {}
    if stage == "freeze_issue":
        return {
            "decision_question": "...",
            "current_baseline_context": "...",
            "hard_constraints": ["..."],
            "scoring_dims": [{"name": "可行性与落地性", "description": "..."}],
            "weights": {"可行性与落地性": 1.0},
            "gate": "one_way|two_way",
            "revisit_triggers": ["..."],
        }
    if stage in ("proposal", "baseline_proposal", "baseline"):
        base = {
            "title": "...",
            "core_mechanism": "...",
            "summary": "...",
            "implementation_plan": ["..."],
            "alternatives_considered": [{"name": "...", "rejection_reason": "..."}],
            "key_assumptions": ["..."],
            "cost_estimate": "...",
            "failure_modes": ["..."],
            "exit_path": "...",
            "evidence_anchors": ["..."],
        }
        if stage in ("baseline_proposal", "baseline"):
            if data.get("has_executable_route") is True:
                return {"assessment": "...", "checks": ["..."], "has_executable_route": True, **base}
            return {"assessment": "...", "checks": ["..."], "has_executable_route": False}
        return base
    if stage == "blind_review":
        expected = data.get("expected_proposal_ids") or ["P1"]
        dims = [d["name"] for d in ((data.get("frozen") or {}).get("scoring_dims") or [{"name": "可行性与落地性"}])]
        return {
            "reviews": [{
                "proposal_id": pid,
                "steelman": "至少15字的非敷衍最强逻辑复述...",
                "dim_scores": {name: {"score": 8, "evidence_anchor": "..."} for name in dims},
                "counterexamples_or_gaps": [{"detail": "...", "evidence_anchor": "...", "impact_scope": "ranking"}],
                "flip_condition": "至少8字的可观察改判条件...",
                "verdict_note": "至少10字的非敷衍综合评价说明...",
            } for pid in expected],
        }
    if stage == "select_disagreements":
        return {"selected_ids": ["D1"], "rationale": "..."}
    if stage == "v2_refactor":
        frozen_dims = [d["name"] for d in ((data.get("frozen") or {}).get("scoring_dims") or []) if isinstance(d, dict) and d.get("name")]
        return {
            "parent_proposal_id": data.get("top1_id", "P1"),
            "title": "...",
            "core_mechanism": "...",
            "summary": "...",
            "implementation_plan": ["..."],
            "alternatives_considered": [{"name": "...", "rejection_reason": "..."}],
            "key_assumptions": ["..."],
            "cost_estimate": "...",
            "failure_modes": ["..."],
            "exit_path": "...",
            "evidence_anchors": ["..."],
            "inherited_mechanisms": ["...（非空）"],
            "replaced_mechanisms": ["...（非空）"],
            "discarded_mechanisms": ["..."],
            "remaining_issues": ["..."],
            "addressed_disagreements": ["D1"],
            "changed_dimensions": data.get("changed_dimensions") or frozen_dims[:1] or ["可行性与落地性"],
        }
    if stage == "premortem":
        return {
            "target_proposal_id": data.get("target_id", "P1"),
            "failure_chains": [{
                "chain": "...",
                "trigger_condition": "...",
                "severity": "high",
                "early_signal": "...",
                "stop_loss_action": "...",
            }] * 3,
            "overall_risk_summary": "...",
        }
    if stage == "v2_rereview":
        dims = data.get("changed_dimensions") or ["可行性与落地性"]
        return {
            "v2_id": data.get("v2_id", "V2"),
            "steelman": "至少15字的非敷衍最强逻辑复述...",
            "changed_dim_scores": {name: {"score": 8, "evidence_anchor": "..."} for name in dims},
            "unchanged_dims": data.get("unchanged_dimensions") or [],
            "counterexamples_or_gaps": [],
            "flip_condition": "至少8字的可观察改判条件...",
            "verdict_note": "至少10字的增量复评说明...",
            "conflict_disclosure": "...",
        }
    if stage == "synthesize":
        input_ods = data.get("open_disagreements")
        preserved_ods = copy.deepcopy(input_ods) if isinstance(input_ods, list) and input_ods else []
        return {
            "chosen_route": "P1",
            "seal_intent": "seal|conditional_seal|limited_pilot|deferred",
            "deviation_rationale": "...",
            "rejected_alternatives": [{"route": "P2", "rejection_reason": "..."}],
            "open_disagreements": preserved_ods,
            "rollback_plan": "...",
            "revisit_triggers": ["..."],
            "adr_markdown": "# 架构决策记录（ADR）\n...",
        }
    if stage in ("review", "review_substitute"):
        return {
            "verdict": "pass|revise|block",
            "sha256": data.get("sha256", "<给出的散列>"),
            "reason": "...",
            "gate_b": {code: {"status": "pass|fail|unverified", "evidence": "..."} for code in V_CODES},
            "finding": {"issue": "revise/block 时必填具体问题", "change": "revise/block 时必填具体修改要求"},
        }
    if stage == "seal":
        st = data.get("seal_type", "seal")
        schema = {
            "publish": True,
            "sha256": data.get("sha256", "<给出的散列>"),
            "seal_type": st,
        }
        if st == "conditional_seal":
            delib = data.get("deliberate") if isinstance(data.get("deliberate"), dict) else {}
            ov = delib.get("overridden_v_codes") or delib.get("last_failed_v_codes")
            schema["override"] = True
            schema["override_v_codes"] = list(ov) if ov else ["V1"]
        return schema
    return {}


def _validate_proposal_fields(obj, stage, data, *, require_all=True):
    req_str = ("title", "core_mechanism", "summary", "exit_path")
    missing = [k for k in req_str if not nonempty(obj.get(k))]
    inv = {}
    plan = obj.get("implementation_plan")
    if isinstance(plan, str):
        if not plan.strip():
            inv["implementation_plan"] = "须为非空文本或非空步骤列表"
    elif isinstance(plan, list):
        if not plan or not all(nonempty(x) for x in plan):
            inv["implementation_plan"] = "须为非空步骤列表"
    elif "implementation_plan" not in obj or plan is None:
        missing.append("implementation_plan")
    else:
        inv["implementation_plan"] = "须为非空文本或列表"

    alts = obj.get("alternatives_considered")
    if "alternatives_considered" not in obj or alts is None:
        missing.append("alternatives_considered")
    elif not isinstance(alts, list) or len(alts) < 1:
        inv["alternatives_considered"] = "至少须包含 1 个被淘汰备选方案"
    else:
        for i, alt in enumerate(alts):
            if not isinstance(alt, dict) or not nonempty(alt.get("name") or alt.get("alternative") or alt.get("title")) or not nonempty(alt.get("rejection_reason")):
                inv[f"alternatives_considered[{i}]"] = "每项须含非空 name/alternative 与 rejection_reason"

    for lk in ("key_assumptions", "evidence_anchors"):
        val = obj.get(lk)
        if lk not in obj or val is None:
            missing.append(lk)
        elif not isinstance(val, list) or not val or not all(nonempty(x) for x in val):
            inv[lk] = "须为非空字符串列表"

    fms = obj.get("failure_modes")
    if "failure_modes" not in obj or fms is None:
        missing.append("failure_modes")
    elif not isinstance(fms, list) or not fms or not all(nonempty(x) or (isinstance(x, dict) and bool(x)) for x in fms):
        inv["failure_modes"] = "须为非空失败情形列表"

    cost = obj.get("cost_estimate")
    if "cost_estimate" not in obj or cost is None:
        missing.append("cost_estimate")
    elif not (nonempty(cost) or (isinstance(cost, dict) and bool(cost))):
        inv["cost_estimate"] = "须为非空文本或对象"

    cond = obj.get("applicable_conditions")
    if cond is not None and not isinstance(cond, str):
        inv["applicable_conditions"] = "须为文本"

    if require_all and (missing or inv):
        _fail(stage, "候选方案缺少必填字段或格式无效", obj, data, missing_keys=missing, invalid_fields=inv)

    cleaned_alts = [
        {
            "name": str(alt.get("name") or alt.get("alternative") or alt.get("title")).strip(),
            "rejection_reason": str(alt["rejection_reason"]).strip(),
        }
        for alt in alts
    ]
    return {
        "title": obj["title"].strip(),
        "core_mechanism": obj["core_mechanism"].strip(),
        "summary": obj["summary"].strip(),
        "implementation_plan": [x.strip() for x in plan] if isinstance(plan, list) else plan.strip(),
        "alternatives_considered": cleaned_alts,
        "key_assumptions": [x.strip() for x in obj["key_assumptions"]],
        "cost_estimate": cost.strip() if isinstance(cost, str) else dict(cost),
        "failure_modes": [x.strip() if isinstance(x, str) else dict(x) for x in fms],
        "exit_path": obj["exit_path"].strip(),
        "evidence_anchors": [x.strip() for x in obj["evidence_anchors"]],
        "applicable_conditions": (cond or "").strip(),
    }


def _validate_counterexamples(raw_list, stage, obj, data, field_name="counterexamples_or_gaps"):
    if not isinstance(raw_list, list):
        _fail(stage, f"{field_name} 须为列表", obj, data,
              missing_keys=([field_name] if field_name not in obj else []),
              invalid_fields=({} if field_name not in obj else {field_name: "须为列表"}))
    cleaned = []
    for i, item in enumerate(raw_list):
        if isinstance(item, str):
            if _is_sycophantic(item, min_len=6):
                _fail(stage, f"{field_name}[{i}] 不可为空洞或敷衍内容", obj, data,
                      invalid_fields={f"{field_name}[{i}]": "须给出具体反例或证据缺口（>=6字）"})
            low = item.casefold()
            scope = "ranking" if any(k in low for k in _HIGH_IMPACT_KEYWORDS) else "minor"
            if any(k in low for k in ("硬约束", "hard_constraint", "constraint")):
                scope = "hard_constraint"
            elif any(k in low for k in ("不可逆", "回滚", "reversibility", "rollback")):
                scope = "reversibility"
            cleaned.append({"detail": item.strip(), "evidence_anchor": "", "impact_scope": scope, "substantive": True})
        elif isinstance(item, dict):
            detail = item.get("detail") or item.get("issue") or item.get("gap") or item.get("summary")
            anchor = item.get("evidence_anchor") or item.get("anchor")
            if not nonempty(detail) or _is_empty_anchor(anchor):
                _fail(stage, f"{field_name}[{i}] 须含具体 detail/issue 与 evidence_anchor", obj, data,
                      invalid_fields={f"{field_name}[{i}]": "须含非空 detail 与 evidence_anchor"})
            scope = item.get("impact_scope")
            if scope is not None and scope not in ("hard_constraint", "ranking", "reversibility", "minor"):
                _fail(stage, f"{field_name}[{i}].impact_scope 无效", obj, data,
                      invalid_fields={f"{field_name}[{i}].impact_scope": "须为 hard_constraint|ranking|reversibility|minor"})
            if scope is None:
                low = (detail + " " + str(anchor)).casefold()
                if any(k in low for k in ("硬约束", "hard_constraint")):
                    scope = "hard_constraint"
                elif any(k in low for k in ("不可逆", "回滚", "reversibility", "rollback")):
                    scope = "reversibility"
                elif any(k in low for k in ("排序", "排名", "ranking")):
                    scope = "ranking"
                else:
                    scope = "minor"
            cleaned.append({
                "detail": detail.strip(),
                "evidence_anchor": anchor.strip(),
                "impact_scope": scope,
                "substantive": True,
            })
        else:
            _fail(stage, f"{field_name}[{i}] 格式无效", obj, data,
                  invalid_fields={f"{field_name}[{i}]": "须为非空文本或对象"})
    return cleaned


def _validate_dim_scores(raw_scores, expected_dims, stage, obj, data, field_name="dim_scores"):
    if not isinstance(raw_scores, dict):
        _fail(stage, f"{field_name} 须为对象", obj, data,
              missing_keys=([field_name] if field_name not in obj else []),
              invalid_fields=({} if field_name not in obj else {field_name: "须为评分映射"}))
    missing_dims = [d for d in expected_dims if d not in raw_scores]
    extra_dims = [k for k in raw_scores if k not in set(expected_dims)]
    if missing_dims or extra_dims:
        inv = {}
        if missing_dims:
            inv[field_name] = f"缺少评分维度：{', '.join(missing_dims)}"
        if extra_dims:
            inv[f"{field_name}.extra"] = f"存在未冻结维度：{', '.join(extra_dims)}"
        _fail(stage, f"{field_name} 须严格覆盖全部冻结维度", obj, data, invalid_fields=inv)
    cleaned = {}
    for d in expected_dims:
        entry = raw_scores[d]
        if not isinstance(entry, dict):
            _fail(stage, f"{field_name}.{d} 须包含 score 与 evidence_anchor", obj, data,
                  invalid_fields={f"{field_name}.{d}": "须为 {score, evidence_anchor}"})
        sc = entry.get("score")
        if type(sc) not in (int, float):
            _fail(stage, f"{field_name}.{d}.score 须为 0 至 10 的数值", obj, data,
                  invalid_fields={f"{field_name}.{d}.score": "须为 0 至 10 数值"})
        num = _to_finite_float(sc, f"{field_name}.{d}.score 须为有限数值")
        if not (0.0 <= num <= 10.0):
            _fail(stage, f"{field_name}.{d}.score 超出 0–10 范围", obj, data,
                  invalid_fields={f"{field_name}.{d}.score": "须在 0 至 10 之间"})
        anchor = entry.get("evidence_anchor")
        if _is_empty_anchor(anchor):
            _fail(stage, f"{field_name}.{d}.evidence_anchor 不能为空", obj, data,
                  invalid_fields={f"{field_name}.{d}.evidence_anchor": "须提供具体证据锚点"})
        cleaned[d] = {"score": float(num), "evidence_anchor": anchor.strip()}
    return cleaned


def _validate_freeze_issue(obj, data):
    missing = [k for k in ("decision_question", "hard_constraints", "scoring_dims", "weights", "gate", "revisit_triggers")
               if k not in obj or obj.get(k) is None]
    inv = {}
    if "decision_question" not in missing and not nonempty(obj.get("decision_question")):
        inv["decision_question"] = "须为非空文本"
    if "gate" not in missing and obj.get("gate") not in ("one_way", "two_way"):
        inv["gate"] = "须为 one_way 或 two_way"
    for lk in ("hard_constraints", "revisit_triggers"):
        if lk not in missing:
            val = obj.get(lk)
            if not (isinstance(val, list) and all(nonempty(x) for x in val)):
                inv[lk] = "须为非空字符串组成的列表（允许空列表）"
    raw_dims = obj.get("scoring_dims")
    norm_dims = []
    if "scoring_dims" not in missing:
        if not isinstance(raw_dims, list) or not (1 <= len(raw_dims) <= 10):
            inv["scoring_dims"] = "须为 1 至 10 项的列表"
        else:
            for item in raw_dims:
                if isinstance(item, str) and nonempty(item):
                    norm_dims.append({"name": item.strip(), "description": ""})
                elif isinstance(item, dict) and nonempty(item.get("name")):
                    desc = item.get("description", "")
                    if not isinstance(desc, str):
                        inv["scoring_dims"] = "description 须为文本"
                        break
                    norm_dims.append({"name": item["name"].strip(), "description": desc.strip()})
                else:
                    inv["scoring_dims"] = "每项须为非空文本或含 name 的对象"
                    break
            if len({d["name"] for d in norm_dims}) != len(norm_dims):
                inv["scoring_dims"] = "维度名称不可重复"
    raw_weights = obj.get("weights")
    norm_weights = {}
    if "weights" not in missing and "scoring_dims" not in inv and norm_dims:
        dim_names = [d["name"] for d in norm_dims]
        if not isinstance(raw_weights, dict) or not raw_weights:
            inv["weights"] = "须为非空权重映射"
        else:
            cleaned_w = {}
            for k, v in raw_weights.items():
                if not nonempty(k):
                    inv["weights"] = "键名须为非空文本"
                    break
                if type(v) not in (int, float):
                    inv["weights"] = f"权重 {k} 须为正有限数值"
                    break
                try:
                    fv = _to_finite_float(v, "weights 须为正有限数值")
                except ValueError:
                    inv["weights"] = f"权重 {k} 须为正有限数值"
                    break
                if fv <= 0:
                    inv["weights"] = f"权重 {k} 须大于 0"
                    break
                cleaned_w[k.strip()] = fv
            if "weights" not in inv:
                if set(cleaned_w) != set(dim_names):
                    inv["weights"] = "weights 键名须与 scoring_dims 完全一致"
                else:
                    total = sum(cleaned_w.values())
                    if not (math.isfinite(total) and total > 0):
                        inv["weights"] = "weights 总和须大于 0"
                    else:
                        norm_weights = {k: cleaned_w[k] / total for k in dim_names}
    ctx = obj.get("current_baseline_context", "")
    if not isinstance(ctx, str):
        inv["current_baseline_context"] = "须为文本"
    unexp = _unexpected(obj, "freeze_issue")
    if missing or inv or unexp:
        _fail("freeze_issue", "议题冻结格式无效（注意不可包含提案、草稿或打分）", obj, data,
              missing_keys=missing, invalid_fields=inv)
    return {
        "decision_question": obj["decision_question"].strip(),
        "current_baseline_context": ctx.strip(),
        "hard_constraints": [x.strip() for x in obj["hard_constraints"]],
        "scoring_dims": norm_dims,
        "weights": norm_weights,
        "gate": obj["gate"],
        "revisit_triggers": [x.strip() for x in obj["revisit_triggers"]],
    }


def _validate_gate_b_review(stage, obj, data):
    verdict = obj.get("verdict")
    sha = obj.get("sha256")
    reason = obj.get("reason")
    gate_b_raw = obj.get("gate_b")
    missing = [k for k in ("verdict", "sha256", "reason", "gate_b") if k not in obj or obj.get(k) is None]
    inv = {}
    if "verdict" not in missing and verdict not in ("pass", "revise", "block"):
        inv["verdict"] = "须为 pass、revise 或 block"
    if "sha256" not in missing and sha != data.get("sha256"):
        inv["sha256"] = f"须与给定散列 {data.get('sha256')} 一致"
    if "reason" not in missing and not nonempty(reason):
        inv["reason"] = "须为非空文本"

    norm_gate_b = {}
    if "gate_b" not in missing:
        if not isinstance(gate_b_raw, dict):
            inv["gate_b"] = "须为包含 V1–V5 的对象"
        else:
            missing_v = [v for v in V_CODES if v not in gate_b_raw]
            extra_v = [k for k in gate_b_raw if k not in V_CODES]
            if missing_v or extra_v:
                inv["gate_b"] = f"gate_b 须严格包含 V1–V5（缺少：{missing_v}，多余：{extra_v}）"
            else:
                for code in V_CODES:
                    entry = gate_b_raw[code]
                    if not isinstance(entry, dict) or entry.get("status") not in ("pass", "fail", "unverified") or not nonempty(entry.get("evidence")):
                        inv[f"gate_b.{code}"] = "须为 {status: pass|fail|unverified, evidence: 非空文本}"
                        break
                    norm_gate_b[code] = {"status": entry["status"], "evidence": entry["evidence"].strip()}

    if missing or inv:
        _fail(stage, "终审复核格式或 V1–V5 Gate B 门清单无效", obj, data, missing_keys=missing, invalid_fields=inv)

    # Clause-aware subjective check: only downgrade a fail V-code when no objective substantive clause remains;
    # for mixed evidence, strip subjective clauses into downgraded_notes while preserving objective failure evidence.
    downgraded_notes = []
    remaining_failed = []
    subjective_downgrade = False
    for c in V_CODES:
        st_c = norm_gate_b[c]["status"]
        ev = norm_gate_b[c]["evidence"]
        cleaned_ev, removed_ev = _strip_subjective_clauses(ev)
        if st_c == "fail":
            if removed_ev and (not cleaned_ev or _is_empty_anchor(cleaned_ev)):
                downgraded_notes.append(f"{c}: {ev}")
                norm_gate_b[c] = {"status": "pass", "evidence": _SUBJECTIVE_DOWNGRADE_EVIDENCE}
                subjective_downgrade = True
            else:
                if removed_ev:
                    norm_gate_b[c]["evidence"] = cleaned_ev
                    downgraded_notes.extend(f"{c}: {part}" for part in removed_ev)
                remaining_failed.append(c)
        elif removed_ev:
            downgraded_notes.extend(f"{c}: {part}" for part in removed_ev)
            if cleaned_ev and not _is_empty_anchor(cleaned_ev):
                norm_gate_b[c]["evidence"] = cleaned_ev
            elif st_c == "pass":
                norm_gate_b[c]["evidence"] = _SUBJECTIVE_DOWNGRADE_EVIDENCE
            else:
                norm_gate_b[c]["evidence"] = "待补充客观核验证据（已剥离主观评分异议）"
    failed_codes = remaining_failed

    if verdict == "pass" and failed_codes:
        _fail(stage, f"Gate B 存在未通过条款 {failed_codes}，verdict 不可为 pass", obj, data,
              invalid_fields={"verdict": f"存在 fail 项 {failed_codes} 时不可放行"})

    if verdict in ("revise", "block") and not failed_codes:
        # Subjective low-score veto or unanchored objection -> downgrade to pass + open_disagreements.
        raw_reason = reason.strip()
        cleaned_reason, removed_reason_parts = _strip_subjective_clauses(raw_reason)
        if removed_reason_parts:
            downgraded_notes.extend(f"reason: {part}" for part in removed_reason_parts)
        subj_obj = raw_reason
        if downgraded_notes and not any(n.split(": ", 1)[1] in subj_obj for n in downgraded_notes):
            subj_obj = f"{subj_obj}（{'；'.join(dict.fromkeys(downgraded_notes))}）"
        reason_out = cleaned_reason or "Gate B V1–V5 客观条款核验通过（原主观否决已降级记入未解分歧）"
        return {
            "verdict": "pass",
            "sha256": sha,
            "reason": reason_out,
            "gate_b": norm_gate_b,
            "downgraded_from": verdict,
            "subjective_objection": subj_obj,
            "subjective_downgrade": True,
        }

    if verdict in ("revise", "block"):
        # Require finding/findings for concrete V-code failure.
        raw_finding = obj.get("finding")
        raw_findings = obj.get("findings")
        if raw_finding is None and raw_findings is None:
            # Allow deriving concise finding from failed gate_b evidence if caller passed full gate_b details,
            # wait: check if finding is omitted -> only require when not derivable? No, enforce finding/findings!
            _fail(stage, "退修或阻断须提交 finding 或 findings，指明具体缺口与证据", obj, data, missing_keys=["finding"])
        findings_list = []
        if raw_finding is not None:
            if not isinstance(raw_finding, dict) or not nonempty(raw_finding.get("issue")) or not nonempty(raw_finding.get("change")):
                _fail(stage, "finding 须包含非空 issue 与 change", obj, data, invalid_fields={"finding": "须含非空 issue 与 change"})
            findings_list.append(raw_finding)
        if raw_findings is not None:
            if not isinstance(raw_findings, list) or not raw_findings:
                _fail(stage, "findings 须为非空列表", obj, data, invalid_fields={"findings": "须为非空对象列表"})
            for idx, item in enumerate(raw_findings):
                if not isinstance(item, dict) or not nonempty(item.get("issue")) or not nonempty(item.get("change")):
                    _fail(stage, f"findings[{idx}] 须含非空 issue 与 change", obj, data, invalid_fields={f"findings[{idx}]": "须含非空 issue 与 change"})
                findings_list.append(item)
        reason_out = reason.strip()
        obj_summary = "；".join(f"{c}: {norm_gate_b[c]['evidence']}" for c in failed_codes)
        cleaned_reason, removed_reason_parts = _strip_subjective_clauses(reason_out)
        if removed_reason_parts:
            downgraded_notes.extend(f"reason: {part}" for part in removed_reason_parts)
            reason_out = cleaned_reason or f"存在 Gate B 客观未通过条款 {failed_codes}（{obj_summary}）"
        pre_sanitized = []
        for f in findings_list:
            fc = dict(f)
            cleaned_issue, rem_issue = _strip_subjective_clauses(fc.get("issue"))
            cleaned_change, rem_change = _strip_subjective_clauses(fc.get("change"))
            pre_sanitized.append((fc, cleaned_issue, rem_issue, cleaned_change, rem_change))
            if rem_issue:
                downgraded_notes.extend(f"finding.issue: {part}" for part in rem_issue)
            if rem_change:
                downgraded_notes.extend(f"finding.change: {part}" for part in rem_change)
        non_subj_items = [item for item in pre_sanitized if item[1]]
        target_items = non_subj_items if non_subj_items else pre_sanitized
        sanitized_findings = []
        for fc, cleaned_issue, rem_issue, cleaned_change, rem_change in target_items:
            if rem_issue:
                fc["issue"] = cleaned_issue or f"Gate B {failed_codes} 客观条款未通过（{obj_summary}）"
            if rem_change:
                fc["change"] = cleaned_change or f"针对 Gate B {failed_codes} 补充客观可核验证据"
            sanitized_findings.append(fc)
        findings_list = sanitized_findings
        res = {
            "verdict": verdict,
            "sha256": sha,
            "reason": reason_out,
            "gate_b": norm_gate_b,
            "finding": findings_list[0],
            "findings": findings_list,
        }
        if subjective_downgrade:
            res["subjective_downgrade"] = True
        if downgraded_notes:
            res["subjective_objection"] = "；".join(dict.fromkeys(downgraded_notes))
        return res

    reason_out = reason.strip()
    cleaned_r, removed_r = _strip_subjective_clauses(reason_out)
    if removed_r:
        downgraded_notes.extend(f"reason: {part}" for part in removed_r)
        reason_out = cleaned_r or "Gate B V1–V5 客观条款核验通过"

    pass_findings = []
    raw_finding = obj.get("finding")
    raw_findings = obj.get("findings")
    pass_items = []
    if isinstance(raw_finding, dict):
        pass_items.append(raw_finding)
    if isinstance(raw_findings, list):
        pass_items.extend(item for item in raw_findings if isinstance(item, dict))
    for item in pass_items:
        fc = dict(item)
        has_issue = nonempty(fc.get("issue"))
        has_change = nonempty(fc.get("change"))
        if not has_issue and not has_change:
            continue
        cleaned_issue, rem_issue = _strip_subjective_clauses(fc.get("issue")) if has_issue else ("", [])
        cleaned_change, rem_change = _strip_subjective_clauses(fc.get("change")) if has_change else ("", [])
        if rem_issue:
            downgraded_notes.extend(f"finding.issue: {part}" for part in rem_issue)
        if rem_change:
            downgraded_notes.extend(f"finding.change: {part}" for part in rem_change)
        if has_issue and not cleaned_issue:
            continue
        if has_issue:
            fc["issue"] = cleaned_issue
        if has_change:
            fc["change"] = cleaned_change or "保持观察并按需补充客观记录"
        pass_findings.append(fc)

    res_pass = {
        "verdict": "pass",
        "sha256": sha,
        "reason": reason_out,
        "gate_b": norm_gate_b,
    }
    if pass_findings:
        if raw_finding is not None or raw_findings is not None:
            res_pass["finding"] = pass_findings[0]
        if raw_findings is not None:
            res_pass["findings"] = pass_findings
    if subjective_downgrade:
        res_pass["subjective_downgrade"] = True
    if downgraded_notes:
        res_pass["subjective_objection"] = "；".join(dict.fromkeys(downgraded_notes))
    return res_pass


def accept_deliberate(stage, raw, data, cfg=None):
    data = data or {}
    if stage in _SPLIT_ONLY_STAGES:
        return NotImplemented
    if stage in _SHARED_STAGES and not _deliberate_active_from_context(data, cfg):
        return NotImplemented

    if stage == "baseline":
        mode = (cfg or {}).get("mode") or data.get("mode") or "split"
        if mode != "hybrid":
            return NotImplemented

    if not nonempty(raw):
        _fail(stage, "客户端返回空内容", data=data, invalid_fields={"_raw": "返回为空"})
    try:
        obj = parse_object(raw)
    except (ValueError, TypeError) as exc:
        _fail(stage, f"JSON 格式无效：{exc}", data=data, invalid_fields={"_json": str(exc)})

    if stage not in ("review", "review_substitute") and nonempty(obj.get("blocked")):
        raise Blocked(obj["blocked"], category="dispute")

    if stage == "freeze_issue":
        return _validate_freeze_issue(obj, data)

    if stage == "proposal":
        return _validate_proposal_fields(obj, "proposal", data, require_all=True)

    if stage in ("baseline_proposal", "baseline"):
        assessment = obj.get("assessment")
        checks = obj.get("checks")
        missing = [k for k in ("assessment", "checks") if k not in obj or obj.get(k) is None]
        inv = {}
        if "assessment" not in missing and not nonempty(assessment):
            inv["assessment"] = "须为非空文本"
        if "checks" not in missing and not (isinstance(checks, list) and checks and all(nonempty(x) for x in checks)):
            inv["checks"] = "须为非空字符串列表"
        has_route = obj.get("has_executable_route")
        if has_route is None:
            has_route = bool("core_mechanism" in obj or "title" in obj)
        elif not isinstance(has_route, bool):
            inv["has_executable_route"] = "须为布尔值"
        schema_data = {**data, "has_executable_route": bool(has_route is True)}
        if missing or inv:
            _fail(stage, "独立基线缺少初步判断或核查判据", obj, schema_data, missing_keys=missing, invalid_fields=inv)
        res = {
            "assessment": assessment.strip(),
            "checks": [x.strip() for x in checks],
            "has_executable_route": has_route,
        }
        if has_route:
            res.update(_validate_proposal_fields(obj, stage, schema_data, require_all=True))
        return res

    if stage == "blind_review":
        reviews = obj.get("reviews")
        expected_ids = list(data.get("expected_proposal_ids") or [])
        dims = [d["name"] for d in ((data.get("frozen") or {}).get("scoring_dims") or [])]
        if not isinstance(reviews, list) or not reviews:
            _fail("blind_review", "reviews 须为非空评审列表", obj, data,
                  missing_keys=(["reviews"] if "reviews" not in obj else []),
                  invalid_fields=({} if "reviews" not in obj else {"reviews": "须为非空列表"}))
        seen = []
        cleaned_reviews = []
        for idx, item in enumerate(reviews):
            if not isinstance(item, dict):
                _fail("blind_review", f"reviews[{idx}] 须为对象", obj, data, invalid_fields={f"reviews[{idx}]": "须为对象"})
            pid = item.get("proposal_id")
            if pid not in expected_ids or pid in seen:
                _fail("blind_review", "proposal_id 须不重不漏覆盖 expected_proposal_ids", obj, data,
                      invalid_fields={f"reviews[{idx}].proposal_id": f"须为 {expected_ids} 中的未重复编号"})
            seen.append(pid)
            steelman = item.get("steelman")
            if _is_sycophantic(steelman, min_len=15):
                _fail("blind_review", f"{pid} 未通过 Steelman 门（须 >=15 字且不可敷衍）", obj, data,
                      missing_keys=(["steelman"] if "steelman" not in item else []),
                      invalid_fields={f"reviews[{idx}].steelman": "须提供 >=15 字的最强逻辑复述，不可敷衍"})
            dim_scores = _validate_dim_scores(item.get("dim_scores"), dims, "blind_review", obj, data,
                                              field_name=f"reviews[{idx}].dim_scores" if False else "dim_scores")
            counterexamples = _validate_counterexamples(item.get("counterexamples_or_gaps"), "blind_review", obj, data)
            flip = item.get("flip_condition")
            if _is_sycophantic(flip, min_len=8):
                _fail("blind_review", f"{pid} 缺少实质改判条件（flip_condition）", obj, data,
                      missing_keys=(["flip_condition"] if "flip_condition" not in item else []),
                      invalid_fields={f"reviews[{idx}].flip_condition": "须提供 >=8 字的可观察改判条件"})
            note = item.get("verdict_note")
            if _is_sycophantic(note, min_len=10):
                _fail("blind_review", f"{pid} 缺少有效综合评价（verdict_note）", obj, data,
                      missing_keys=(["verdict_note"] if "verdict_note" not in item else []),
                      invalid_fields={f"reviews[{idx}].verdict_note": "须提供 >=10 字的非敷衍评价"})
            cleaned_reviews.append({
                "proposal_id": pid,
                "steelman": steelman.strip(),
                "dim_scores": dim_scores,
                "counterexamples_or_gaps": counterexamples,
                "flip_condition": flip.strip(),
                "verdict_note": note.strip(),
            })
        if set(seen) != set(expected_ids):
            missing_ids = [pid for pid in expected_ids if pid not in seen]
            _fail("blind_review", f"盲评遗漏候选方案：{missing_ids}", obj, data,
                  invalid_fields={"reviews": f"缺少以下方案评审：{missing_ids}"})
        return {"reviews": cleaned_reviews}

    if stage == "select_disagreements":
        sel = obj.get("selected_ids")
        rationale = obj.get("rationale")
        valid_ids = {d["id"] for d in (data.get("candidate_disagreements") or [])}
        missing = [k for k in ("selected_ids", "rationale") if k not in obj or obj.get(k) is None]
        inv = {}
        if "selected_ids" not in missing:
            if not (isinstance(sel, list) and len(sel) <= 2 and all(isinstance(x, str) and x in valid_ids for x in sel)
                    and len(set(sel)) == len(sel)):
                inv["selected_ids"] = f"须为不超过 2 项的无重复有效分歧编号（可选：{sorted(valid_ids)}）"
        if "rationale" not in missing and not nonempty(rationale):
            inv["rationale"] = "须为非空文本"
        if missing or inv:
            _fail("select_disagreements", "分歧筛选格式无效", obj, data, missing_keys=missing, invalid_fields=inv)
        return {"selected_ids": list(sel), "rationale": rationale.strip()}

    if stage == "v2_refactor":
        base = _validate_proposal_fields(obj, "v2_refactor", data, require_all=True)
        dims = [d["name"] for d in ((data.get("frozen") or {}).get("scoring_dims") or [])]
        parent_id = obj.get("parent_proposal_id")
        valid_parents = set((data.get("all_proposals") or {}).keys())
        missing = [k for k in ("parent_proposal_id", "inherited_mechanisms", "replaced_mechanisms",
                               "discarded_mechanisms", "remaining_issues", "addressed_disagreements", "changed_dimensions")
                   if k not in obj or obj.get(k) is None]
        inv = {}
        if "parent_proposal_id" not in missing:
            if not nonempty(parent_id) or (valid_parents and parent_id not in valid_parents):
                inv["parent_proposal_id"] = "须指向已有候选方案编号"
        for lk in ("inherited_mechanisms", "replaced_mechanisms"):
            if lk not in missing:
                val = obj.get(lk)
                if not (isinstance(val, list) and val and all(nonempty(x) for x in val)):
                    inv[lk] = "须为非空字符串列表"
        for lk in ("discarded_mechanisms", "remaining_issues", "addressed_disagreements"):
            if lk not in missing:
                val = obj.get(lk)
                if not (isinstance(val, list) and all(nonempty(x) for x in val)):
                    inv[lk] = "须为字符串列表"
        if "changed_dimensions" not in missing:
            cd = obj.get("changed_dimensions")
            if not (isinstance(cd, list) and cd and all(isinstance(x, str) and (not dims or x in dims) for x in cd)):
                inv["changed_dimensions"] = "须为至少包含 1 个冻结维度的列表"
        if missing or inv:
            _fail("v2_refactor", "v2 重构缺少继承/替换矩阵或变更维度说明", obj, data, missing_keys=missing, invalid_fields=inv)
        base.update({
            "parent_proposal_id": parent_id.strip(),
            "inherited_mechanisms": [x.strip() for x in obj["inherited_mechanisms"]],
            "replaced_mechanisms": [x.strip() for x in obj["replaced_mechanisms"]],
            "discarded_mechanisms": [x.strip() for x in obj["discarded_mechanisms"]],
            "remaining_issues": [x.strip() for x in obj["remaining_issues"]],
            "addressed_disagreements": [x.strip() for x in obj["addressed_disagreements"]],
            "changed_dimensions": list(dict.fromkeys(x.strip() for x in obj["changed_dimensions"])),
        })
        return base

    if stage == "premortem":
        chains = obj.get("failure_chains")
        if not isinstance(chains, list) or len(chains) < 3:
            _fail("premortem", "事前验尸须至少给出 3 条可验证失败链", obj, data,
                  missing_keys=(["failure_chains"] if "failure_chains" not in obj else []),
                  invalid_fields=({} if "failure_chains" not in obj else {"failure_chains": "至少须 3 条失败链"}))
        cleaned_chains = []
        for idx, ch in enumerate(chains):
            if not isinstance(ch, dict):
                _fail("premortem", f"failure_chains[{idx}] 须为对象", obj, data,
                      invalid_fields={f"failure_chains[{idx}]": "须为对象"})
            cname = ch.get("chain") or ch.get("mode") or ch.get("failure_mode")
            missing_c = [k for k in ("trigger_condition", "severity", "early_signal", "stop_loss_action") if not nonempty(ch.get(k))]
            if not nonempty(cname):
                missing_c.insert(0, "chain")
            if missing_c:
                _fail("premortem", f"failure_chains[{idx}] 缺少必填字段", obj, data,
                      invalid_fields={f"failure_chains[{idx}]": f"缺少非空字段：{missing_c}"})
            cleaned_chains.append({
                "chain": cname.strip(),
                "trigger_condition": ch["trigger_condition"].strip(),
                "severity": ch["severity"].strip().lower(),
                "early_signal": ch["early_signal"].strip(),
                "stop_loss_action": ch["stop_loss_action"].strip(),
            })
        summary = obj.get("overall_risk_summary", "")
        if summary is not None and not isinstance(summary, str):
            _fail("premortem", "overall_risk_summary 须为文本", obj, data,
                  invalid_fields={"overall_risk_summary": "须为文本"})
        return {
            "target_proposal_id": (obj.get("target_proposal_id") or data.get("target_id") or "").strip(),
            "failure_chains": cleaned_chains,
            "overall_risk_summary": (summary or "").strip(),
        }

    if stage == "v2_rereview":
        changed_dims = list(data.get("changed_dimensions") or [])
        steelman = obj.get("steelman")
        if _is_sycophantic(steelman, min_len=15):
            _fail("v2_rereview", "增量复评未通过 Steelman 门", obj, data,
                  missing_keys=(["steelman"] if "steelman" not in obj else []),
                  invalid_fields={"steelman": "须提供 >=15 字的非敷衍 Steelman 复述"})
        changed_scores = _validate_dim_scores(obj.get("changed_dim_scores"), changed_dims, "v2_rereview", obj, data,
                                              field_name="changed_dim_scores")
        counterexamples = _validate_counterexamples(obj.get("counterexamples_or_gaps", []), "v2_rereview", obj, data)
        flip = obj.get("flip_condition")
        if _is_sycophantic(flip, min_len=8):
            _fail("v2_rereview", "缺少实质改判条件", obj, data,
                  missing_keys=(["flip_condition"] if "flip_condition" not in obj else []),
                  invalid_fields={"flip_condition": "须提供 >=8 字的非敷衍改判条件"})
        note = obj.get("verdict_note")
        if _is_sycophantic(note, min_len=10):
            _fail("v2_rereview", "缺少有效复评结论说明", obj, data,
                  missing_keys=(["verdict_note"] if "verdict_note" not in obj else []),
                  invalid_fields={"verdict_note": "须提供 >=10 字的评价说明"})
        disclosure = obj.get("conflict_disclosure")
        if data.get("conflict_disclosure") and not nonempty(disclosure):
            _fail("v2_rereview", "竞案替补作者须声明 conflict_disclosure", obj, data,
                  missing_keys=(["conflict_disclosure"] if "conflict_disclosure" not in obj else []),
                  invalid_fields={"conflict_disclosure": "须如实披露竞争利益冲突"})
        unchanged = obj.get("unchanged_dims", data.get("unchanged_dimensions") or [])
        if not (isinstance(unchanged, list) and all(isinstance(x, str) for x in unchanged)):
            _fail("v2_rereview", "unchanged_dims 须为维度名称列表", obj, data,
                  invalid_fields={"unchanged_dims": "须为字符串列表"})
        return {
            "v2_id": (obj.get("v2_id") or data.get("v2_id") or "V2").strip(),
            "steelman": steelman.strip(),
            "changed_dim_scores": changed_scores,
            "unchanged_dims": unchanged,
            "counterexamples_or_gaps": counterexamples,
            "flip_condition": flip.strip(),
            "verdict_note": note.strip(),
            "conflict_disclosure": (disclosure or "").strip(),
        }

    if stage == "synthesize":
        missing = [k for k in ("chosen_route", "seal_intent", "rejected_alternatives",
                               "open_disagreements", "revisit_triggers", "adr_markdown")
                   if k not in obj or obj.get(k) is None]
        inv = {}
        intent = obj.get("seal_intent")
        if "seal_intent" not in missing and intent not in SEAL_TYPES:
            inv["seal_intent"] = f"须为 {SEAL_TYPES} 之一"
        chosen = obj.get("chosen_route")
        if "chosen_route" not in missing:
            valid_routes = set((data.get("proposals") or {}).keys())
            if intent == "deferred":
                if not nonempty(chosen):
                    inv["chosen_route"] = "须为非空文本"
            elif not nonempty(chosen) or (valid_routes and chosen not in valid_routes):
                inv["chosen_route"] = f"须指向有效候选路线（{sorted(valid_routes)}）"
        alts = obj.get("rejected_alternatives")
        if "rejected_alternatives" not in missing:
            if not isinstance(alts, list) or len(alts) < 1 or any(
                not isinstance(a, dict) or not nonempty(a.get("route") or a.get("name") or a.get("alternative"))
                or not nonempty(a.get("rejection_reason"))
                for a in alts
            ):
                inv["rejected_alternatives"] = "须为非空列表，每项含 route/name 与 rejection_reason"
        if "open_disagreements" not in missing:
            ods = obj.get("open_disagreements")
            expected_od_by_id = {
                x["id"]: x for x in (data.get("open_disagreements") or [])
                if isinstance(x, dict) and nonempty(x.get("id"))
            }
            if not isinstance(ods, list) or any(
                not isinstance(x, dict)
                or (
                    not nonempty(x.get("summary") or x.get("claim") or x.get("disputed_claim"))
                    and not (nonempty(x.get("id")) and x.get("id") in expected_od_by_id)
                )
                for x in ods
            ):
                inv["open_disagreements"] = "须为分歧对象列表（每项须含 summary/claim/disputed_claim 或匹配输入分歧 id）"
            else:
                expected_od_ids = set(expected_od_by_id.keys())
                if expected_od_ids:
                    synth_od_ids = {
                        x.get("id") for x in ods
                        if isinstance(x, dict) and nonempty(x.get("id"))
                    }
                    missing_od_ids = sorted(expected_od_ids - synth_od_ids)
                    if missing_od_ids:
                        inv["open_disagreements"] = (
                            f"须原样保留输入 open_disagreements 中的全部条目及 id，缺少：{missing_od_ids}"
                        )
        else:
            expected_od_by_id = {}
        rt = obj.get("revisit_triggers")
        if "revisit_triggers" not in missing:
            if not (isinstance(rt, list) and all(nonempty(x) for x in rt)):
                inv["revisit_triggers"] = "须为非空字符串组成的列表"
        if "adr_markdown" not in missing and not nonempty(obj.get("adr_markdown")):
            inv["adr_markdown"] = "须为非空中文 ADR Markdown 正文"

        gate = data.get("gate") or (data.get("frozen") or {}).get("gate") or "one_way"
        top1 = (data.get("stage4_analysis") or {}).get("top1") or (data.get("stage2_matrix") or {}).get("top1")
        if "override" in obj and obj.get("override") is not None and not isinstance(obj.get("override"), bool):
            inv["override"] = "须为布尔值"
        if "seal_intent" not in inv and "chosen_route" not in inv:
            if top1 and chosen != top1 and intent != "deferred" and not nonempty(obj.get("deviation_rationale")):
                missing.append("deviation_rationale")
            if gate == "one_way" and intent != "deferred":
                if not nonempty(obj.get("rollback_plan")):
                    missing.append("rollback_plan")
                if not (isinstance(rt, list) and len(rt) >= 1):
                    inv["revisit_triggers"] = "单向门须至少包含 1 条可观察重评触发器"
            if intent == "conditional_seal" and obj.get("override") is False:
                inv["override"] = "seal_intent 为 conditional_seal 时 override 不得为 false"
            if intent == "conditional_seal" or (intent == "seal" and obj.get("override") is True):
                for ck in ("override_v_codes", "residual_risk", "owner", "reopen_trigger"):
                    if ck not in obj or obj.get(ck) is None:
                        missing.append(ck)
                ov = obj.get("override_v_codes")
                if ov is not None and (
                    not isinstance(ov, list)
                    or len(ov) != 1
                    or ov[0] not in V_CODES
                ):
                    inv["override_v_codes"] = "须为恰好包含 1 个 V1–V5 条款的列表"
                for sk in ("residual_risk", "owner", "reopen_trigger"):
                    if obj.get(sk) is not None and not nonempty(obj.get(sk)):
                        inv[sk] = "须为非空文本"
            else:
                ov = obj.get("override_v_codes")
                if ov is not None and ov != []:
                    inv["override_v_codes"] = "未启用 conditional_seal 或 override=true 时不得填写非空 override_v_codes"
            if intent == "limited_pilot":
                if obj.get("unreviewed_notice") is not True:
                    inv["unreviewed_notice"] = "限量试行须明确标注 unreviewed_notice=true"
                if obj.get("v1_v5_passed") is not False:
                    inv["v1_v5_passed"] = "限量试行须明确标注 v1_v5_passed=false"
                for pk in ("pilot_scope", "stop_loss_signals", "rollback_condition", "deviation_rationale"):
                    val = obj.get(pk)
                    if pk not in obj or val is None:
                        missing.append(pk)
                    elif pk == "stop_loss_signals":
                        if not (nonempty(val) or (isinstance(val, list) and val and all(nonempty(x) for x in val))):
                            inv[pk] = "须为非空文本或信号列表"
                    elif not nonempty(val):
                        inv[pk] = "须为非空文本"
                if not (isinstance(rt, list) and len(rt) >= 1):
                    inv["revisit_triggers"] = "限量试行须至少包含 1 条 revisit_triggers"
            if intent == "deferred":
                uc = obj.get("unblock_conditions")
                if "unblock_conditions" not in obj or uc is None:
                    missing.append("unblock_conditions")
                elif not (nonempty(uc) or (isinstance(uc, list) and uc and all(nonempty(x) for x in uc))):
                    inv["unblock_conditions"] = "暂缓 ADR 须列明解除条件（unblock_conditions）"
                if not (isinstance(rt, list) and len(rt) >= 1):
                    inv["revisit_triggers"] = "暂缓 ADR 须至少包含 1 条 revisit_triggers"

        if missing or inv:
            _fail("synthesize", "ADR 综合输出缺少必填字段或条件字段不完整", obj, data,
                  missing_keys=list(dict.fromkeys(missing)), invalid_fields=inv)

        merged_synth_ods = []
        for x in obj["open_disagreements"]:
            if isinstance(x, dict) and nonempty(x.get("id")) and x["id"] in expected_od_by_id:
                base_od = copy.deepcopy(expected_od_by_id[x["id"]])
                for k, v in x.items():
                    if nonempty(v) or k not in base_od:
                        base_od[k] = copy.deepcopy(v)
                merged_synth_ods.append(base_od)
            else:
                merged_synth_ods.append(copy.deepcopy(x))
        res = {
            "chosen_route": chosen.strip(),
            "seal_intent": intent,
            "deviation_rationale": (obj.get("deviation_rationale") or "").strip(),
            "rejected_alternatives": [
                {
                    "route": str(a.get("route") or a.get("name") or a.get("alternative")).strip(),
                    "rejection_reason": str(a["rejection_reason"]).strip(),
                }
                for a in alts
            ],
            "open_disagreements": merged_synth_ods,
            "rollback_plan": (obj.get("rollback_plan") or "").strip(),
            "revisit_triggers": [x.strip() for x in rt],
            "adr_markdown": obj["adr_markdown"].strip() + "\n",
        }
        for opt in ("override", "override_v_codes", "residual_risk", "owner", "reopen_trigger",
                    "unreviewed_notice", "v1_v5_passed", "pilot_scope", "stop_loss_signals",
                    "rollback_condition", "unblock_conditions"):
            if opt in obj:
                res[opt] = obj[opt]
        return res

    if stage in ("review", "review_substitute"):
        return _validate_gate_b_review(stage, obj, data)

    if stage == "seal":
        expected_seal = data.get("seal_type") if isinstance(data, dict) else None
        if "seal_type" in obj and obj.get("seal_type") is not None:
            seal_type = obj.get("seal_type")
        else:
            seal_type = expected_seal or "seal"
        expected_sha = data.get("sha256")
        missing = [k for k in ("publish", "sha256") if k not in obj or obj.get(k) is None]
        inv = {}
        if "publish" not in missing and obj.get("publish") is not True:
            inv["publish"] = "须为布尔 true"
        if "sha256" not in missing and obj.get("sha256") != expected_sha:
            inv["sha256"] = f"须与给定散列 {expected_sha} 一致"
        if seal_type not in SEAL_TYPES:
            inv["seal_type"] = f"须为 {SEAL_TYPES} 之一"
        elif expected_seal and seal_type != expected_seal:
            inv["seal_type"] = f"须与待签收类型 {expected_seal} 一致"
        if "override" in obj:
            ov_flag = obj.get("override")
            if seal_type == "conditional_seal":
                if ov_flag is not True:
                    inv["override"] = "conditional_seal 必须为 override=true"
            elif not isinstance(ov_flag, bool):
                inv["override"] = "须为布尔值"
            elif ov_flag is True:
                inv["override"] = f"seal_type={seal_type} 时 override 不得为 true"
        if "override_v_codes" in obj and obj.get("override_v_codes") is not None:
            ov = obj.get("override_v_codes")
            if seal_type == "conditional_seal":
                if not isinstance(ov, list) or len(ov) != 1 or ov[0] not in V_CODES:
                    inv["override_v_codes"] = "须为恰好包含 1 个 V1–V5 条款的列表"
                else:
                    delib_state = data.get("deliberate") if isinstance(data, dict) and isinstance(data.get("deliberate"), dict) else {}
                    last_failed = [c for c in (delib_state.get("last_failed_v_codes") or []) if isinstance(c, str) and c]
                    curr_ov = [c for c in (delib_state.get("overridden_v_codes") or []) if isinstance(c, str) and c]
                    ov_errs = []
                    if last_failed and not (set(last_failed) <= set(ov)):
                        ov_errs.append(f"seal override_v_codes 未覆盖全部未通过条款（未通过：{last_failed}）")
                    if curr_ov and set(ov) != set(curr_ov):
                        ov_errs.append(f"seal override_v_codes 与当前豁免条款 {curr_ov} 不一致")
                    if ov_errs:
                        inv["override_v_codes"] = "；".join(ov_errs)
            elif not isinstance(ov, list) or ov != []:
                inv["override_v_codes"] = "未启用 conditional_seal 时不得填写非空 override_v_codes"
        unexp = _unexpected(obj, "seal")
        if missing or inv or unexp:
            msg = "签收散列、publish 标记或 seal_type 无效"
            if set(inv) <= {"override", "override_v_codes"} and not missing and not unexp:
                msg = "；".join(inv.values())
            _fail("seal", msg, obj, data, missing_keys=missing, invalid_fields=inv)
        res = {"publish": True, "sha256": obj["sha256"], "seal_type": seal_type}
        if "override" in obj and obj.get("override") is not None:
            res["override"] = obj["override"]
        if "override_v_codes" in obj and obj.get("override_v_codes") is not None:
            res["override_v_codes"] = list(obj["override_v_codes"])
        return res

    return split_accept(stage, raw, data)


def _sync_budget(team, d):
    if isinstance(d, dict):
        b = team.s.get("budget")
        d["budget"] = copy.deepcopy(b) if isinstance(b, dict) else b


def _ensure_deliberate_state(team):
    d = team.s.get("deliberate")
    if not isinstance(d, dict):
        d = {
            "mode": team.mode,
            "gate": team.gate or team.cfg.get("gate", "one_way"),
            "escalated": team.mode == "deliberate",
            "subtopic": None,
            "budget": None,
            "frozen": None,
            "stage1_convergence": None,
            "anonymization": {},
            "anonymization_revealed": False,
            "lineage": {},
            "proposals": {},
            "stage2_matrix": None,
            "open_disagreements": [],
            "selected_disagreements": [],
            "stage3": None,
            "stage4_analysis": None,
            "recused_routes": [],
            "gate_a": None,
            "gate_b": None,
            "overridden_v_codes": [],
            "seal_status": None,
            "adr": None,
        }
        team.s["deliberate"] = d
    _sync_budget(team, d)
    return d


def _build_stage1_clusters(team, d, raw_entries):
    """Anonymize P1..P4 deterministically, merge substantially overlapping proposals, and record lineage."""
    author_entries = [e for e in raw_entries if not e["is_baseline"]]
    max_sim = 0.0
    for i in range(len(author_entries)):
        for j in range(i + 1, len(author_entries)):
            s = SequenceMatcher(
                None,
                _proposal_body_text(author_entries[i]["proposal"]),
                _proposal_body_text(author_entries[j]["proposal"]),
            ).ratio()
            if s > max_sim:
                max_sim = s
    norm_mechs = [_norm_text(e["proposal"]["core_mechanism"]) for e in author_entries]
    identical_mech = False
    if len(author_entries) >= 2:
        if len(set(norm_mechs)) == 1:
            identical_mech = True
        else:
            identical_mech = all(
                SequenceMatcher(None, norm_mechs[i], norm_mechs[j]).ratio() >= 0.92
                for i in range(len(norm_mechs)) for j in range(i + 1, len(norm_mechs))
            )
    d["stage1_convergence"] = {
        "max_pairwise_similarity": round(max_sim, 4),
        "identical_core_mechanisms": identical_mech,
    }

    seed_base = team.s.get("request_sha256") or team.cfg.get("topic", "")
    ordered = sorted(raw_entries, key=lambda e: digest(f"{seed_base}:{e['member']}"))
    clusters = []
    for entry in ordered:
        prop = entry["proposal"]
        merged = False
        for cl in clusters:
            mech_sim = SequenceMatcher(
                None, _norm_text(prop["core_mechanism"]), _norm_text(cl["proposal"]["core_mechanism"])
            ).ratio()
            body_sim = SequenceMatcher(
                None, _proposal_body_text(prop), _proposal_body_text(cl["proposal"])
            ).ratio()
            if mech_sim >= 0.90 and body_sim >= 0.88:
                if entry["member"] not in cl["root_authors"]:
                    cl["root_authors"].append(entry["member"])
                cl["merged_sources"].append(entry["source"])
                cond = prop.get("applicable_conditions", "").strip()
                if cond and cond not in cl["proposal"].get("applicable_conditions", ""):
                    prev = cl["proposal"].get("applicable_conditions", "").strip()
                    cl["proposal"]["applicable_conditions"] = f"{prev}；{cond}".strip("；")
                merged = True
                break
        if not merged:
            clusters.append({
                "root_authors": [entry["member"]],
                "merged_sources": [entry["source"]],
                "proposal": copy.deepcopy(prop),
            })

    d["anonymization"] = {}
    d["lineage"] = {}
    d["proposals"] = {}
    for idx, cl in enumerate(clusters, 1):
        pid = f"P{idx}"
        roots = list(cl["root_authors"])
        d["anonymization"][pid] = roots[0] if len(roots) == 1 else "+".join(roots)
        d["lineage"][pid] = {
            "id": pid,
            "root_authors": roots,
            "derived_from": [],
            "refactor_author": None,
            "premortem_author": None,
            "rereview_author": None,
            "derived_from_baseline": team.reviewer in roots,
            "merged_sources": list(cl["merged_sources"]),
        }
        stripped = {
            k: copy.deepcopy(cl["proposal"][k])
            for k in (
                "title", "core_mechanism", "summary", "implementation_plan",
                "alternatives_considered", "key_assumptions", "cost_estimate",
                "failure_modes", "exit_path", "evidence_anchors", "applicable_conditions",
            )
            if k in cl["proposal"]
        }
        stripped["proposal_id"] = pid
        d["proposals"][pid] = stripped


def _aggregate_stage2(d, frozen, review_results):
    """Reveal Stage 2 blind reviews, compute unequal-rater matrix, dispersion, and candidate disagreements."""
    d["anonymization_revealed"] = True
    dims = [dim["name"] for dim in frozen["scoring_dims"]]
    weights = frozen["weights"]
    per_prop_reviews = {pid: [] for pid in d["proposals"]}
    for reviewer_member, res in review_results:
        for entry in res["value"]["reviews"]:
            per_prop_reviews.setdefault(entry["proposal_id"], []).append((reviewer_member, entry))

    candidates = {}
    candidate_disagreements = []
    open_disagreements = []
    all_counterexamples = []
    d_idx = 0

    for pid in sorted(d["proposals"]):
        entries = per_prop_reviews.get(pid, [])
        roots = set(d["lineage"][pid]["root_authors"])
        expected_raters = [m for m, _ in review_results if m not in roots]
        present_raters = [m for m, _ in entries]
        missing_raters = [m for m in expected_raters if m not in present_raters]

        dim_stats = {}
        weighted_score = 0.0
        for dim_name in dims:
            scores = [entry["dim_scores"][dim_name]["score"] for _, entry in entries]
            anchors = [
                {"reviewer": m, "score": entry["dim_scores"][dim_name]["score"],
                 "evidence_anchor": entry["dim_scores"][dim_name]["evidence_anchor"]}
                for m, entry in entries
            ]
            if scores:
                mean_val = sum(scores) / len(scores)
                spread = max(scores) - min(scores) if len(scores) >= 2 else 0.0
                stdev = statistics.pstdev(scores) if len(scores) >= 2 else 0.0
                weighted_score += mean_val * weights[dim_name]
            else:
                mean_val = None
                spread = 0.0
                stdev = 0.0
            dim_stats[dim_name] = {
                "mean": round(mean_val, 4) if mean_val is not None else None,
                "spread": round(spread, 4),
                "stdev": round(stdev, 4),
                "rater_count": len(scores),
                "missing_raters": list(missing_raters),
                "source": "stage2_blind_review",
                "details": anchors,
            }
            if spread >= 3.0 or stdev >= 1.5:
                d_idx += 1
                did = f"D{d_idx}"
                item = {
                    "id": did,
                    "proposal_id": pid,
                    "dimension": dim_name,
                    "type": "high_dispersion",
                    "impact_scope": "ranking",
                    "spread": round(spread, 4),
                    "stdev": round(stdev, 4),
                    "summary": f"{pid} 在维度「{dim_name}」评分分歧显著（极差 {spread:.2f}，标准差 {stdev:.2f}）",
                    "affected_decision": f"影响 {pid} 加权得分与排序",
                    "missing_evidence": f"需核对低分与高分评分者各自引用的证据锚点",
                    "revisit_trigger": f"在实测或补充核验后对「{dim_name}」重新打分",
                }
                candidate_disagreements.append(item)
                open_disagreements.append(item)

        reviewer_totals = []
        for m, entry in entries:
            tot = sum(entry["dim_scores"][dim_name]["score"] * weights[dim_name] for dim_name in dims)
            reviewer_totals.append(tot)
            for ce in entry["counterexamples_or_gaps"]:
                all_counterexamples.append((pid, m, ce))
                if ce["impact_scope"] in ("hard_constraint", "ranking", "reversibility"):
                    d_idx += 1
                    did = f"D{d_idx}"
                    candidate_disagreements.append({
                        "id": did,
                        "proposal_id": pid,
                        "dimension": None,
                        "type": "counterexample",
                        "impact_scope": ce["impact_scope"],
                        "spread": 0.0,
                        "reviewer": m,
                        "detail": ce["detail"],
                        "evidence_anchor": ce["evidence_anchor"],
                        "summary": f"{pid} 存在 {ce['impact_scope']} 级反例：{ce['detail']}",
                        "affected_decision": f"影响 {pid} 的 {ce['impact_scope']} 判定与入围资格",
                        "missing_evidence": f"需核验反例「{ce['detail']}」对应证据：{ce['evidence_anchor'] or '待补充实证'}",
                        "revisit_trigger": f"针对 {pid} 反例「{ce['detail'][:40]}」补充实测或修正方案后重评",
                    })

        overall_spread = (max(reviewer_totals) - min(reviewer_totals)) if len(reviewer_totals) >= 2 else 0.0
        if overall_spread >= 2.0:
            d_idx += 1
            did = f"D{d_idx}"
            item = {
                "id": did,
                "proposal_id": pid,
                "dimension": "overall",
                "type": "high_dispersion",
                "impact_scope": "ranking",
                "spread": round(overall_spread, 4),
                "stdev": 0.0,
                "summary": f"{pid} 评审总分离散度较高（极差 {overall_spread:.2f}）",
                "affected_decision": f"影响 {pid} 综合排序",
                "missing_evidence": "总分差异源自不同维度权重侧重与风险判定",
                "revisit_trigger": "补充关键证据后复核总分排序",
            }
            candidate_disagreements.append(item)
            open_disagreements.append(item)

        candidates[pid] = {
            "proposal_id": pid,
            "weighted_score": round(weighted_score, 4),
            "overall_spread": round(overall_spread, 4),
            "rater_count": len(present_raters),
            "missing_raters": missing_raters,
            "dimensions": dim_stats,
            "steelmans": [{"reviewer": m, "steelman": e["steelman"]} for m, e in entries],
            "flip_conditions": [{"reviewer": m, "flip_condition": e["flip_condition"]} for m, e in entries],
            "counterexamples": [
                {"reviewer": m, **ce} for m, e in entries for ce in e["counterexamples_or_gaps"]
            ],
        }

    ranking = sorted(candidates, key=lambda pid: (-candidates[pid]["weighted_score"], pid))
    totals = [candidates[pid]["weighted_score"] for pid in ranking]
    score_spread = (max(totals) - min(totals)) if len(totals) >= 2 else 0.0
    d["stage2_matrix"] = {
        "candidates": candidates,
        "ranking": ranking,
        "top1": ranking[0] if ranking else None,
        "score_spread": round(score_spread, 4),
        "substantive_counterexamples": sum(1 for _, _, ce in all_counterexamples if ce.get("substantive")),
    }
    d["candidate_disagreements"] = candidate_disagreements
    d["open_disagreements"] = open_disagreements
    return candidate_disagreements


def _auto_select_disagreements(candidate_disagreements):
    priority = {"hard_constraint": 0, "reversibility": 1, "ranking": 2, "high_dispersion": 3}
    ordered = sorted(
        candidate_disagreements,
        key=lambda c: (
            priority.get(c.get("impact_scope") or c.get("type"), 9),
            -float(c.get("spread", 0.0)),
            c["id"],
        ),
    )
    return ordered[:2]


def _pick_stage3_authors(team, d, top1_id):
    authors = list(team.authors)
    top1_roots = set((d["lineage"].get(top1_id) or {}).get("root_authors", []))
    non_top1 = [m for m in authors if m not in top1_roots]
    pool_refactor = non_top1 or authors
    non_ds = [m for m in pool_refactor if m != "deepseek"]
    refactor_author = (non_ds or pool_refactor)[0]

    pool_pm = [m for m in authors if m != refactor_author]
    pm_non_top1 = [m for m in pool_pm if m not in top1_roots]
    if "deepseek" in pm_non_top1:
        premortem_author = "deepseek"
    elif pm_non_top1:
        premortem_author = pm_non_top1[0]
    elif "deepseek" in pool_pm:
        premortem_author = "deepseek"
    else:
        premortem_author = pool_pm[0]
    return refactor_author, premortem_author


def _pick_rereview_author(team, d, v2_lineage, refactor_author, premortem_author):
    if not v2_lineage.get("derived_from_baseline"):
        return team.reviewer, None
    excluded = {refactor_author, premortem_author}
    candidates = [m for m in team.authors if m not in excluded]
    if not candidates:
        return None, None
    non_root = [m for m in candidates if m not in set(v2_lineage.get("root_authors", []))]
    chosen = (non_root or candidates)[0]
    has_competing = any(
        chosen in d["lineage"][pid]["root_authors"]
        for pid in d["proposals"]
        if pid != v2_lineage["id"]
    )
    disclosure = (
        f"增量复评替补作者 {chosen} 另有 Stage 1 候选方案在评审池中，本次复评须仅按冻结维度与客观证据锚点打分。"
        if has_competing else None
    )
    return chosen, disclosure


def _check_substantive_v2(v2_val, parent_prop):
    sim = SequenceMatcher(None, _proposal_body_text(v2_val), _proposal_body_text(parent_prop)).ratio()
    mech_changed = _norm_text(v2_val["core_mechanism"]) != _norm_text(parent_prop["core_mechanism"])
    plan_changed = _norm_text(_as_text(v2_val["implementation_plan"])) != _norm_text(_as_text(parent_prop["implementation_plan"]))
    exit_changed = _norm_text(v2_val["exit_path"]) != _norm_text(parent_prop["exit_path"])
    cond_changed = _norm_text(v2_val.get("applicable_conditions", "")) != _norm_text(parent_prop.get("applicable_conditions", ""))
    substantive = (sim < 0.90) and (mech_changed or plan_changed or exit_changed or cond_changed)
    return substantive, round(sim, 4)


def _compute_stage4_analysis(team, d):
    frozen = d["frozen"]
    dims = [dim["name"] for dim in frozen["scoring_dims"]]
    weights = frozen["weights"]
    stage2_cands = (d.get("stage2_matrix") or {}).get("candidates") or {}
    stage3 = d.get("stage3") or {}
    missing_evidence = list(stage3.get("missing_evidence") or [])

    matrix = {}
    for pid in sorted(d["proposals"]):
        lin = d["lineage"][pid]
        if pid in stage2_cands:
            c2 = stage2_cands[pid]
            dim_rows = {}
            for dim_name in dims:
                ds = c2["dimensions"][dim_name]
                dim_rows[dim_name] = {
                    "mean": ds["mean"],
                    "weighted_contribution": round((ds["mean"] or 0.0) * weights[dim_name], 4) if ds["mean"] is not None else None,
                    "rater_count": ds["rater_count"],
                    "missing_raters": list(ds["missing_raters"]),
                    "source": ds["source"],
                }
            matrix[pid] = {
                "proposal_id": pid,
                "weighted_score": c2["weighted_score"],
                "rater_counts": {k: v["rater_count"] for k, v in dim_rows.items()},
                "dimensions": dim_rows,
            }
        else:
            # v2 candidate: changed dims from v2_rereview, unchanged dims inherited from parent Stage 2.
            parent_id = (lin.get("derived_from") or [None])[0]
            parent_c2 = stage2_cands.get(parent_id, {})
            parent_dims = parent_c2.get("dimensions") or {}
            v2_ref = (team.result("v2_refactor") or {}).get("value") or {}
            changed_dims = set(v2_ref.get("changed_dimensions") or [])
            rereview_res = team.result("v2_rereview")
            rereview_val = rereview_res["value"] if rereview_res else None
            rereview_member = rereview_res["member"] if rereview_res else None

            dim_rows = {}
            avail_num = 0.0
            avail_w = 0.0
            for dim_name in dims:
                if dim_name in changed_dims:
                    if rereview_val and dim_name in rereview_val.get("changed_dim_scores", {}):
                        sc = rereview_val["changed_dim_scores"][dim_name]["score"]
                        avail_num += sc * weights[dim_name]
                        avail_w += weights[dim_name]
                        dim_rows[dim_name] = {
                            "mean": round(sc, 4),
                            "weighted_contribution": round(sc * weights[dim_name], 4),
                            "rater_count": 1,
                            "missing_raters": [m for m in team.authors + [team.reviewer] if m != rereview_member],
                            "source": "v2_rereview",
                        }
                    else:
                        msg = f"{pid} 变更维度「{dim_name}」缺少 v2_rereview 评分"
                        if msg not in missing_evidence:
                            missing_evidence.append(msg)
                        dim_rows[dim_name] = {
                            "mean": None,
                            "weighted_contribution": None,
                            "rater_count": 0,
                            "missing_raters": list(team.authors + [team.reviewer]),
                            "source": "missing_rereview",
                        }
                else:
                    p_dim = parent_dims.get(dim_name)
                    if p_dim and p_dim.get("mean") is not None:
                        avail_num += p_dim["mean"] * weights[dim_name]
                        avail_w += weights[dim_name]
                        dim_rows[dim_name] = {
                            "mean": p_dim["mean"],
                            "weighted_contribution": round(p_dim["mean"] * weights[dim_name], 4),
                            "rater_count": p_dim["rater_count"],
                            "missing_raters": list(p_dim["missing_raters"]),
                            "inherited_from": parent_id,
                            "source": f"inherited:{parent_id}",
                        }
                    else:
                        dim_rows[dim_name] = {
                            "mean": None,
                            "weighted_contribution": None,
                            "rater_count": 0,
                            "missing_raters": [],
                            "inherited_from": parent_id,
                            "source": f"inherited:{parent_id}",
                        }
            weighted_score = (avail_num / avail_w) if avail_w > 0 else 0.0
            matrix[pid] = {
                "proposal_id": pid,
                "weighted_score": round(weighted_score, 4),
                "rater_counts": {k: v["rater_count"] for k, v in dim_rows.items()},
                "dimensions": dim_rows,
            }

    if stage3.get("v2_retained"):
        v2_id = stage3.get("v2_id") or "V2"
        parent_id = ((d.get("lineage") or {}).get(v2_id, {}).get("derived_from") or [None])[0]
        if parent_id and parent_id in matrix:
            matrix[parent_id]["superseded_by"] = v2_id

    active_pids = [pid for pid in matrix if not matrix[pid].get("superseded_by")]
    superseded_pids = [pid for pid in matrix if matrix[pid].get("superseded_by")]
    active_ranking = sorted(active_pids, key=lambda pid: (-matrix[pid]["weighted_score"], pid))
    superseded_ranking = sorted(superseded_pids, key=lambda pid: (-matrix[pid]["weighted_score"], pid))
    base_ranking = active_ranking + superseded_ranking
    base_top1 = active_ranking[0] if active_ranking else (base_ranking[0] if base_ranking else None)

    # +/-20% weight sensitivity analysis
    flipped = []
    pert_pool = active_pids or list(matrix.keys())
    for dim_name in dims:
        for direction, factor in (("+20%", 1.2), ("-20%", 0.8)):
            raw_w = {k: (weights[k] * factor if k == dim_name else weights[k]) for k in dims}
            tot_w = sum(raw_w.values())
            pert_w = {k: raw_w[k] / tot_w for k in dims}
            pert_scores = {}
            for pid, row in matrix.items():
                p_num = sum(
                    row["dimensions"][k]["mean"] * pert_w[k]
                    for k in dims
                    if row["dimensions"][k]["mean"] is not None
                )
                p_w = sum(
                    pert_w[k]
                    for k in dims
                    if row["dimensions"][k]["mean"] is not None
                )
                pert_scores[pid] = (p_num / p_w) if p_w > 0 else row["weighted_score"]
            pert_rank = sorted(pert_pool, key=lambda pid: (-pert_scores[pid], pid))
            if pert_rank and pert_rank[0] != base_top1:
                flipped.append({
                    "dimension": dim_name,
                    "perturbation": direction,
                    "new_top1": pert_rank[0],
                    "base_top1": base_top1,
                })

    v2_retained = bool(stage3.get("v2_retained"))
    v2_id = (stage3.get("v2_id") or "V2") if v2_retained else None
    v2_ref_res = team.result("v2_refactor")
    v2_ref_val = v2_ref_res["value"] if (v2_ref_res and isinstance(v2_ref_res.get("value"), dict)) else None
    v2_rereview_val = stage3.get("v2_rereview")
    if not isinstance(v2_rereview_val, dict):
        rr_res = team.result("v2_rereview")
        v2_rereview_val = rr_res["value"] if (rr_res and isinstance(rr_res.get("value"), dict)) else None
    pm_val = stage3.get("premortem")
    if not isinstance(pm_val, dict):
        pm_res = team.result("premortem")
        pm_val = pm_res["value"] if (pm_res and isinstance(pm_res.get("value"), dict)) else None

    v2_hc_flags = []
    v2_rr_open_ods = []
    if v2_retained and isinstance(v2_rereview_val, dict):
        for idx_ce, ce in enumerate(v2_rereview_val.get("counterexamples_or_gaps") or [], 1):
            if not isinstance(ce, dict):
                continue
            scope = ce.get("impact_scope")
            detail = str(ce.get("detail") or "").strip()
            anchor = str(ce.get("evidence_anchor") or "").strip()
            if scope == "hard_constraint" and detail:
                v2_hc_flags.append(f"{v2_id} 存在 hard_constraint 级反例（增量复评）：{detail}")
            if scope in ("hard_constraint", "reversibility", "ranking") or ce.get("substantive"):
                if detail:
                    ev_msg = f"{v2_id} 增量复评缺口（{scope or 'substantive'}）：{detail}"
                    if anchor:
                        ev_msg += f"（证据锚点：{anchor}）"
                    if ev_msg not in missing_evidence:
                        missing_evidence.append(ev_msg)
            if scope in ("hard_constraint", "reversibility") and detail:
                v2_rr_open_ods.append({
                    "id": f"OD-V2-{idx_ce}",
                    "proposal_id": v2_id,
                    "type": "v2_rereview_counterexample",
                    "impact_scope": scope,
                    "summary": f"{v2_id} 增量复评发现 {scope} 级反例：{detail}",
                    "affected_decision": f"影响 {v2_id} 的 {scope} 核验与签收条件",
                    "missing_evidence": f"需核验：{anchor or detail}",
                    "revisit_trigger": f"补齐 {v2_id} 对应实证或变更适用条件后重评",
                })

    # Hard-constraint screen
    hard_screen = {}
    for pid in sorted(d["proposals"]):
        hc_flags = [
            item["summary"] for item in (d.get("candidate_disagreements") or [])
            if item.get("proposal_id") == pid and item.get("impact_scope") == "hard_constraint"
        ]
        if v2_id and pid == v2_id and v2_hc_flags:
            hc_flags.extend(v2_hc_flags)
        hard_screen[pid] = {
            "passed": len(hc_flags) == 0,
            "flags": hc_flags,
            "constraints_checked": list(frozen["hard_constraints"]),
        }

    # Check remaining issues from v2_refactor
    if v2_ref_val and v2_retained:
        for iss in v2_ref_val.get("remaining_issues") or []:
            entry = f"v2 遗留问题：{iss}"
            if entry not in missing_evidence:
                missing_evidence.append(entry)

    # Surface critical premortem failure chains in missing_evidence
    if isinstance(pm_val, dict):
        pm_target = pm_val.get("target_proposal_id") or stage3.get("target_id") or ""
        for ch in pm_val.get("failure_chains") or []:
            if isinstance(ch, dict) and str(ch.get("severity", "")).lower() == "critical":
                pm_entry = (
                    f"事前验尸致命风险（{pm_target}）：{ch.get('chain', '')}"
                    f"（触发：{ch.get('trigger_condition', '')}；止损：{ch.get('stop_loss_action', '')}）"
                )
                if pm_entry not in missing_evidence:
                    missing_evidence.append(pm_entry)

    # Sync unresolved selected_disagreements and V2 hard_constraint/reversibility gaps into open_disagreements
    open_ods = list(d.get("open_disagreements") or [])
    initial_open_empty = not open_ods
    existing_od_ids = {x.get("id") for x in open_ods if isinstance(x, dict) and x.get("id")}
    addressed_ids = set((v2_ref_val or {}).get("addressed_disagreements") or []) if v2_retained else set()
    for sod in d.get("selected_disagreements") or []:
        if not (isinstance(sod, dict) and sod.get("id")) or sod["id"] in existing_od_ids:
            continue
        still_unresolved = (
            (not v2_retained)
            or (sod["id"] not in addressed_ids)
            or (sod.get("impact_scope") in ("hard_constraint", "reversibility") and (bool(v2_rr_open_ods) or initial_open_empty))
        )
        if still_unresolved:
            open_ods.append(copy.deepcopy(sod))
            existing_od_ids.add(sod["id"])
    for rod in v2_rr_open_ods:
        if rod["id"] not in existing_od_ids:
            open_ods.append(rod)
            existing_od_ids.add(rod["id"])
    d["open_disagreements"] = open_ods

    recused_routes = [pid for pid, lin in d["lineage"].items() if lin.get("derived_from_baseline")]
    d["recused_routes"] = recused_routes

    analysis = {
        "hard_constraint_screen": hard_screen,
        "weights": dict(weights),
        "matrix": matrix,
        "ranking": base_ranking,
        "top1": base_top1,
        "sensitivity": {
            "perturbation_pct": 20,
            "base_ranking": base_ranking,
            "rank_stable": len(flipped) == 0,
            "flipped_scenarios": flipped,
        },
        "missing_evidence": missing_evidence,
    }
    d["stage4_analysis"] = analysis
    return analysis


def check_gate_a(team, synthesis_val, review_val, *, route_verified=True, failed_v_codes=()):
    d = _ensure_deliberate_state(team)
    frozen = d["frozen"]
    gate = frozen["gate"]
    allow_pilot = bool(team.cfg.get("allow_unreviewed_two_way_pilot", True))
    intent = synthesis_val["seal_intent"]
    chosen = synthesis_val["chosen_route"]
    top1 = (d.get("stage4_analysis") or {}).get("top1") or (d.get("stage2_matrix") or {}).get("top1")
    checks = []
    failures = []

    def add(name, ok, msg):
        checks.append({"check": name, "passed": bool(ok), "detail": msg})
        if not ok:
            failures.append(msg)

    add("adr_fields", bool(nonempty(chosen) and intent in SEAL_TYPES and nonempty(synthesis_val.get("adr_markdown"))),
        "ADR 缺少 chosen_route、seal_intent 或 adr_markdown")
    alts = synthesis_val.get("rejected_alternatives") or []
    add("alternatives", bool(len(alts) >= 1 and all(nonempty(a.get("rejection_reason")) for a in alts)),
        "ADR 缺少至少 1 项带淘汰理由的备选方案")
    cur_round = (review_val or {}).get("round")
    post_synth_ids = {f"OD-SUBJ-{cur_round}", f"OD-SUB-SUBJ-{cur_round}"} if cur_round else set()
    expected_items = [
        item for item in (d.get("open_disagreements") or [])
        if not (isinstance(item, dict) and item.get("id") in post_synth_ids)
    ]
    expected_open = len(expected_items)
    expected_ids = {item["id"] for item in expected_items if isinstance(item, dict) and item.get("id")}
    synth_ods = synthesis_val.get("open_disagreements") or []
    spoofed_post_synth = sorted({
        x.get("id") for x in synth_ods
        if isinstance(x, dict) and x.get("id") in post_synth_ids
    })
    valid_synth_ods = [
        x for x in synth_ods
        if not (isinstance(x, dict) and x.get("id") in post_synth_ids)
    ]
    synth_ids = {x.get("id") for x in valid_synth_ods if isinstance(x, dict) and x.get("id")}
    missing_od_ids = sorted(expected_ids - synth_ids)
    od_ok = (not spoofed_post_synth) and (not missing_od_ids) and (len(valid_synth_ods) >= expected_open)
    if spoofed_post_synth:
        od_msg = f"ADR 不得提前填入或伪造当前轮复核自动分歧项：{spoofed_post_synth}"
    elif missing_od_ids:
        od_msg = f"ADR 漏记未解分歧条目：{missing_od_ids}"
    else:
        od_msg = f"ADR 须登记全部未解分歧（预期 >= {expected_open}，实际 {len(valid_synth_ods)}）"
    add("open_disagreements", od_ok, od_msg)
    s4 = d.get("stage4_analysis") or {}
    add("matrix_sensitivity_missing", bool("weights" in s4 and "sensitivity" in s4 and "missing_evidence" in s4),
        "Stage 4 缺少权重、敏感性或缺证清单")
    need_dev = bool(top1 and chosen != top1 and intent != "deferred")
    add("deviation_rationale", (not need_dev) or nonempty(synthesis_val.get("deviation_rationale")),
        "偏离加权矩阵首选方案时必须填写 deviation_rationale")
    if gate == "one_way" and intent != "deferred":
        add("one_way_safety",
            nonempty(synthesis_val.get("rollback_plan")) and len(synthesis_val.get("revisit_triggers") or []) >= 1,
            "单向门非暂缓签收必须包含 rollback_plan 与 revisit_triggers")
    else:
        add("one_way_safety", True, "非单向门或暂缓状态")

    if intent == "seal" and not (synthesis_val.get("override") is True and synthesis_val.get("override_v_codes")):
        add("gate_b_rule", route_verified and not failed_v_codes,
            "正式签收（seal）要求路径已获独立核验且无 V1–V5 fail 项")
    elif intent == "conditional_seal" or (intent == "seal" and synthesis_val.get("override") is True):
        ov = synthesis_val.get("override_v_codes") or []
        ov_valid = isinstance(ov, list) and len(ov) == 1 and ov[0] in V_CODES
        add("gate_b_rule",
            bool(route_verified and ov_valid and nonempty(synthesis_val.get("residual_risk"))
                 and nonempty(synthesis_val.get("owner"))
                 and nonempty(synthesis_val.get("reopen_trigger"))),
            "conditional_seal 要求路径已获独立核验，且须包含唯一 1 项 override_v_codes、residual_risk、owner 与 reopen_trigger")
    elif intent == "limited_pilot":
        add("gate_b_rule",
            bool(gate == "two_way" and allow_pilot and not failed_v_codes
                 and synthesis_val.get("unreviewed_notice") is True
                 and synthesis_val.get("v1_v5_passed") is False
                 and nonempty(synthesis_val.get("pilot_scope"))
                 and synthesis_val.get("stop_loss_signals")
                 and nonempty(synthesis_val.get("rollback_condition"))
                 and nonempty(synthesis_val.get("deviation_rationale"))
                 and len(synthesis_val.get("revisit_triggers") or []) >= 1),
            "limited_pilot 仅限启用 allow_unreviewed_two_way_pilot 的双向门、无 V1–V5 fail 项且须补全试行与止损约束")
    elif intent == "deferred":
        add("gate_b_rule",
            bool(synthesis_val.get("unblock_conditions") and len(synthesis_val.get("revisit_triggers") or []) >= 1),
            "deferred 须包含 unblock_conditions 与 revisit_triggers")

    cand_sha = digest(synthesis_val["adr_markdown"])
    rev_sha = (review_val or {}).get("sha256")
    add("sha256_match", bool(rev_sha and cand_sha == rev_sha),
        "ADR Markdown 散列与终审 sha256 不一致")

    gate_a = {"passed": len(failures) == 0, "checks": checks, "failures": failures}
    d["gate_a"] = gate_a
    if failures:
        raise Blocked("门 A 机械校验未通过：" + "；".join(failures), category="dispute")
    return gate_a


def _resolve_expected_seal_type(d, data, *, synth_val=None, rnd=None):
    outcomes = d.get("stage4_round_outcomes") or {}
    if rnd is not None:
        ro = outcomes.get(str(rnd))
        if isinstance(ro, dict) and ro.get("action") == "seal":
            ro_st = (ro.get("payload") or {}).get("seal_type")
            if ro_st in SEAL_TYPES:
                return ro_st
    if isinstance(synth_val, dict):
        intent = synth_val.get("seal_intent") or "seal"
        if intent == "deferred":
            return "deferred"
        if intent == "limited_pilot":
            return "limited_pilot"
        if intent == "conditional_seal" or (intent == "seal" and synth_val.get("override") is True):
            return "conditional_seal"
        if intent in SEAL_TYPES:
            return intent
    if isinstance(data, dict) and data.get("seal_type") in SEAL_TYPES:
        return data["seal_type"]
    if d.get("seal_status") in SEAL_TYPES:
        return d["seal_status"]
    return "seal"


def verify_pre_seal(team, seal_value, data):
    """Pre-check before committing host seal turn to status.json."""
    d = _ensure_deliberate_state(team)
    cand = seal_value_candidate(data.get("candidate"))
    sha = digest(cand)
    require(seal_value.get("sha256") == sha and team.s.get("review", {}).get("sha256") == sha,
            "签收散列与复核终稿不一致")
    if "seal_type" in seal_value and seal_value.get("seal_type") is not None:
        seal_type = seal_value.get("seal_type")
    else:
        seal_type = (data.get("seal_type") if isinstance(data, dict) else None) or d.get("seal_status") or "seal"
    require(seal_type in SEAL_TYPES, f"无效签收类型：{seal_type}")
    if isinstance(data, dict) and data.get("seal_type") is not None:
        require(seal_type == data["seal_type"],
                f"签收类型 {seal_type} 与待签收类型 {data['seal_type']} 不一致")
    rnd = team.s.get("review", {}).get("round")
    synth_res = team.result(f"synthesize/{rnd}") if rnd else None
    synth_val = synth_res["value"] if (synth_res and isinstance(synth_res.get("value"), dict)) else None
    expected_seal = _resolve_expected_seal_type(d, data, synth_val=synth_val, rnd=rnd)
    require(seal_type == expected_seal,
            f"签收类型 {seal_type} 与门 A 预期签收类型 {expected_seal} 不一致")
    if seal_type == "conditional_seal":
        seal_ov = list(seal_value["override_v_codes"]) if seal_value.get("override_v_codes") else []
        if d.get("last_failed_v_codes") and seal_ov:
            require(set(d["last_failed_v_codes"]) <= set(seal_ov),
                    "seal override_v_codes 未覆盖全部未通过条款")
        if d.get("overridden_v_codes") and seal_ov:
            require(set(seal_ov) == set(d["overridden_v_codes"]),
                    "seal override_v_codes 与当前豁免条款不一致")
    if synth_val is not None:
        # Verify Gate A invariants
        check_gate_a(
            team,
            synth_val,
            team.s.get("review"),
            route_verified=d.get("route_verified", True),
            failed_v_codes=d.get("last_failed_v_codes", ()),
        )


def seal_value_candidate(candidate):
    if isinstance(candidate, dict) and isinstance(candidate.get("adr_markdown"), str):
        return candidate["adr_markdown"]
    return candidate


def _strip_hybrid_prefix(job_key):
    return job_key[7:] if isinstance(job_key, str) and job_key.startswith("hybrid/") else str(job_key)


def _merge_open_disagreements(synth_ods, engine_ods):
    engine_od_by_id = {
        item["id"]: item
        for item in (engine_ods or [])
        if isinstance(item, dict) and item.get("id")
    }
    merged_od = []
    seen_od_ids = set()
    for item in synth_ods or []:
        if isinstance(item, dict) and item.get("id"):
            iid = item["id"]
            if iid in seen_od_ids:
                continue
            if str(iid).startswith(("OD-SUBJ-", "OD-SUB-SUBJ-")) and iid in engine_od_by_id:
                merged_od.append(copy.deepcopy(engine_od_by_id[iid]))
            elif iid in engine_od_by_id:
                merged_item = copy.deepcopy(engine_od_by_id[iid])
                for k, v in item.items():
                    if nonempty(v) or k not in merged_item:
                        merged_item[k] = copy.deepcopy(v)
                merged_od.append(merged_item)
            else:
                merged_od.append(copy.deepcopy(item))
            seen_od_ids.add(iid)
        else:
            merged_od.append(copy.deepcopy(item))
    for item in engine_ods or []:
        if isinstance(item, dict) and item.get("id"):
            if item["id"] not in seen_od_ids:
                merged_od.append(copy.deepcopy(item))
                seen_od_ids.add(item["id"])
        elif item not in merged_od:
            merged_od.append(copy.deepcopy(item))
    return merged_od


def finalize_seal(team, value, data, *, member=None, session=None, token=None):
    """Complete deliberate/hybrid seal across all 4 seal statuses and run Gate A."""
    d = _ensure_deliberate_state(team)
    cand = seal_value_candidate(data.get("candidate"))
    sha = digest(cand)
    review = team.s.get("review") or {}
    require(value.get("sha256") == sha and review.get("sha256") == sha,
            "签收散列与复核终稿不一致")
    if "seal_type" in value and value.get("seal_type") is not None:
        seal_type = value.get("seal_type")
    else:
        seal_type = (data.get("seal_type") if isinstance(data, dict) else None) or d.get("seal_status") or "seal"
    require(seal_type in SEAL_TYPES, f"无效签收类型：{seal_type}")
    if isinstance(data, dict) and data.get("seal_type") is not None:
        require(seal_type == data["seal_type"],
                f"签收类型 {seal_type} 与待签收类型 {data['seal_type']} 不一致")

    rnd = review.get("round")
    synth_res = team.result(f"synthesize/{rnd}") if rnd else None
    synth_val = synth_res["value"] if (synth_res and isinstance(synth_res.get("value"), dict)) else None
    expected_seal = _resolve_expected_seal_type(d, data, synth_val=synth_val, rnd=rnd)
    require(seal_type == expected_seal,
            f"签收类型 {seal_type} 与门 A 预期签收类型 {expected_seal} 不一致")
    if synth_val is not None:
        check_gate_a(
            team,
            synth_val,
            review,
            route_verified=d.get("route_verified", True),
            failed_v_codes=d.get("last_failed_v_codes", ()),
        )
        merged_od = _merge_open_disagreements(synth_val.get("open_disagreements"), d.get("open_disagreements"))
        d["adr"] = {**synth_val, "open_disagreements": merged_od, "seal_type": seal_type, "sha256": sha}
    else:
        d["adr"] = {"seal_type": seal_type, "sha256": sha}

    if seal_type != "conditional_seal":
        d["overridden_v_codes"] = []
    else:
        seal_ov = list(value["override_v_codes"]) if value.get("override_v_codes") else []
        if d.get("last_failed_v_codes") and seal_ov:
            require(set(d["last_failed_v_codes"]) <= set(seal_ov),
                    "seal override_v_codes 未覆盖全部未通过条款")
        if not d.get("overridden_v_codes") and seal_ov:
            d["overridden_v_codes"] = seal_ov
        elif d.get("overridden_v_codes") and seal_ov:
            require(set(seal_ov) == set(d["overridden_v_codes"]),
                    "seal override_v_codes 与当前豁免条款不一致")
        if isinstance(d.get("adr"), dict) and d.get("overridden_v_codes"):
            d["adr"]["override_v_codes"] = list(d["overridden_v_codes"])
    d["seal_status"] = seal_type
    _sync_budget(team, d)
    seal_record = {
        "member": member or team.leader,
        "session": session,
        "sha256": sha,
        "seal_type": seal_type,
    }
    if token:
        seal_record["token"] = token
    team.s["seal"] = seal_record
    return team.finish("completed", cand)


def on_hybrid_pre_seal(team, candidate, previous):
    """Hook invoked by Team.schedule() before seal in escalated hybrid mode."""
    d = _ensure_deliberate_state(team)
    if isinstance(previous, dict) and isinstance(previous.get("gate_b"), dict):
        d["gate_b"] = copy.deepcopy(previous["gate_b"])
        d["route_verified"] = not any(
            v.get("status") == "unverified" for v in previous["gate_b"].values() if isinstance(v, dict)
        )
        d["last_failed_v_codes"] = [
            c for c in V_CODES if (previous["gate_b"].get(c) or {}).get("status") == "fail"
        ]
    rnd = (team.s.get("review") or {}).get("round")
    synth_res = team.result(f"synthesize/{rnd}") if rnd else None
    if synth_res and isinstance(synth_res.get("value"), dict):
        sv = synth_res["value"]
        check_gate_a(
            team,
            sv,
            previous,
            route_verified=d.get("route_verified", True),
            failed_v_codes=d.get("last_failed_v_codes", ()),
        )
        d["seal_status"] = "conditional_seal" if (sv.get("seal_intent") == "seal" and sv.get("override") is True) else sv["seal_intent"]
        merged_od = _merge_open_disagreements(sv.get("open_disagreements"), d.get("open_disagreements"))
        d["adr"] = {**sv, "open_disagreements": merged_od, "seal_type": d["seal_status"], "sha256": digest(candidate)}


def _evaluate_stage4_round(team, d, round_no, synthesis_res, *, job_prefix="", extra_review_data=None, review_session=None):
    """Run Gate B (review + optional baseline substitute), enforce Gap 4 fallbacks, and run Gate A."""
    synth_val = synthesis_res["value"]
    candidate = synth_val["adr_markdown"]
    sha = digest(candidate)
    chosen = synth_val["chosen_route"]
    intent = synth_val["seal_intent"]
    recused_routes = list(d.get("recused_routes") or [])
    needs_sub = (chosen in recused_routes) and (intent != "deferred")

    review_key = f"{job_prefix}review/{round_no}"
    sub_key = f"{job_prefix}review_substitute/{round_no}"

    # Build earlier findings from both review and review_substitute
    earlier = []
    for n in range(1, round_no):
        for prev_key in (f"{job_prefix}review/{n}", f"{job_prefix}review_substitute/{n}"):
            prev = team.result(prev_key)
            if prev and isinstance(prev.get("value"), dict):
                if prev["value"].get("findings"):
                    earlier.extend(prev["value"]["findings"])
                elif prev["value"].get("finding"):
                    earlier.append(prev["value"]["finding"])

    baseline_res = team.result(f"proposal/{team.reviewer}") or team.result("baseline")
    review_data = {
        "round": round_no,
        "mode": team.mode,
        "gate": d["frozen"]["gate"],
        "candidate": candidate,
        "sha256": sha,
        "synthesis": synth_val,
        "baseline": baseline_res["value"] if baseline_res else {},
        "frozen": d["frozen"],
        "stage2_matrix": d.get("stage2_matrix"),
        "stage4_analysis": d.get("stage4_analysis"),
        "open_disagreements": d.get("open_disagreements"),
        "recused_routes": recused_routes,
        "overridden_v_codes": d.get("overridden_v_codes", []),
        "earlier_findings": earlier,
        "deliberate": d,
    }
    if isinstance(extra_review_data, dict):
        for k, v in extra_review_data.items():
            if v is not None and k not in review_data:
                review_data[k] = v

    # Find qualified substitute if chosen route is derived from baseline
    sub_author = None
    sub_unavailable_reason = None
    if needs_sub:
        lin = d["lineage"].get(chosen, {})
        involved = set(lin.get("root_authors", []))
        for k in ("refactor_author", "premortem_author"):
            if lin.get(k):
                involved.add(lin[k])
        if chosen == (d.get("stage3") or {}).get("v2_id"):
            if (d.get("stage3") or {}).get("refactor_author"):
                involved.add(d["stage3"]["refactor_author"])
            if (d.get("stage3") or {}).get("premortem_author"):
                involved.add(d["stage3"]["premortem_author"])
        qualified = [m for m in team.authors if m not in involved]
        if qualified:
            sub_author = qualified[0]
        else:
            sub_unavailable_reason = f"基线衍生路线 {chosen} 无满足三席隔离条件的合格替补作者"

    if not team.result(review_key):
        team.submit(review_key, "review", [team.reviewer], review_data, fixed=True, room="baseline",
                    session=review_session)

    sub_job = team.jobs.get(sub_key, {})
    if needs_sub and sub_author and not team.result(sub_key) and not sub_job.get("skipped") and sub_key not in team.active:
        rem_calls = team.remaining_call_budget()
        rem_wall = team.remaining_wall_clock()
        review_pending_cost = 0 if (team.result(review_key) or review_key in team.active) else 1
        reserve_after = (0 if team.host_initiator else 1) + review_pending_cost
        prev_failed = any(a.get("state") in ("error", "timeout", "invalid", "uncertain") for a in sub_job.get("attempts", []))
        if (rem_calls is not None and (rem_calls <= reserve_after or (prev_failed and rem_calls <= reserve_after + 1))) or (rem_wall is not None and rem_wall <= 0):
            sub_job = team.jobs.setdefault(sub_key, {"stage": "review_substitute", "attempts": []})
            sub_job["skipped"] = "预算或墙钟余量不足，跳过替补复核"
            team.event("substitute_skipped", job=sub_key, reason=sub_job["skipped"])
        else:
            try:
                team.submit(sub_key, "review_substitute", [sub_author], review_data, fixed=True,
                            room=f"review_substitute/{sub_author}")
            except Blocked as exc:
                sub_job = team.jobs.setdefault(sub_key, {"stage": "review_substitute", "attempts": []})
                sub_job["skipped"] = str(exc)
                team.event("substitute_skipped", job=sub_key, reason=str(exc))

    rev_res = team.result(review_key)
    if not rev_res:
        return "wait", None
    sub_res = team.result(sub_key) if (needs_sub and sub_author) else None
    sub_skipped = bool(team.jobs.get(sub_key, {}).get("skipped"))
    if needs_sub and sub_author and not sub_res and not sub_skipped:
        return "wait", None

    rev_val = copy.deepcopy(rev_res["value"])
    if rev_val.get("subjective_objection"):
        obj_entry = {
            "id": f"OD-SUBJ-{round_no}",
            "proposal_id": chosen,
            "type": "subjective_veto_downgraded",
            "summary": f"复核席主观异议已降级记入未解分歧：{rev_val['subjective_objection']}",
            "affected_decision": "不阻断签收",
            "missing_evidence": "未提供 V1–V5 封闭清单有效证据锚点",
            "revisit_trigger": "补充客观指标对比后复议",
        }
        if not any(isinstance(x, dict) and x.get("id") == obj_entry["id"] for x in d["open_disagreements"]):
            d["open_disagreements"].append(obj_entry)

    # Combine gate_b across reviewer and substitute (when applicable)
    combined_gate_b = copy.deepcopy(rev_val["gate_b"])
    route_verified = True
    unverified_reason = None
    sub_val = None

    if needs_sub:
        if sub_res:
            sub_val = copy.deepcopy(sub_res["value"])
            if sub_val.get("subjective_objection"):
                sub_obj_entry = {
                    "id": f"OD-SUB-SUBJ-{round_no}",
                    "proposal_id": chosen,
                    "type": "subjective_veto_downgraded",
                    "summary": f"替补复核主观异议降级：{sub_val['subjective_objection']}",
                    "affected_decision": "不阻断签收",
                    "missing_evidence": "替补复核未提供 V1–V5 封闭清单有效证据锚点",
                    "revisit_trigger": "补充客观指标对比后复议",
                }
                if not any(isinstance(x, dict) and x.get("id") == sub_obj_entry["id"] for x in d["open_disagreements"]):
                    d["open_disagreements"].append(sub_obj_entry)
            sub_gb = sub_val["gate_b"]
            for code in V_CODES:
                if sub_gb[code]["status"] == "fail":
                    combined_gate_b[code] = sub_gb[code]
                elif sub_gb[code]["status"] == "unverified" and combined_gate_b[code]["status"] != "fail":
                    combined_gate_b[code] = sub_gb[code]
        else:
            route_verified = False
            unverified_reason = sub_unavailable_reason or team.jobs.get(sub_key, {}).get("skipped") or "替补复核未完成"

    if any(combined_gate_b[c]["status"] == "unverified" for c in V_CODES):
        route_verified = False
        if not unverified_reason:
            unv = [c for c in V_CODES if combined_gate_b[c]["status"] == "unverified"]
            unverified_reason = f"Gate B 条款处于待核验状态：{unv}"

    st3 = d.get("stage3") or {}
    if d["frozen"]["gate"] == "one_way" and st3.get("premortem_missing"):
        route_verified = False
        pm_msg = "单向门强制事前验尸未完成（预算或墙钟余量不足）"
        if not unverified_reason:
            unverified_reason = pm_msg
        me = (d.get("stage4_analysis") or {}).setdefault("missing_evidence", [])
        if pm_msg not in me:
            me.append(pm_msg)

    if not route_verified and unverified_reason:
        me = (d.get("stage4_analysis") or {}).setdefault("missing_evidence", [])
        if unverified_reason not in me:
            me.append(unverified_reason)

    d["gate_b"] = combined_gate_b
    d["route_verified"] = route_verified

    failed_codes = [c for c in V_CODES if combined_gate_b[c]["status"] == "fail"]
    d["last_failed_v_codes"] = list(failed_codes)

    is_revise = (rev_val["verdict"] == "revise") or bool(sub_val and sub_val.get("verdict") == "revise")
    combined_reason = rev_val["reason"]
    if sub_val and sub_val.get("reason") and sub_val["reason"] != rev_val["reason"]:
        combined_reason = f"{rev_val['reason']}；替补复核：{sub_val['reason']}"
    combined_findings = []
    for src_val in (rev_val, sub_val):
        if not src_val:
            continue
        if src_val.get("findings"):
            combined_findings.extend(src_val["findings"])
        elif src_val.get("finding"):
            combined_findings.append(src_val["finding"])

    if intent == "deferred":
        team.s["review"] = dict(member=team.reviewer, round=round_no, **rev_val)
        check_gate_a(team, synth_val, team.s["review"], route_verified=route_verified, failed_v_codes=failed_codes)
        d["seal_status"] = "deferred"
        return "seal", {"seal_type": "deferred", "review": team.s["review"], "candidate": candidate, "sha256": sha}

    # Consecutive override check: same V-code cannot fail/override twice consecutively.
    overridden = list(d.get("overridden_v_codes") or [])
    repeat_failed = [c for c in failed_codes if c in overridden]
    if repeat_failed:
        raise Blocked(f"同一 Gate B 条款 {repeat_failed} 连续未通过，禁止二次豁免", category="dispute")

    # Handle unverified route fallback BEFORE allowing conditional_seal override
    if not route_verified:
        gate = d["frozen"]["gate"]
        allow_pilot = bool(team.cfg.get("allow_unreviewed_two_way_pilot", True))
        if gate == "one_way" or not allow_pilot:
            if round_no < 3:
                ret = {
                    "verdict": "revise",
                    "reason": f"单向门/禁用未复核试行时严禁正式采纳或条件豁免未获独立核验路线（{unverified_reason}），请改选其他已核验方案或签收 deferred ADR。",
                    "unverified_reason": unverified_reason,
                    "failed_v_codes": failed_codes,
                }
                if combined_findings:
                    ret["finding"] = combined_findings[0]
                    ret["findings"] = combined_findings
                return "revise", ret
            raise Blocked(f"单向门严禁正式采纳未经独立复核路线：{unverified_reason}", category="dispute")
        # two_way with allow_unreviewed_two_way_pilot=True
        if intent == "limited_pilot":
            if failed_codes:
                if round_no < 3 and (team.host_initiator or is_revise):
                    ret = {
                        "verdict": "revise",
                        "reason": combined_reason + f"（Gate B 未通过项：{failed_codes}；limited_pilot 仅豁免未核验路径，不可绕过客观未通过条款）",
                        "unverified_reason": unverified_reason,
                        "failed_v_codes": failed_codes,
                    }
                    if combined_findings:
                        ret["finding"] = combined_findings[0]
                        ret["findings"] = combined_findings
                    return "revise", ret
                raise Blocked(
                    f"Gate B 否决（{failed_codes}）：limited_pilot 不可绕过客观未通过条款；{combined_reason}",
                    category="dispute",
                )
            team.s["review"] = dict(member=team.reviewer, round=round_no, **rev_val)
            check_gate_a(team, synth_val, team.s["review"], route_verified=False, failed_v_codes=failed_codes)
            return "seal", {"seal_type": "limited_pilot", "review": team.s["review"], "candidate": candidate, "sha256": sha}
        if round_no < 3:
            ret = {
                "verdict": "revise",
                "reason": f"基线或关键条款未获独立核验（{unverified_reason}），双向门若要试行须签收 limited_pilot 并补齐试行范围、止损信号、回滚条件与 deviation_rationale。",
                "unverified_reason": unverified_reason,
                "failed_v_codes": failed_codes,
            }
            if combined_findings:
                ret["finding"] = combined_findings[0]
                ret["findings"] = combined_findings
            return "revise", ret
        raise Blocked(f"未获独立核验且未满足 limited_pilot/deferred 约束：{unverified_reason}", category="dispute")

    # Handle failed V-codes on verified route
    is_override_intent = (intent == "conditional_seal") or (synth_val.get("override") is True)
    ov_req = set(synth_val.get("override_v_codes") or [])
    if failed_codes:
        if is_override_intent and len(overridden) == 0 and set(failed_codes) <= ov_req:
            d["overridden_v_codes"] = list(failed_codes)
            d.setdefault("override_history", []).extend(list(failed_codes))
            team.s["review"] = dict(member=team.reviewer, round=round_no, **rev_val)
            check_gate_a(team, synth_val, team.s["review"], route_verified=True, failed_v_codes=failed_codes)
            return "seal", {"seal_type": "conditional_seal", "review": team.s["review"], "candidate": candidate, "sha256": sha}
        if is_override_intent and len(overridden) > 0:
            raise Blocked(
                f"本轮次已使用过 Gate B 豁免（{overridden}），禁止再次使用 conditional_seal 豁免 {failed_codes}",
                category="dispute",
            )
        if is_override_intent and len(overridden) == 0:
            matched_ov = [c for c in failed_codes if c in ov_req]
            attempted_ov = matched_ov if matched_ov else [c for c in V_CODES if c in ov_req]
            if attempted_ov:
                d["overridden_v_codes"] = attempted_ov
                d.setdefault("override_history", []).extend(attempted_ov)
        if round_no < 3 and (team.host_initiator or is_revise):
            ret = {
                "verdict": "revise",
                "reason": combined_reason + f"（Gate B 未通过项：{failed_codes}；主持人可修补或仅一次使用 conditional_seal 豁免）",
                "failed_v_codes": failed_codes,
            }
            if combined_findings:
                ret["finding"] = combined_findings[0]
                ret["findings"] = combined_findings
            return "revise", ret
        raise Blocked(f"Gate B 否决（{failed_codes}）：{combined_reason}", category="dispute")

    # Verified & 0 failed V-codes
    final_seal_type = "conditional_seal" if (intent == "seal" and synth_val.get("override") is True and ov_req) else intent
    if final_seal_type == "conditional_seal":
        if len(overridden) > 0:
            raise Blocked(
                f"本轮次已使用过 Gate B 豁免（{overridden}），禁止再次使用 conditional_seal 豁免 {sorted(ov_req)}",
                category="dispute",
            )
        if ov_req:
            d["overridden_v_codes"] = list(synth_val["override_v_codes"])
            d.setdefault("override_history", []).extend(list(synth_val["override_v_codes"]))
    team.s["review"] = dict(member=team.reviewer, round=round_no, **rev_val)
    check_gate_a(team, synth_val, team.s["review"], route_verified=True, failed_v_codes=())
    return "seal", {"seal_type": final_seal_type, "review": team.s["review"], "candidate": candidate, "sha256": sha}


def _run_stage3_jobs(team, d, *, stage4_reserve):
    """Execute Stage 3 (premortem_only / full_refactor) while enforcing Stage 4 budget reserve. Returns True when completed."""
    frozen = d["frozen"]
    st3 = d["stage3"]
    if st3.get("completed"):
        return True
    branch = st3["branch"]
    top1_id = d["stage2_matrix"]["top1"]
    if (d.get("lineage") or {}).get(top1_id, {}).get("derived_from_baseline"):
        stage4_reserve = max(stage4_reserve, 2 if team.host_initiator else 4)

    if branch == "premortem_only":
        _, pm_author = _pick_stage3_authors(team, d, top1_id)
        st3["premortem_author"] = pm_author
        pm_job = team.jobs.get("premortem", {})
        if not team.result("premortem") and not pm_job.get("skipped"):
            if "premortem" in team.active:
                return False
            rem_calls = team.remaining_call_budget()
            rem_wall = team.remaining_wall_clock()
            if (rem_calls is not None and rem_calls <= stage4_reserve) or (rem_wall is not None and rem_wall <= 0):
                pm_job = team.jobs.setdefault("premortem", {"stage": "premortem", "attempts": []})
                pm_job["skipped"] = "预算或墙钟余量不足（预留 Stage 4 调用），跳过事前验尸"
                st3["missing_evidence"].append(pm_job["skipped"])
                st3["premortem_missing"] = True
                team.event("premortem_skipped", reason=pm_job["skipped"])
                st3["completed"] = True
                return True
            try:
                team.submit("premortem", "premortem", [pm_author], {
                    "frozen": frozen,
                    "target_id": top1_id,
                    "target_proposal": d["proposals"][top1_id],
                    "selected_disagreements": d["selected_disagreements"],
                }, fixed=True, room=f"premortem/{pm_author}")
                return False
            except Blocked as exc:
                pm_job = team.jobs.setdefault("premortem", {"stage": "premortem", "attempts": []})
                pm_job["skipped"] = f"事前验尸不可用：{exc}"
                st3["missing_evidence"].append(pm_job["skipped"])
                st3["premortem_missing"] = True
                st3["completed"] = True
                return True
        if team.result("premortem"):
            d["lineage"][top1_id]["premortem_author"] = pm_author
            st3["premortem"] = team.result("premortem")["value"]
        st3["completed"] = True
        return True

    if branch == "full_refactor":
        refactor_author, pm_author = _pick_stage3_authors(team, d, top1_id)
        st3["refactor_author"] = refactor_author
        st3["premortem_author"] = pm_author

        v2_job = team.jobs.get("v2_refactor", {})
        if not team.result("v2_refactor") and not v2_job.get("skipped"):
            if "v2_refactor" in team.active:
                return False
            rem_calls = team.remaining_call_budget()
            rem_wall = team.remaining_wall_clock()
            prev_failed = any(
                a.get("state") in ("error", "timeout", "invalid", "uncertain")
                for a in v2_job.get("attempts", [])
            )
            need_reserve = stage4_reserve + (1 if frozen["gate"] == "one_way" else 0)
            if (rem_calls is not None and (rem_calls <= need_reserve or (prev_failed and rem_calls <= stage4_reserve + 1))) or (rem_wall is not None and rem_wall <= 0):
                if frozen["gate"] == "one_way" and rem_calls is not None and rem_calls > stage4_reserve and (rem_wall is None or rem_wall > 0):
                    v2_job = team.jobs.setdefault("v2_refactor", {"stage": "v2_refactor", "attempts": []})
                    v2_job["skipped"] = "单向门剩余预算仅够完成强制事前验尸与 Stage 4，跳过 v2 重构并降级为 premortem_only"
                    if v2_job["skipped"] not in st3["missing_evidence"]:
                        st3["missing_evidence"].append(v2_job["skipped"])
                    st3["v2_retained"] = False
                    st3["target_id"] = top1_id
                    st3["branch"] = "premortem_only"
                    team.event("v2_refactor_skipped", reason=v2_job["skipped"], fallback_branch="premortem_only")
                    return _run_stage3_jobs(team, d, stage4_reserve=stage4_reserve)
                v2_job = team.jobs.setdefault("v2_refactor", {"stage": "v2_refactor", "attempts": []})
                v2_job["skipped"] = "预算或墙钟余量不足（预留 Stage 4 调用），跳过 v2 重构与 Stage 3 压测"
                if v2_job["skipped"] not in st3["missing_evidence"]:
                    st3["missing_evidence"].append(v2_job["skipped"])
                st3["v2_retained"] = False
                st3["target_id"] = top1_id
                st3["premortem_missing"] = True
                team.event("v2_refactor_skipped", reason=v2_job["skipped"])
                st3["completed"] = True
                return True
            try:
                team.submit("v2_refactor", "v2_refactor", [refactor_author], {
                    "frozen": frozen,
                    "top1_id": top1_id,
                    "top1_proposal": d["proposals"][top1_id],
                    "all_proposals": d["proposals"],
                    "stage2_matrix": d["stage2_matrix"],
                    "selected_disagreements": d["selected_disagreements"],
                    "open_disagreements": d["open_disagreements"],
                }, fixed=True, room=f"v2_refactor/{refactor_author}")
                return False
            except Blocked as exc:
                v2_job = team.jobs.setdefault("v2_refactor", {"stage": "v2_refactor", "attempts": []})
                v2_job["skipped"] = f"v2 重构不可用：{exc}"
                if v2_job["skipped"] not in st3["missing_evidence"]:
                    st3["missing_evidence"].append(v2_job["skipped"])
                st3["v2_retained"] = False
                st3["target_id"] = top1_id
                st3["premortem_missing"] = True
                team.event("v2_refactor_skipped", reason=v2_job["skipped"])
                st3["completed"] = True
                return True

        if v2_job.get("skipped"):
            st3["v2_retained"] = False
            st3.setdefault("target_id", top1_id)
            st3["premortem_missing"] = True
            st3["completed"] = True
            return True

        v2_res = team.result("v2_refactor")
        v2_val = v2_res["value"]
        parent_id = v2_val["parent_proposal_id"]
        if "substantive_similarity" not in st3:
            substantive, sim = _check_substantive_v2(v2_val, d["proposals"][parent_id])
            st3["substantive_similarity"] = sim
            if not substantive:
                st3["v2_retained"] = False
                st3["v2_discarded_reason"] = (
                    f"v2 与 {parent_id} 相似度 {sim:.2f} >= 0.90 或未实质改变机制/计划/退出/适用条件，保留原方案 {parent_id}"
                )
                st3["target_id"] = parent_id
            else:
                v2_id = "V2"
                st3["v2_retained"] = True
                st3["v2_id"] = v2_id
                st3["target_id"] = v2_id
                parent_lin = d["lineage"][parent_id]
                v2_roots = list(dict.fromkeys([*parent_lin["root_authors"], refactor_author]))
                d["lineage"][v2_id] = {
                    "id": v2_id,
                    "root_authors": v2_roots,
                    "derived_from": [parent_id],
                    "refactor_author": refactor_author,
                    "premortem_author": None,
                    "rereview_author": None,
                    "derived_from_baseline": bool(parent_lin["derived_from_baseline"]),
                    "merged_sources": [f"v2_refactor/{refactor_author}"],
                }
                stripped_v2 = {
                    k: copy.deepcopy(v2_val[k])
                    for k in (
                        "title", "core_mechanism", "summary", "implementation_plan",
                        "alternatives_considered", "key_assumptions", "cost_estimate",
                        "failure_modes", "exit_path", "evidence_anchors", "applicable_conditions",
                    )
                    if k in v2_val
                }
                stripped_v2["proposal_id"] = v2_id
                d["proposals"][v2_id] = stripped_v2

        target_id = st3["target_id"]
        effective_s4_reserve = stage4_reserve
        if st3.get("v2_retained"):
            v2_lin = (d.get("lineage") or {}).get(st3.get("v2_id") or "V2") or {}
            if v2_lin.get("derived_from_baseline"):
                effective_s4_reserve = max(stage4_reserve, 2 if team.host_initiator else 4)
        # Stage 3b: Dispatch premortem || v2_rereview in parallel
        if not team.result("premortem") and not team.jobs.get("premortem", {}).get("skipped") and "premortem" not in team.active:
            rem_calls = team.remaining_call_budget()
            rem_wall = team.remaining_wall_clock()
            if (rem_calls is not None and rem_calls <= effective_s4_reserve) or (rem_wall is not None and rem_wall <= 0):
                pm_job = team.jobs.setdefault("premortem", {"stage": "premortem", "attempts": []})
                pm_job["skipped"] = "预算或墙钟不足（保留 Stage 4 调用），跳过事前验尸"
                st3["missing_evidence"].append(pm_job["skipped"])
                st3["premortem_missing"] = True
            else:
                try:
                    team.submit("premortem", "premortem", [pm_author], {
                        "frozen": frozen,
                        "target_id": target_id,
                        "target_proposal": d["proposals"][target_id],
                        "selected_disagreements": d["selected_disagreements"],
                    }, fixed=True, room=f"premortem/{pm_author}")
                except Blocked as exc:
                    pm_job = team.jobs.setdefault("premortem", {"stage": "premortem", "attempts": []})
                    pm_job["skipped"] = f"事前验尸不可用：{exc}"
                    st3["missing_evidence"].append(pm_job["skipped"])
                    st3["premortem_missing"] = True

        if st3["v2_retained"]:
            v2_id = st3["v2_id"]
            if "rereview_author" not in st3:
                rr_author, disclosure = _pick_rereview_author(team, d, d["lineage"][v2_id], refactor_author, pm_author)
                st3["rereview_author"] = rr_author
                st3["conflict_disclosure"] = disclosure
            rr_author = st3["rereview_author"]
            rr_job = team.jobs.get("v2_rereview", {})
            if rr_author is None:
                if not rr_job.get("skipped"):
                    rr_job = team.jobs.setdefault("v2_rereview", {"stage": "v2_rereview", "attempts": []})
                    rr_job["skipped"] = "基线衍生 v2 缺少满足三席隔离的复评作者"
                    st3["missing_evidence"].append(rr_job["skipped"])
            elif not team.result("v2_rereview") and not rr_job.get("skipped") and "v2_rereview" not in team.active:
                rem_calls = team.remaining_call_budget()
                rem_wall = team.remaining_wall_clock()
                if (rem_calls is not None and rem_calls <= effective_s4_reserve) or (rem_wall is not None and rem_wall <= 0):
                    rr_job = team.jobs.setdefault("v2_rereview", {"stage": "v2_rereview", "attempts": []})
                    rr_job["skipped"] = "预算或墙钟余量不足（预留 Stage 4 调用），跳过 v2_rereview"
                    st3["missing_evidence"].append(rr_job["skipped"])
                else:
                    unchanged = [
                        dim["name"] for dim in frozen["scoring_dims"]
                        if dim["name"] not in v2_val["changed_dimensions"]
                    ]
                    try:
                        team.submit("v2_rereview", "v2_rereview", [rr_author], {
                            "frozen": frozen,
                            "v2_id": v2_id,
                            "parent_id": parent_id,
                            "v2_proposal": d["proposals"][v2_id],
                            "parent_proposal": d["proposals"][parent_id],
                            "changed_dimensions": v2_val["changed_dimensions"],
                            "unchanged_dimensions": unchanged,
                            "conflict_disclosure": st3.get("conflict_disclosure"),
                        }, fixed=True, room=f"v2_rereview/{rr_author}")
                    except Blocked as exc:
                        rr_job = team.jobs.setdefault("v2_rereview", {"stage": "v2_rereview", "attempts": []})
                        rr_job["skipped"] = f"v2_rereview 不可用：{exc}"
                        st3["missing_evidence"].append(rr_job["skipped"])

        pm_done = bool(team.result("premortem") or team.jobs.get("premortem", {}).get("skipped"))
        rr_done = (not st3["v2_retained"]) or bool(team.result("v2_rereview") or team.jobs.get("v2_rereview", {}).get("skipped"))
        if not (pm_done and rr_done):
            return False

        if team.result("premortem"):
            st3["premortem"] = team.result("premortem")["value"]
            d["lineage"][target_id]["premortem_author"] = pm_author
        if st3["v2_retained"] and team.result("v2_rereview"):
            st3["v2_rereview"] = team.result("v2_rereview")["value"]
            d["lineage"][st3["v2_id"]]["rereview_author"] = st3["rereview_author"]
        st3["completed"] = True
        return True

    st3["completed"] = True
    return True


def _run_stage4_loop(team, d, *, synth_base_builder, extra_review_data=None, session_plan=None, session_baseline=None):
    """Run Stage 4 synthesize -> Gate B review/substitute -> Gate A -> seal without re-evaluating post-seal."""
    if d.get("stage4_analysis") is None:
        _compute_stage4_analysis(team, d)

    s1_res = team.result("synthesize/1")
    s1_session = s1_res.get("session") if isinstance(s1_res, dict) else None
    effective_session_plan = (
        session_plan
        or team.s.get("initiator_session")
        or team.cfg.get("initiator_session")
        or s1_session
    )

    # Once seal has been initiated, do NOT re-run _evaluate_stage4_round() on subsequent 50ms ticks.
    if "seal" in team.jobs or d.get("seal_dispatched_round") is not None:
        seal_round = d.get("seal_dispatched_round") or (team.s.get("review") or {}).get("round")
        synth_res = team.result(f"synthesize/{seal_round}") if seal_round else None
        if synth_res and isinstance(synth_res.get("value"), dict):
            candidate = synth_res["value"]["adr_markdown"]
        else:
            candidate = (team.jobs.get("seal", {}).get("pending") or {}).get("candidate", "")
        sha = digest(candidate) if candidate else (team.s.get("review") or {}).get("sha256", "")
        seal_type = d.get("seal_status") or (team.jobs.get("seal", {}).get("pending") or {}).get("seal_type") or "seal"
        seal_data = {
            "candidate": candidate,
            "sha256": sha,
            "seal_type": seal_type,
            "reviewer": team.reviewer,
            "review": team.s.get("review"),
            "mode": team.mode,
            "deliberate": d,
        }
        seal_res = team.result("seal")
        if not seal_res:
            _sync_budget(team, d)
            if team.host_initiator:
                return team.pause_for_host("seal", "seal", seal_data, expected_format="json")
            team.submit("seal", "seal", [team.leader], seal_data, fixed=True,
                        session=effective_session_plan, room="initiator")
            _sync_budget(team, d)
            return None
        return finalize_seal(
            team,
            seal_res["value"],
            seal_data,
            member=seal_res["member"],
            session=seal_res["session"],
            token=seal_res["token"],
        )

    previous = None
    round_outcomes = d.setdefault("stage4_round_outcomes", {})
    for round_no in range(1, 4):
        synth_key = f"synthesize/{round_no}"
        synthesis = team.result(synth_key)
        if not synthesis:
            synth_data = synth_base_builder(round_no, previous)
            _sync_budget(team, d)
            if team.host_initiator:
                return team.pause_for_host(synth_key, "synthesize", synth_data, expected_format="json")
            team.submit(synth_key, "synthesize", [team.leader], synth_data, fixed=True,
                        session=effective_session_plan, room="initiator")
            _sync_budget(team, d)
            return None

        rkey = str(round_no)
        if rkey in round_outcomes:
            saved = round_outcomes[rkey]
            action = saved["action"]
            payload = saved["payload"]
        else:
            action, payload = _evaluate_stage4_round(
                team, d, round_no, synthesis,
                extra_review_data=extra_review_data,
                review_session=session_baseline,
            )
            if action in ("revise", "seal"):
                round_outcomes[rkey] = {"action": action, "payload": copy.deepcopy(payload)}
        _sync_budget(team, d)
        if action == "wait":
            return None
        if action == "revise":
            previous = payload
            continue
        if action == "seal":
            seal_type = payload["seal_type"]
            candidate = payload["candidate"]
            sha = payload["sha256"]
            d["seal_status"] = seal_type
            d["seal_dispatched_round"] = round_no
            seal_data = {
                "candidate": candidate,
                "sha256": sha,
                "seal_type": seal_type,
                "reviewer": team.reviewer,
                "review": payload["review"],
                "mode": team.mode,
                "deliberate": d,
            }
            seal_res = team.result("seal")
            if not seal_res:
                _sync_budget(team, d)
                if team.host_initiator:
                    return team.pause_for_host("seal", "seal", seal_data, expected_format="json")
                team.submit("seal", "seal", [team.leader], seal_data, fixed=True,
                            session=effective_session_plan, room="initiator")
                _sync_budget(team, d)
                return None
            return finalize_seal(
                team,
                seal_res["value"],
                seal_data,
                member=seal_res["member"],
                session=seal_res["session"],
                token=seal_res["token"],
            )

    raise Blocked("达到三轮终稿复核上限：" + str((previous or {}).get("reason", "未通过 Gate B 核验")), category="dispute")


def schedule_hybrid_stage4(team, split_stage4_ctx):
    """Run escalated hybrid Stage 4 through team_deliberate's Gate B / substitute / Gate A / seal loop."""
    d = _ensure_deliberate_state(team)
    frozen = d["frozen"]
    plan_res = team.result("plan")
    baseline_res = team.result("baseline")
    session_plan = plan_res["session"] if plan_res else None
    session_baseline = baseline_res["session"] if baseline_res else None

    def _build_hybrid_synth(round_no, previous):
        synth_data = {
            "round": round_no,
            "plan": split_stage4_ctx.get("tasks", []),
            "discussions": split_stage4_ctx.get("discussions", []),
            "revision": previous,
            "previous_review": previous,
            "mode": team.mode,
            "gate": frozen["gate"],
            "frozen": frozen,
            "proposals": d["proposals"],
            "lineage": d["lineage"],
            "stage2_matrix": d["stage2_matrix"],
            "open_disagreements": d.get("open_disagreements") or [],
            "selected_disagreements": d.get("selected_disagreements") or [],
            "stage3": d.get("stage3"),
            "stage4_analysis": d["stage4_analysis"],
            "recused_routes": d.get("recused_routes") or [],
            "overridden_v_codes": d.get("overridden_v_codes") or [],
            "deliberate": d,
        }
        if split_stage4_ctx.get("plan_revision"):
            synth_data["plan_revision"] = split_stage4_ctx["plan_revision"]
        if split_stage4_ctx.get("adjudications"):
            synth_data["adjudications"] = split_stage4_ctx["adjudications"]
        if split_stage4_ctx.get("roundtable"):
            synth_data["roundtable"] = split_stage4_ctx["roundtable"]
        return synth_data

    extra_review = {"review_dialogue": split_stage4_ctx.get("review_dialogue", [])}
    if baseline_res:
        extra_review["baseline_ticket"] = baseline_res["token"]
    if split_stage4_ctx.get("review_roundtable") is not None:
        extra_review["roundtable"] = split_stage4_ctx["review_roundtable"]
    revise_res = team.result("revise_plan")
    if revise_res:
        revise_payload = {
            "job": "revise_plan",
            "member": revise_res["member"],
            "ticket": revise_res["token"],
            **revise_res["value"],
        }
        extra_review["revise_plan"] = revise_payload
        extra_review["plan_revision"] = revise_payload

    return _run_stage4_loop(
        team, d,
        synth_base_builder=_build_hybrid_synth,
        extra_review_data=extra_review,
        session_plan=session_plan,
        session_baseline=session_baseline,
    )


def schedule_deliberate(team):
    d = _ensure_deliberate_state(team)

    # Stage 0: Freeze issue
    if d.get("frozen") is None:
        if team.host_initiator:
            freeze_res = team.result("freeze_issue")
            if not freeze_res:
                return team.pause_for_host("freeze_issue", "freeze_issue", {
                    "mode": "deliberate",
                    "authors": team.authors,
                    "reviewer": team.reviewer,
                    "gate": team.gate or team.cfg.get("gate", "one_way"),
                    "scoring_dims": team.cfg.get("scoring_dims"),
                    "weights": team.cfg.get("weights"),
                    "hard_constraints": team.cfg.get("hard_constraints", []),
                    "revisit_triggers": team.cfg.get("revisit_triggers", []),
                })
            d["frozen"] = copy.deepcopy(freeze_res["value"])
        else:
            d["frozen"] = {
                "decision_question": team.cfg["topic"],
                "current_baseline_context": team.cfg.get("input", ""),
                "hard_constraints": list(team.cfg.get("hard_constraints") or []),
                "scoring_dims": [dict(x) for x in team.cfg["scoring_dims"]],
                "weights": dict(team.cfg["weights"]),
                "gate": team.cfg.get("gate", "one_way"),
                "revisit_triggers": list(team.cfg.get("revisit_triggers") or []),
                "frozen_by": "cli_auto",
            }
            team.event("issue_frozen", frozen_by="cli_auto", gate=d["frozen"]["gate"])
        d["gate"] = d["frozen"]["gate"]

    frozen = d["frozen"]

    # Stage 1: Parallel blind proposals (3 authors + claude baseline_proposal)
    if not d["proposals"]:
        stage1_keys = []
        for m in team.authors:
            k = f"proposal/{m}"
            stage1_keys.append((m, k, False))
            team.submit(k, "proposal", [m], {"frozen": frozen}, fixed=True, room=k)
        bk = f"proposal/{team.reviewer}"
        stage1_keys.append((team.reviewer, bk, True))
        team.submit(bk, "baseline_proposal", [team.reviewer], {"frozen": frozen}, fixed=True, room=bk)

        if not all(team.result(k) for _, k, _ in stage1_keys):
            _sync_budget(team, d)
            return None

        b_res = team.result(bk)
        team.s["baseline"] = {
            "member": b_res["member"],
            "session": b_res["session"],
            "sha256": digest(encode(b_res["value"])),
            "token": b_res["token"],
        }

        raw_entries = []
        for m, k, is_base in stage1_keys:
            res = team.result(k)
            val = res["value"]
            if is_base and not val.get("has_executable_route"):
                continue
            raw_entries.append({
                "member": m,
                "source": k,
                "is_baseline": is_base,
                "proposal": val,
            })
        _build_stage1_clusters(team, d, raw_entries)
        team.event("stage1_anonymized", proposals=sorted(d["proposals"].keys()), convergence=d["stage1_convergence"])

    # Stage 2: Parallel blind review (claude + 3 authors)
    if d.get("stage2_matrix") is None:
        reviewers = [team.reviewer] + list(team.authors)
        expected_jobs = []
        for r in reviewers:
            expected_ids = [pid for pid in sorted(d["proposals"]) if r not in d["lineage"][pid]["root_authors"]]
            if not expected_ids:
                continue
            rk = f"blind_review/{r}"
            expected_jobs.append((r, rk))
            anon_props = {pid: copy.deepcopy(d["proposals"][pid]) for pid in expected_ids}
            team.submit(
                rk, "blind_review", [r],
                {"frozen": frozen, "expected_proposal_ids": expected_ids, "proposals": anon_props},
                fixed=True, room=rk,
            )
        if not all(team.result(rk) for _, rk in expected_jobs):
            _sync_budget(team, d)
            return None
        review_results = [(r, team.result(rk)) for r, rk in expected_jobs]
        candidate_disagreements = _aggregate_stage2(d, frozen, review_results)
        team.event("stage2_revealed", ranking=d["stage2_matrix"]["ranking"],
                  score_spread=d["stage2_matrix"]["score_spread"],
                  disagreement_count=len(candidate_disagreements))

    # Stage 2 disagreement selection (<= 2)
    cand_disagreements = d.get("candidate_disagreements") or []
    if "disagreements_selected" not in d:
        if not cand_disagreements:
            d["selected_disagreements"] = []
            d["disagreements_selected"] = True
        elif team.host_initiator:
            sel_res = team.result("select_disagreements")
            if not sel_res:
                _sync_budget(team, d)
                return team.pause_for_host("select_disagreements", "select_disagreements", {
                    "mode": "deliberate",
                    "stage2_matrix": d["stage2_matrix"],
                    "candidate_disagreements": cand_disagreements,
                    "open_disagreements": d["open_disagreements"],
                    "max_select": 2,
                })
            sel_ids = set(sel_res["value"]["selected_ids"])
            d["selected_disagreements"] = [c for c in cand_disagreements if c["id"] in sel_ids]
            d["disagreements_selected"] = True
        else:
            d["selected_disagreements"] = _auto_select_disagreements(cand_disagreements)
            d["disagreements_selected"] = True

    # Stage 3: Branching & conditional v2_refactor / premortem / v2_rereview (Gaps 1-3)
    if d.get("stage3") is None:
        conv = d["stage1_convergence"]
        mat = d["stage2_matrix"]
        has_critical = bool(d["selected_disagreements"]) or any(
            c.get("impact_scope") in ("hard_constraint", "ranking", "reversibility")
            for c in cand_disagreements
        )
        has_dispersion = any(c.get("type") == "high_dispersion" for c in cand_disagreements)
        premature = (conv["max_pairwise_similarity"] >= 0.78) or bool(conv["identical_core_mechanisms"])
        zero_ce = (mat.get("substantive_counterexamples", 0) == 0)
        low_spread = (mat.get("score_spread", 0.0) <= 0.5)
        triggers = {
            "has_critical_disagreement": has_critical,
            "has_high_dispersion": has_dispersion,
            "gate_one_way": frozen["gate"] == "one_way",
            "premature_convergence": premature,
            "zero_substantive_counterexamples": zero_ce,
            "low_score_spread": low_spread,
        }
        if has_critical or has_dispersion:
            branch = "full_refactor"
        elif frozen["gate"] == "one_way" or premature or zero_ce or low_spread:
            branch = "premortem_only"
        else:
            branch = "skip"
        d["stage3"] = {
            "branch": branch,
            "triggers": triggers,
            "completed": (branch == "skip"),
            "v2_retained": False,
            "v2_discarded_reason": None,
            "missing_evidence": [],
        }
        team.event("stage3_branched", branch=branch, triggers=triggers)

    st3 = d["stage3"]
    if not st3.get("completed"):
        top1_id_s2 = (d.get("stage2_matrix") or {}).get("top1")
        top1_derived_base = bool((d["lineage"].get(top1_id_s2) or {}).get("derived_from_baseline"))
        if team.host_initiator:
            stage4_reserve = 2 if top1_derived_base else 1
        else:
            stage4_reserve = 4 if top1_derived_base else 3
        if not _run_stage3_jobs(team, d, stage4_reserve=stage4_reserve):
            _sync_budget(team, d)
            return None

    # Stage 4: Deterministic analysis + synthesize -> review/substitute -> Gate A -> seal
    def _build_delib_synth(round_no, previous):
        return {
            "round": round_no,
            "mode": team.mode,
            "gate": frozen["gate"],
            "frozen": frozen,
            "proposals": d["proposals"],
            "lineage": d["lineage"],
            "stage2_matrix": d["stage2_matrix"],
            "open_disagreements": d["open_disagreements"],
            "selected_disagreements": d["selected_disagreements"],
            "stage3": st3,
            "stage4_analysis": d["stage4_analysis"],
            "recused_routes": d["recused_routes"],
            "overridden_v_codes": d["overridden_v_codes"],
            "previous_review": previous,
        }

    session_plan = team.s.get("initiator_session") or team.cfg.get("initiator_session")
    return _run_stage4_loop(team, d, synth_base_builder=_build_delib_synth, session_plan=session_plan)


def _detect_hybrid_conflict(team, split_context):
    subtopics = team.cfg.get("hybrid_subtopics") or []
    if subtopics:
        return True, subtopics[0], "cfg.hybrid_subtopics"
    rt = split_context.get("roundtable") or {}
    if rt.get("conflicts"):
        cf = rt["conflicts"][0]
        return True, cf.get("summary") or f"{cf.get('task_a')} vs {cf.get('task_b')}", "roundtable_conflict"
    od = split_context.get("open_disagreements") or []
    if od:
        first = od[0]
        return True, (first.get("summary") if isinstance(first, dict) else str(first)), "open_disagreements"
    adj = split_context.get("adjudications") or []
    for item in adj:
        if item.get("verdict") in ("conditional_pass", "block"):
            return True, item.get("reason") or item.get("task"), "adjudication"
    # Check opposing route pairs across task drafts
    drafts = []
    for row in split_context.get("discussions") or []:
        for msg in row.get("dialogue") or []:
            if msg.get("stage") == "draft" and isinstance(msg.get("text"), str):
                drafts.append(msg["text"].casefold())
    if len(drafts) >= 2:
        joined = "\n".join(drafts)
        if "互斥" in joined or "路线冲突" in joined:
            return True, "初稿存在互斥路线冲突", "draft_conflict"
        for a, b in _CONFLICT_KEYWORDS:
            if any(a in d and b not in d for d in drafts) and any(b in d and a not in d for d in drafts):
                return True, f"初稿围绕「{a} vs {b}」存在互斥方案", "draft_conflict"
    return False, None, None


def _normalize_split_open_disagreements(split_context):
    norm_od = []
    for idx_od, od_item in enumerate(split_context.get("open_disagreements") or [], 1):
        if isinstance(od_item, dict):
            item_copy = dict(od_item)
            item_copy.setdefault("id", f"OD-SPLIT-{idx_od}")
            item_copy.setdefault("summary", item_copy.get("conflict_id") or "split 阶段未收敛分歧")
            item_copy.setdefault("affected_decision", "影响混合模式局部子议题选型")
            item_copy.setdefault("missing_evidence", "split 圆桌阶段未收敛，待补充实证对比")
            item_copy.setdefault("revisit_trigger", "局部子议题补充验证或指标变化后复议")
            norm_od.append(item_copy)
        else:
            norm_od.append(od_item)
    return norm_od


def schedule_hybrid(team, split_context):
    d = team.s.get("deliberate")
    if isinstance(d, dict) and d.get("completed_local"):
        _sync_budget(team, d)
        return "proceed"

    triggered, subtopic, trigger_source = _detect_hybrid_conflict(team, split_context)
    if not triggered:
        b = team.s.get("budget")
        team.s["deliberate"] = {
            "mode": "hybrid",
            "escalated": False,
            "subtopic": None,
            "budget": copy.deepcopy(b) if isinstance(b, dict) else b,
        }
        team.event("hybrid_passthrough", escalated=False)
        return "proceed"

    d = _ensure_deliberate_state(team)
    d["mode"] = "hybrid"
    d["escalated"] = True
    d["subtopic"] = subtopic
    d["trigger_source"] = trigger_source

    if d.get("frozen") is None:
        d["frozen"] = {
            "decision_question": f"{team.cfg['topic']} — 子议题：{subtopic}",
            "current_baseline_context": team.cfg.get("input", ""),
            "hard_constraints": list(team.cfg.get("hard_constraints") or []),
            "scoring_dims": [dict(x) for x in team.cfg["scoring_dims"]],
            "weights": dict(team.cfg["weights"]),
            "gate": team.cfg.get("gate", "one_way"),
            "revisit_triggers": list(team.cfg.get("revisit_triggers") or []),
            "frozen_by": "hybrid_escalation",
        }
        d["gate"] = d["frozen"]["gate"]
        team.event("hybrid_escalated", subtopic=subtopic, trigger_source=trigger_source)

    frozen = d["frozen"]
    stage4_reserve = 1 if team.host_initiator else 3
    hybrid_missing = d.setdefault("_hybrid_missing_evidence", [])

    # Reuse split facts/drafts & baseline; run local proposals if budget allows, else seed from split drafts.
    if not d["proposals"]:
        need_prop_calls = len(team.authors)
        rem_calls = team.remaining_call_budget()
        rem_wall = team.remaining_wall_clock()
        can_run_proposals = (
            (rem_calls is None or rem_calls >= stage4_reserve + need_prop_calls)
            and (rem_wall is None or rem_wall > 0)
        )
        prop_keys = [f"hybrid/proposal/{m}" for m in team.authors]
        already_started = any(k in team.jobs for k in prop_keys)

        if can_run_proposals or already_started:
            for m in team.authors:
                k = f"hybrid/proposal/{m}"
                team.submit(k, "proposal", [m], {
                    "frozen": frozen,
                    "split_facts": split_context.get("discussions", []),
                }, fixed=True, room=k)
            if not all(team.result(k) for k in prop_keys):
                _sync_budget(team, d)
                return None
            raw_entries = [
                {"member": m, "source": f"hybrid/proposal/{m}", "is_baseline": False,
                 "proposal": team.result(f"hybrid/proposal/{m}")["value"]}
                for m in team.authors
            ]
        else:
            # Seed proposals deterministically from split drafts without consuming extra calls
            raw_entries = []
            for m in team.authors:
                member_texts = [
                    msg["text"]
                    for row in split_context.get("discussions") or []
                    for msg in row.get("dialogue") or []
                    if msg.get("stage") == "draft" and msg.get("sender") == m and isinstance(msg.get("text"), str)
                ]
                body = "\n".join(member_texts).strip() or f"{m} 基于 split 阶段的既有立场"
                raw_entries.append({
                    "member": m,
                    "source": f"split_draft/{m}",
                    "is_baseline": False,
                    "proposal": {
                        "title": f"{m} 局部子议题方案",
                        "core_mechanism": body[:120],
                        "summary": body[:300],
                        "implementation_plan": [body[:200]],
                        "alternatives_considered": [{"name": "对立路线", "rejection_reason": "与本席 split 主张存在冲突"}],
                        "key_assumptions": ["沿用 split 阶段既定输入材料"],
                        "cost_estimate": "沿用 split 估算",
                        "failure_modes": ["存在跨稿路线冲突"],
                        "exit_path": "回退至另一互斥路线",
                        "evidence_anchors": ["split 阶段初稿"],
                        "applicable_conditions": "",
                    },
                })
            msg = "hybrid 剩余预算不足以重跑独立提案，已复用 split 初稿"
            if msg not in hybrid_missing:
                hybrid_missing.append(msg)

        b_res = team.result("baseline")
        if b_res and isinstance(b_res.get("value"), dict) and b_res["value"].get("has_executable_route"):
            raw_entries.append({
                "member": team.reviewer,
                "source": "baseline",
                "is_baseline": True,
                "proposal": b_res["value"],
            })
        _build_stage1_clusters(team, d, raw_entries)

    # Local blind review (if budget permits, else deterministic fallback from split roundtable/disagreements)
    if d.get("stage2_matrix") is None:
        reviewers = [team.reviewer] + list(team.authors)
        br_keys = [(r, f"hybrid/blind_review/{r}") for r in reviewers
                   if any(r not in d["lineage"][pid]["root_authors"] for pid in d["proposals"])]
        already_started = any(rk in team.jobs for _, rk in br_keys)
        rem_calls = team.remaining_call_budget()
        rem_wall = team.remaining_wall_clock()
        can_run_br = (
            (rem_calls is None or rem_calls >= stage4_reserve + len(br_keys))
            and (rem_wall is None or rem_wall > 0)
        )
        if can_run_br or already_started:
            for r, rk in br_keys:
                expected_ids = [pid for pid in sorted(d["proposals"]) if r not in d["lineage"][pid]["root_authors"]]
                anon_props = {pid: copy.deepcopy(d["proposals"][pid]) for pid in expected_ids}
                team.submit(rk, "blind_review", [r], {
                    "frozen": frozen,
                    "expected_proposal_ids": expected_ids,
                    "proposals": anon_props,
                }, fixed=True, room=rk)
            if not all(team.result(rk) for _, rk in br_keys):
                _sync_budget(team, d)
                return None
            _aggregate_stage2(d, frozen, [(r, team.result(rk)) for r, rk in br_keys])
            norm_split_ods = _normalize_split_open_disagreements(split_context)
            if norm_split_ods:
                d["open_disagreements"] = _merge_open_disagreements(d.get("open_disagreements"), norm_split_ods)
        else:
            d["anonymization_revealed"] = True
            dims = [dim["name"] for dim in frozen["scoring_dims"]]
            cands = {}
            for pid in sorted(d["proposals"]):
                cands[pid] = {
                    "proposal_id": pid,
                    "weighted_score": 5.0,
                    "overall_spread": 0.0,
                    "rater_count": 0,
                    "missing_raters": reviewers,
                    "dimensions": {
                        dn: {"mean": None, "spread": 0.0, "stdev": 0.0, "rater_count": 0,
                             "missing_raters": reviewers, "source": "hybrid_budget_skipped", "details": []}
                        for dn in dims
                    },
                    "steelmans": [],
                    "flip_conditions": [],
                    "counterexamples": [],
                }
            ranking = sorted(cands)
            d["stage2_matrix"] = {
                "candidates": cands,
                "ranking": ranking,
                "top1": ranking[0] if ranking else None,
                "score_spread": 0.0,
                "substantive_counterexamples": 0,
            }
            d["open_disagreements"] = _normalize_split_open_disagreements(split_context)
            msg = "hybrid 剩余预算不足，已跳过局部盲评并保留 split 分歧"
            if msg not in hybrid_missing:
                hybrid_missing.append(msg)

    cand_disagreements = d.get("candidate_disagreements") or []
    if "disagreements_selected" not in d:
        d["selected_disagreements"] = _auto_select_disagreements(cand_disagreements)
        d["disagreements_selected"] = True

    if d.get("stage3") is None:
        inherited_missing = list(d.pop("_hybrid_missing_evidence", []))
        has_critical = bool(d["selected_disagreements"]) or any(
            c.get("impact_scope") in ("hard_constraint", "ranking", "reversibility")
            for c in cand_disagreements
        )
        has_dispersion = any(c.get("type") == "high_dispersion" for c in cand_disagreements)
        rem_calls = team.remaining_call_budget()
        rem_wall = team.remaining_wall_clock()
        if has_critical or has_dispersion:
            if (rem_calls is None or rem_calls >= stage4_reserve + 2) and (rem_wall is None or rem_wall > 0):
                branch = "full_refactor"
            elif (rem_calls is None or rem_calls > stage4_reserve) and (rem_wall is None or rem_wall > 0):
                branch = "premortem_only"
                inherited_missing.append("hybrid 剩余预算不足以执行 v2 重构，降级为事前验尸")
            else:
                branch = "skip"
        elif frozen["gate"] == "one_way":
            branch = "premortem_only"
        else:
            branch = "skip"
        d["stage3"] = {
            "branch": branch,
            "completed": (branch == "skip"),
            "v2_retained": False,
            "v2_discarded_reason": None,
            "missing_evidence": inherited_missing,
        }
        if branch == "skip" and (has_critical or has_dispersion or frozen["gate"] == "one_way"):
            skip_msg = "hybrid 剩余预算不足（预留 Stage 4 调用），跳过 Stage 3 压测"
            if skip_msg not in d["stage3"]["missing_evidence"]:
                d["stage3"]["missing_evidence"].append(skip_msg)
            if frozen["gate"] == "one_way":
                d["stage3"]["premortem_missing"] = True
    else:
        d.pop("_hybrid_missing_evidence", None)

    if not d["stage3"].get("completed"):
        if not _run_stage3_jobs(team, d, stage4_reserve=stage4_reserve):
            _sync_budget(team, d)
            return None

    if d.get("stage4_analysis") is None:
        _compute_stage4_analysis(team, d)
    d["completed_local"] = True
    _sync_budget(team, d)
    return "proceed"


def render_deliberate_discussion(state, req=None, embedded=False):
    """Render deliberate / hybrid section of discussion.md while preserving pre-reveal anonymity."""
    state = state if isinstance(state, dict) else {}
    d = state.get("deliberate") if isinstance(state.get("deliberate"), dict) else {}
    raw_jobs = state.get("jobs")
    jobs = raw_jobs if isinstance(raw_jobs, dict) else {}
    lines = []

    if embedded:
        lines.extend(["## 局部升级决策研讨（hybrid）", ""])
        if not d.get("escalated"):
            lines.extend(["未触发互斥路线冲突，沿用 split 流程完成汇总与签收。", ""])
            return "\n".join(lines)
        if d.get("subtopic"):
            lines.extend([f"**升级子议题**　{d['subtopic']}（触发源：{d.get('trigger_source', 'conflict')}）", ""])

    frozen = d.get("frozen")
    if isinstance(frozen, dict):
        lines.extend(["### 冻结决策参数（Stage 0）", ""])
        lines.append(f"- **决策问题**：{frozen.get('decision_question', '')}")
        lines.append(f"- **门类型**：`{frozen.get('gate', 'one_way')}`")
        hcs = frozen.get("hard_constraints")
        if isinstance(hcs, list) and hcs:
            lines.append(f"- **硬约束**：{'；'.join(str(x) for x in hcs)}")
        weights = frozen.get("weights")
        if isinstance(weights, dict) and weights:
            w_parts = []
            for k, v in weights.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                    w_parts.append(f"{k}={float(v):.2f}")
                else:
                    w_parts.append(f"{k}={v}")
            lines.append(f"- **评分维度与权重**：{'，'.join(w_parts)}")
        r_triggers = frozen.get("revisit_triggers")
        if isinstance(r_triggers, list) and r_triggers:
            lines.append(f"- **重评触发器**：{'；'.join(str(x) for x in r_triggers)}")
        lines.append("")

    revealed = bool(d.get("anonymization_revealed"))
    raw_proposals = d.get("proposals")
    proposals = raw_proposals if isinstance(raw_proposals, dict) else {}
    raw_lineage = d.get("lineage")
    lineage = raw_lineage if isinstance(raw_lineage, dict) else {}
    stage1_pids = [
        pid for pid in sorted(proposals)
        if isinstance(proposals.get(pid), dict)
        and not (lineage.get(pid) if isinstance(lineage.get(pid), dict) else {}).get("derived_from")
    ]
    if stage1_pids:
        lines.extend(["### 一、匿名候选方案与谱系（Stage 1）", ""])
        conv = d.get("stage1_convergence")
        if isinstance(conv, dict) and conv:
            lines.append(
                f"- **初稿趋同检测**：最高两两相似度 `{conv.get('max_pairwise_similarity')}`，"
                f"核心机制同构：`{conv.get('identical_core_mechanisms')}`"
            )
        for pid in stage1_pids:
            prop = proposals[pid]
            lin = lineage.get(pid) if isinstance(lineage.get(pid), dict) else {}
            if revealed:
                raw_roots = lin.get("root_authors")
                roots = [str(x) for x in raw_roots] if isinstance(raw_roots, list) else []
                authors_label = ", ".join(roots)
                base_tag = "（含独立基线）" if lin.get("derived_from_baseline") else ""
                header = f"#### {pid} · {prop.get('title', '')}（提出者：{authors_label}{base_tag}）"
            else:
                header = f"#### {pid} · {prop.get('title', '')}（匿名封存中）"
            lines.extend([header, ""])
            lines.append(f"- **核心机制**：{prop.get('core_mechanism', '')}")
            alts = prop.get("alternatives_considered")
            if isinstance(alts, list) and alts:
                alt_txt = "；".join(
                    f"{a.get('name', '')}（淘汰：{a.get('rejection_reason', '')}）"
                    if isinstance(a, dict) else str(a)
                    for a in alts
                )
                lines.append(f"- **淘汰备选**：{alt_txt}")
            lines.append("")

    mat = d.get("stage2_matrix")
    if isinstance(mat, dict):
        lines.extend(["### 二、匿名批量盲评与离散度（Stage 2）", ""])
        ranking = [str(x) for x in mat["ranking"]] if isinstance(mat.get("ranking"), list) else []
        cands_map = mat.get("candidates") if isinstance(mat.get("candidates"), dict) else {}
        lines.append(f"- **Stage 2 排序**：{' > '.join(ranking)}（总分极差 `{mat.get('score_spread')}`）")
        for pid in ranking:
            cand = cands_map.get(pid) if isinstance(cands_map.get(pid), dict) else {}
            lines.append(f"- **{pid}**：加权分 `{cand.get('weighted_score')}`，有效评委 `{cand.get('rater_count')}`")
            steelmans = cand.get("steelmans") if isinstance(cand.get("steelmans"), list) else []
            for sm in steelmans:
                if isinstance(sm, dict):
                    lines.append(f"  - Steelman（{sm.get('reviewer')}）：{sm.get('steelman')}")
                else:
                    lines.append(f"  - Steelman：{sm}")
        lines.append("")

    open_ods = d.get("open_disagreements") if isinstance(d.get("open_disagreements"), list) else []
    sel_ods = d.get("selected_disagreements") if isinstance(d.get("selected_disagreements"), list) else []
    if open_ods or sel_ods:
        lines.extend(["### 未解分歧（open_disagreements）", ""])
        shown_ids = set()
        for od in open_ods:
            if isinstance(od, dict):
                oid = od.get("id")
                if isinstance(oid, str) and oid:
                    shown_ids.add(oid)
                lines.append(f"- `{oid if oid is not None else ''}` {od.get('summary', '')}")
            else:
                lines.append(f"- {od}")
        for sod in sel_ods:
            if isinstance(sod, dict):
                sid = sod.get("id", "")
                if isinstance(sid, str) and sid and sid in shown_ids:
                    continue
                lines.append(f"- `{sid}`（Stage 2 重点分歧）{sod.get('summary', '')}")
            elif sod not in open_ods:
                lines.append(f"- {sod}")
        lines.append("")

    st3 = d.get("stage3")
    if isinstance(st3, dict):
        lines.extend(["### 三、条件重构与事前验尸（Stage 3）", ""])
        lines.append(f"- **分支路径**：`{st3.get('branch')}`")
        if st3.get("v2_discarded_reason"):
            lines.append(f"- **v2 退回原因**：{st3['v2_discarded_reason']}")
        elif st3.get("v2_retained"):
            v2_id = st3.get("v2_id", "V2")
            lines.append(f"- **v2 方案**：`{v2_id}`（重构作者：{st3.get('refactor_author')}，复评作者：{st3.get('rereview_author') or '跳过'}）")
            if isinstance(v2_id, str) and isinstance(proposals.get(v2_id), dict):
                v2_prop = proposals[v2_id]
                v2_lin = lineage.get(v2_id) if isinstance(lineage.get(v2_id), dict) else {}
                raw_der = v2_lin.get("derived_from")
                parent_lbl = ", ".join(str(x) for x in raw_der) if isinstance(raw_der, list) else ""
                lines.extend(["", f"#### {v2_id} · {v2_prop.get('title', '')}（重构作者：{st3.get('refactor_author')}，衍生自：{parent_lbl}）", ""])
                lines.append(f"- **核心机制**：{v2_prop.get('core_mechanism', '')}")
                v2_alts = v2_prop.get("alternatives_considered")
                if isinstance(v2_alts, list) and v2_alts:
                    alt_txt = "；".join(
                        f"{a.get('name', '')}（淘汰：{a.get('rejection_reason', '')}）"
                        if isinstance(a, dict) else str(a)
                        for a in v2_alts
                    )
                    lines.append(f"- **淘汰备选**：{alt_txt}")
        pm = st3.get("premortem")
        if isinstance(pm, dict):
            raw_chains = pm.get("failure_chains")
            chains = raw_chains if isinstance(raw_chains, list) else []
            lines.append(f"- **事前验尸（{st3.get('premortem_author')}）**：共 {len(chains)} 条失败链")
            for ch in chains:
                if isinstance(ch, dict):
                    lines.append(f"  - [{ch.get('severity')}] {ch.get('chain')}（触发：{ch.get('trigger_condition')}；止损：{ch.get('stop_loss_action')}）")
                else:
                    lines.append(f"  - {ch}")
        lines.append("")

    s4 = d.get("stage4_analysis")
    if isinstance(s4, dict):
        lines.extend(["### 四、决策矩阵、敏感性与缺证清单（Stage 4）", ""])
        sens = s4.get("sensitivity") if isinstance(s4.get("sensitivity"), dict) else {}
        lines.append(f"- **±{sens.get('perturbation_pct', 20)}% 权重敏感性**：排序稳定=`{sens.get('rank_stable')}`")
        recused = d.get("recused_routes")
        if isinstance(recused, list) and recused:
            lines.append(f"- **基线局部回避路线**：`{', '.join(str(x) for x in recused)}`")
        miss_ev = s4.get("missing_evidence")
        if isinstance(miss_ev, list) and miss_ev:
            lines.append(f"- **缺证清单**：{'；'.join(str(x) for x in miss_ev)}")
        lines.append("")

    if not embedded:
        gb = d.get("gate_b")
        if isinstance(gb, dict):
            lines.extend(["### 五、Gate B（V1–V5）与 Gate A 核验", ""])
            for code in V_CODES:
                entry = gb.get(code) if isinstance(gb.get(code), dict) else {}
                lines.append(f"- **{code}**：`{entry.get('status')}` — {entry.get('evidence', '')}")
            ov_codes = d.get("overridden_v_codes")
            if isinstance(ov_codes, list) and ov_codes:
                lines.append(f"- **主持人一次性豁免（conditional_seal）**：`{', '.join(str(x) for x in ov_codes)}`")
            lines.append("")

        review_jobs = sorted(
            [
                (name, job)
                for name, job in jobs.items()
                if _strip_hybrid_prefix(name).startswith(("review/", "review_substitute/"))
                and isinstance(job, dict)
                and isinstance(job.get("result"), dict)
            ],
            key=lambda item: str(item[0]),
        )
        if review_jobs:
            lines.extend(["### 终审与替补回执", ""])
            for name, job in review_jobs:
                res = job["result"]
                raw_val = res.get("value")
                val = raw_val if isinstance(raw_val, dict) else {}
                reason = val.get("reason", "") if val else (raw_val.strip() if isinstance(raw_val, str) else "")
                lines.append(f"- **{name}**（{res.get('member')}）：`{val.get('verdict')}` — {reason}")
            lines.append("")

        seal = state.get("seal") if isinstance(state.get("seal"), dict) else {}
        if seal:
            seal_type = seal.get("seal_type") or d.get("seal_status") or "seal"
            lines.extend([
                f"**最终签收（`{seal_type}`）**　{seal.get('member', '')} 已签收 ADR。正文校验值为 `{seal.get('sha256', '')}`。",
                "",
            ])

    return "\n".join(lines).rstrip() + "\n"
