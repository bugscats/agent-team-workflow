#!/usr/bin/env python3
"""Submit and inspect a durable team task in the macOS login session."""
import argparse
from contextlib import contextmanager, ExitStack
import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import time
import uuid

from workflow import APP_DATA, WorkflowError, hud, write_json
import team_archive
import team_desktop

RUNS = APP_DATA / "teams"
SOURCE = Path(__file__).resolve().parent
RUNTIME_FILES = ("team.py", "team_engine.py", "team_deliberate.py", "team_clients.py", "team_archive.py", "team_desktop.py", "workflow.py")
CLIENTS = {"codex", "deepseek", "qoder", "antigravity", "claude"}
DEFAULT_MEMBERS = ["codex", "claude", "deepseek", "qoder"]
TERMINAL = {"completed", "blocked"}
ARCHIVE_PHASES = {"finalizing_archive", "archive_failed"}


def settle_status(directory, state):
    """Publish the business result only after this run's archive obligation is discharged."""
    if state.get("phase") in ARCHIVE_PHASES:
        state["phase"] = state.pop("team_phase")
        if "events" in state:
            from team_engine import atomic, encode
            state["events"].append(dict(seq=len(state["events"]) + 1, time=now(), type=state["phase"],
                                        reason=state.get("reason", ""), report_sha256=state.get("report_sha256")))
            atomic(directory / "events.jsonl", "".join(encode(e) + "\n" for e in state["events"]))
        write_json(directory / "status.json", state)
    materialize_terminal(directory, state)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def now():
    return datetime.now(timezone.utc).isoformat()


def run_dir(run_id):
    if not re.fullmatch(r"[0-9a-f]{12}", run_id):
        raise ValueError("运行编号应为 12 位十六进制")
    return RUNS / run_id


def validate_members(members, initiator, reviewer, host_initiator=False):
    min_members = 3 if host_initiator else 2
    if (len(set(members)) != len(members) or len(members) < min_members
            or set(members) - CLIENTS or {initiator, reviewer} - set(members)
            or initiator == reviewer):
        if host_initiator:
            raise ValueError("前台宿主发起模式须至少包含 3 位不同成员（发起人、独立复核人及至少 1 位协作作者）")
        raise ValueError("请选择至少两位不同的已支持成员，并指定其中不同的发起人与独立复核人")


def validate_routes(config, members):
    allowed = {"executable", "transport", "target", "account_model", "settings", "fallback_cli"}
    for member, route in config.items():
        if member not in members or not isinstance(route, dict) or set(route) - allowed:
            raise ValueError("成员配置包含未知成员或不支持的字段")
        transport = route.get("transport", "cli")
        if transport not in ("cli", "hud", "host") or (member == "antigravity" and transport not in ("hud", "host")):
            raise ValueError("反重力助手须选 host 或 hud，其他成员请选择已支持的 cli、hud 或 host")
        if transport == "hud" and (member not in CLIENTS
                                   or not isinstance(route.get("target"), str) or not route["target"].strip()):
            raise ValueError("面板路由须提供受支持的客户端类型和准确的目标会话")
        if transport in ("cli", "host") and "target" in route:
            raise ValueError("使用已有面板目标时必须明确指定 transport 为 hud")


def job_label(directory):
    return f"local.agent-hud-team.{directory.name}"


def register(directory):
    domain = f"gui/{os.getuid()}"
    result = subprocess.run(["/bin/launchctl", "bootstrap", domain, str(directory / "job.plist")],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"系统后台作业注册失败：{result.stderr.strip()}")


def process_identity(pid):
    if pid <= 1:
        raise ValueError("交接进程编号无效")
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "lstart="],
                            capture_output=True, text=True)
    return result.stdout.strip()


def runtime_path():
    # Node entry points installed by a version manager need a persistent bin directory.
    found = [shutil.which(name) for name in ("node", "dsh", "codex", "qodercli", "claude")]
    bins = [str(Path(item).resolve().parent) for item in found if item]
    dirs = bins + os.get_exec_path()
    return os.pathsep.join(dict.fromkeys(d for d in dirs if os.path.isabs(d)))


def desktop_deepseek_model():
    # Only inspect the model selector; provider credentials remain with the client.
    profile = Path.home() / ".dsh/profiles/desktop/cordis.patch.yml"
    if not profile.is_file():
        return None
    selector = False
    provider = model = None
    with profile.open(encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("- "):
                if selector:
                    break
                selector = line.strip() == "- id: agent-default-model"
            if selector:
                match = re.fullmatch(r"    (model|provider):\s*['\"]?([\w.-]+)['\"]?\s*", line)
                if match and match[1] == "provider":
                    provider = match[2]
                elif match:
                    model = match[2]
    return model if provider == "deepseek-account" else None


def detect_initiator(env=None):
    """Detect which team member client launched this process, falling back to codex."""
    environ = os.environ if env is None else env
    if (environ.get("ANTIGRAVITY_AGENT") or environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or environ.get("__CFBundleIdentifier") == "com.google.antigravity"):
        return "antigravity"
    if environ.get("CLAUDECODE") or environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if environ.get("CODEX_THREAD_ID") or environ.get("CODEX_SANDBOX") or environ.get("CODEX_CI"):
        return "codex"
    if any(k.startswith("QODER_") for k in environ):
        return "qoder"
    if any(k.startswith(("DSH_", "DEEPSEEK_")) for k in environ):
        return "deepseek"
    if env is None:
        pid = os.getppid()
        for _ in range(6):
            if pid <= 1:
                break
            try:
                out = subprocess.check_output(["/bin/ps", "-p", str(pid), "-o", "ppid=,args="], text=True).strip()
            except (OSError, subprocess.SubprocessError):
                break
            parts = out.split(None, 1)
            if len(parts) < 2:
                break
            cmd = parts[1].lower()
            if "antigravity" in cmd:
                return "antigravity"
            if "claude" in cmd and "agent-hud-workflow" not in cmd:
                return "claude"
            if "qoder" in cmd:
                return "qoder"
            if "deepseek" in cmd or "/dsh" in cmd:
                return "deepseek"
            if "codex" in cmd:
                return "codex"
            pid = int(parts[0]) if parts[0].isdigit() else 0
    return "codex"


def default_reviewer(members, initiator):
    """Pick a default independent reviewer distinct from the initiator."""
    for candidate in ("claude", "codex", "qoder", "deepseek", "antigravity"):
        if candidate in members and candidate != initiator:
            return candidate
    return next(m for m in members if m != initiator)


def default_hud_target(member, sessions=None):
    """Find a HUD-ready session for member, preferring idle non-self sessions."""
    if member == "qoder":
        return None  # Qoder HUD relies on stop-hooks and cannot push-wake idle sessions reliably.
    if sessions is None:
        try:
            sessions = hud("list_sessions").get("sessions", [])
        except (WorkflowError, OSError, ValueError):
            return None
    if member == "antigravity":
        candidates = [
            row for row in sessions
            if row.get("client") == "antigravity"
            and row.get("reachable") is not False
            and isinstance(row.get("id"), str) and row["id"].strip()
        ]
    else:
        candidates = [
            row for row in sessions
            if row.get("client") == member
            and row.get("reachable") is True
            and isinstance(row.get("id"), str) and row["id"].strip()
        ]
    if not candidates:
        return None
    caller_ids = set()
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        caller_ids.add(f"antigravity:{os.environ['ANTIGRAVITY_CONVERSATION_ID']}")
    if os.environ.get("CODEX_THREAD_ID"):
        caller_ids.add(os.environ["CODEX_THREAD_ID"])
    default_file = APP_DATA / "default.json"
    if default_file.is_file():
        try:
            saved = read(default_file).get(member)
        except (OSError, ValueError):
            saved = None
        if saved:
            for row in candidates:
                if row["id"] == saved and row.get("state") == "idle" and row["id"] not in caller_ids:
                    return saved
    candidates.sort(key=lambda r: (
        0 if r.get("state") == "idle" else 1,
        0 if (not r.get("self") and r["id"] not in caller_ids) else 1,
    ))
    return candidates[0]["id"]


def default_antigravity_target(sessions=None):
    return default_hud_target("antigravity", sessions)


def submit(request, *, wait_pid=None, initial_plan=None):
    if (request.get("initiator") == "codex" and request.get("initiator_session")
            and request.get("member_config", {}).get("codex", {}).get("transport", "cli") == "cli"):
        request = dict(request, manage_initiator_archive=True)
        team_archive.origin(request)
    run_id = uuid.uuid4().hex[:12]
    directory = run_dir(run_id)
    directory.mkdir(mode=0o700, parents=True)
    runtime = directory / "runtime"
    runtime.mkdir()
    for name in RUNTIME_FILES:
        shutil.copyfile(SOURCE / name, runtime / name)
    write_json(directory / "request.json", request)
    if initial_plan is not None:
        from team_engine import seed_host_plan
        seed_host_plan(directory, request, initial_plan)
    else:
        write_json(directory / "status.json", {"phase": "submitted"})
    submission = {"submitted_at": now(), "submit_pid": os.getpid(), "submit_parent": os.getppid()}
    if wait_pid:
        submission.update(wait_pid=wait_pid, wait_identity=process_identity(wait_pid))
    write_json(directory / "submission.json", submission)
    with (directory / "job.plist").open("wb") as stream:
        plistlib.dump({
            "Label": job_label(directory),
            "ProgramArguments": [str(Path(sys.executable).resolve()), str(runtime / "team.py"),
                                 "worker", str(directory)],
            "WorkingDirectory": str(directory),
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 12,
            "EnvironmentVariables": {"PATH": runtime_path(), "PYTHONDONTWRITEBYTECODE": "1",
                                     "PYTHONUNBUFFERED": "1",
                                     **{k: os.environ[k] for k in ("CODEX_HOME", "CODEX_SQLITE_HOME")
                                        if os.environ.get(k)}},
            "StandardOutPath": str(directory / "service.log"),
            "StandardErrorPath": str(directory / "service.log"),
        }, stream)
    try:
        register(directory)
    except (OSError, RuntimeError) as error:
        failed_state = read(directory / "status.json") if (directory / "status.json").is_file() else {}
        failed_state.update(phase="submission_failed", reason=str(error))
        write_json(directory / "status.json", failed_state)
        raise RuntimeError(f"{error}；可用 resume {run_id} 重新提交") from error
    return directory


def worker(directory):
    existing = read(directory / "status.json")
    if existing.get("phase") == "awaiting_host":
        return
    finished = existing.get("phase") in TERMINAL | ARCHIVE_PHASES
    request = read(directory / "request.json")
    origin_id = request.get("initiator_session")
    if finished and not team_archive.pending(directory) and not team_desktop.outstanding(directory, origin_id):
        settle_status(directory, existing)
        return
    submission = read(directory / "submission.json")
    with (directory / "supervision.jsonl").open("a", encoding="utf-8") as log:
        def record(event):
            log.write(json.dumps({"time": now(), "event": event, "pid": os.getpid(),
                                  "ppid": os.getppid()}) + "\n")
            log.flush()
        record("worker_started")
        # A caller explicitly handing off its live CLI may finish its turn first.
        ident = submission.get("wait_identity")
        if ident:
            while process_identity(submission["wait_pid"]) == ident:
                time.sleep(0.25)
            record("origin_process_exited")
    locks = dict(initiator=request["initiator"], initiator_session=request.get("initiator_session")) if finished else request
    with bound_sessions(directory, locks) as available:
        if not available:
            # Another worker of this same run is already doing the work.
            return
        if not finished:
            execute_worker(directory)
        state = read(directory / "status.json")
        if state.get("phase") in TERMINAL | ARCHIVE_PHASES:
            if team_desktop.outstanding(directory, origin_id):
                try:
                    team_desktop.settle(directory, origin_id, request.get("member_config", {}).get("codex", {}).get("executable") or "codex")
                except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
                    state["desktop_cleanup_error"] = str(error)
                    state["desktop_cleanup_attempts"] = state.get("desktop_cleanup_attempts", 0) + 1
                    write_json(directory / "status.json", state)
                    if state["desktop_cleanup_attempts"] < 3:
                        raise
                    return
                state.pop("desktop_cleanup_error", None)
                write_json(directory / "status.json", state)
            if team_archive.pending(directory):
                try:
                    team_archive.restore(directory, request)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                    entry = team_archive.receipt(directory)
                    count = entry.get("failures", 0) + 1
                    entry.update(failures=count, last_error=type(error).__name__ + ": " + str(error))
                    write_json(directory / team_archive.RECEIPT, entry)
                    state.setdefault("team_phase", state["phase"])
                    state["phase"] = "archive_failed" if count >= 3 else "finalizing_archive"
                    write_json(directory / "status.json", state)
                    if count < 3:
                        raise  # launchd retries restoration without running any completed agent turn.
                    return
            settle_status(directory, state)


def lock_conflict(directory, reason):
    state = read(directory / "status.json")
    if state.get("phase") in TERMINAL | ARCHIVE_PHASES:
        raise RuntimeError(reason)
    state.update(phase="blocked", reason=reason, block_category="technical")
    if team_archive.pending(directory):
        state.update(phase="finalizing_archive", team_phase="blocked")
        write_json(directory / "status.json", state)
        raise RuntimeError(reason)  # Relaunch in cleanup-only mode after releasing the other locks.
    write_json(directory / "status.json", state)
    if state.get("initiator_session") and team_desktop.outstanding(directory, state["initiator_session"]):
        raise RuntimeError(reason)
    materialize_terminal(directory, state)


@contextmanager
def bound_sessions(directory, request):
    """Serialize an explicitly resumed or HUD-bound session across submitted jobs."""
    keys = set()
    if request.get("initiator_session"):
        keys.add((request["initiator"], request["initiator_session"]))
    for member, routing in request.get("member_config", {}).items():
        if routing.get("transport") == "hud" and routing.get("target"):
            keys.add((member, routing["target"]))
    lock_dir = directory.parent / ".session-locks"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    with ExitStack() as opened:
        for key in sorted(keys):
            name = hashlib.sha256(json.dumps(key).encode()).hexdigest()
            handle = opened.enter_context((lock_dir / name).open("a+"))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.seek(0)
                owner = handle.read().strip()
                if owner != directory.name:
                    lock_conflict(directory, f"所选 {key[0]} 既有会话正由另一轮后台任务使用，须另选专用会话")
                yield False
                return
            handle.seek(0)
            previous = handle.read().strip()
            if previous != directory.name and re.fullmatch(r"[0-9a-f]{12}", previous):
                if key[0] == "codex" and team_desktop.outstanding(directory.parent / previous, key[1]):
                    lock_conflict(directory, f"运行 {previous} 仍有桌面投递待核对，请先按原编号恢复")
                    yield False
                    return
                other = team_archive.receipt(directory.parent / previous)
                if other.get("state") == "return_due" and key == ("codex", other.get("session")):
                    lock_conflict(directory, f"原会话仍有待恢复的归档，请先恢复运行 {previous}")
                    yield False
                    return
            handle.seek(0)
            handle.truncate()
            handle.write(directory.name)
            handle.flush()
        yield True


def execute_worker(directory):
    from team_engine import run_team
    try:
        state = run_team(directory)
    except Exception as error:
        # Avoid an endless launchd restart loop on a deterministic worker failure.
        attempts = directory / "worker-failures.json"
        old = read(attempts) if attempts.is_file() else {}
        state = read(directory / "status.json")
        signature = [type(error).__name__, len(state.get("events", []))]
        count = old.get("count", 0) + 1 if old.get("signature") == signature else 1
        write_json(attempts, {"signature": signature, "count": count})
        if count < 3:
            raise
        reason = f"后台在同一检查点连续失败三次（{type(error).__name__}），运行日志保存在 service.log"
        state.update(phase="blocked", reason=reason, block_category="technical")
        if team_archive.pending(directory):
            state.update(phase="finalizing_archive", team_phase="blocked")
        (directory / "report.md").write_text("# 任务阻断\n\n阻断类别：技术阻断（technical）\n\n" + reason + "\n")
        write_json(directory / "status.json", state)
    if state.get("phase") in TERMINAL:
        materialize_terminal(directory, state)


def materialize_terminal(directory, state):
    from team_engine import atomic, candidate_text
    path = directory / "report.md"
    req = read(directory / "request.json") if (directory / "request.json").is_file() else None
    if state["phase"] == "completed":
        review, seal = state["review"], state["seal"]
        text = candidate_text(state["jobs"][f"synthesize/{review['round']}"]["result"]["value"])
        if not isinstance(text, str):
            raise ValueError("终稿校验失败，请保留运行记录核查")
        signature = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if not (signature == review["sha256"] == seal["sha256"] == state["report_sha256"]):
            raise ValueError("终稿校验失败，请保留运行记录核查")
        delib = state.get("deliberate") if isinstance(state.get("deliberate"), dict) else None
        is_v2 = (delib is not None) or ((req or {}).get("mode") in ("deliberate", "hybrid"))
        if is_v2:
            seal_type = seal.get("seal_type") or (delib or {}).get("seal_status") or "seal"
            if seal_type not in ("seal", "conditional_seal", "limited_pilot", "deferred"):
                raise ValueError("终稿校验失败，请保留运行记录核查")
            if seal.get("seal_type") and (delib or {}).get("seal_status") and seal["seal_type"] != delib["seal_status"]:
                raise ValueError("终稿校验失败，请保留运行记录核查")
        if not path.exists() or path.read_bytes() != text.encode("utf-8"):
            atomic(path, text)
    elif not path.exists():
        cat = state.get("block_category")
        cat_map = {"dispute": "争议阻断（dispute）", "technical": "技术阻断（technical）"}
        cat_line = f"阻断类别：{cat_map.get(cat, cat)}\n\n" if cat else ""
        atomic(path, "# 任务阻断\n\n" + cat_line + state.get("reason", "请核对运行记录") + "\n")
    trace = discussion(state, req)
    path = directory / "discussion.md"
    if not path.exists() or path.read_text(encoding="utf-8") != trace:
        atomic(path, trace)


def _excerpt(text, limit=600):
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[:limit].rstrip() + f"\n\n……（初稿共 {len(clean)} 字，已节选前 {limit} 字）"


def _format_inline(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        parts = [f"{k}: {v}" for k, v in value.items() if v not in (None, "", [], {})]
        return "；".join(parts) if parts else json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "；".join(_format_inline(item) for item in value if item not in (None, "", [], {}))
    return str(value)


def discussion(state, request=None):
    """Human-readable full collaboration transcript kept separate from the exact signed deliverable."""
    lines = ["# 团队协作与讨论全过程记录", ""]
    raw_jobs = state.get("jobs")
    jobs = raw_jobs if isinstance(raw_jobs, dict) else {}
    delib = state.get("deliberate") if isinstance(state.get("deliberate"), dict) else None
    mode = (request or {}).get("mode") or (delib or {}).get("mode") or ("deliberate" if delib is not None else "split")

    # 1. 参会成员与通道总览
    if isinstance(request, dict) and request.get("members"):
        initiator = request.get("initiator")
        reviewer = request.get("reviewer")
        raw_mcfg = request.get("member_config")
        mcfg = raw_mcfg if isinstance(raw_mcfg, dict) else {}
        transports = {}
        for job in jobs.values():
            if not isinstance(job, dict):
                continue
            attempts_list = job.get("attempts")
            if not isinstance(attempts_list, list):
                continue
            for att in attempts_list:
                if isinstance(att, dict) and att.get("member") and att.get("transport"):
                    transports.setdefault(att["member"], att["transport"])
        lines.append("## 参会成员与角色")
        lines.append("")
        for m in request["members"]:
            if mode == "deliberate":
                role = (
                    "Driver / 唯一实体 Approver（冻结标准/汇总/签收）" if m == initiator
                    else ("独立基线与终审席（基线入围时局部回避）" if m == reviewer else "独立提案与匿名盲评作者")
                )
            else:
                role = "发起人（规划/汇总/签收）" if m == initiator else ("独立复核人（盲算/终审）" if m == reviewer else "协作作者")
            default_route = "host" if (request.get("host_initiator") and m == initiator) else ("hud" if m == "antigravity" else "cli")
            m_opt = mcfg.get(m) if isinstance(mcfg.get(m), dict) else {}
            route = transports.get(m) or m_opt.get("transport") or default_route
            route_label = "foreground-host" if route == "host" else route
            lines.append(f"- **{m}**：{role}（通道：`{route_label}`）")
        lines.append("")

    if mode == "deliberate":
        try:
            import team_deliberate
            lines.append(team_deliberate.render_deliberate_discussion(state, request, embedded=False).rstrip())
            lines.append("")
        except ImportError:
            lines.extend(["（缺少 team_deliberate 模块，仅展示基础状态）", ""])
        block_category = state.get("block_category")
        if block_category:
            cat_map = {"dispute": "争议阻断（dispute）", "technical": "技术阻断（technical）"}
            lines.extend([f"**阻断类别**　{cat_map.get(block_category, block_category)}", ""])
        if state.get("reason"):
            lines.extend([f"**运行状态说明**　{state['reason']}", ""])
        return "\n".join(lines).rstrip() + "\n"

    # 2. 任务拆解与分工认领
    plan_job = jobs.get("plan") if isinstance(jobs.get("plan"), dict) else {}
    if isinstance(plan_job.get("result"), dict) and isinstance(plan_job["result"].get("value"), dict):
        tasks = plan_job["result"]["value"].get("tasks")
        if isinstance(tasks, list) and tasks:
            host_tag = "，前台宿主" if plan_job["result"].get("transport") == "host" else ""
            lines.extend([f"## 一、任务拆解与认领（由 {plan_job['result'].get('member', '发起人')} 规划{host_tag}）", ""])
            for t in tasks:
                if not isinstance(t, dict):
                    continue
                t_deps = t.get("depends_on") if isinstance(t.get("depends_on"), list) else []
                deps = f"（前置：{', '.join(str(x) for x in t_deps)}）" if t_deps else ""
                lines.append(f"- **{t.get('id')}** · {t.get('role', '')}{deps}：{t.get('deliverable', '')}")
            lines.append("")
    claim_lines = []
    for name, job in jobs.items():
        if isinstance(job, dict) and str(name).startswith("claim/") and isinstance(job.get("result"), dict):
            res = job["result"]
            raw_cval = res.get("value")
            val = raw_cval if isinstance(raw_cval, dict) else {}
            raw_choices = val.get("choices") if isinstance(val.get("choices"), list) else []
            choices = ", ".join(str(c) for c in raw_choices if c is not None) or "无"
            claim_lines.append(f"- **{res.get('member')}** 意向认领 `{choices}`：{val.get('reason', '')}")
            if val.get("plan_feedback"):
                claim_lines.append(f"  - 方案反馈：{_format_inline(val['plan_feedback'])}")
    if claim_lines:
        lines.append("### 成员认领意向")
        lines.append("")
        lines.extend(claim_lines)
        lines.append("")

    revise_job = jobs.get("revise_plan") if isinstance(jobs.get("revise_plan"), dict) else {}
    if isinstance(revise_job.get("result"), dict) and isinstance(revise_job["result"].get("value"), dict):
        rres = revise_job["result"]
        rval = rres["value"]
        raw_action = rval.get("action", "")
        action = raw_action if isinstance(raw_action, str) else ""
        action_label = {"keep": "维持原方案（keep）", "revise": "修订任务方案（revise）"}.get(action, action or str(raw_action))
        host_tag = "，前台宿主" if rres.get("transport") == "host" else ""
        lines.extend([f"### 方案微调裁决（由 {rres.get('member', '发起人')} 裁定{host_tag}）", ""])
        if action_label:
            lines.extend([f"**裁决结果**　{action_label}", ""])
        if rval.get("reason"):
            lines.extend([f"**理由**　{rval['reason']}", ""])
        revised_tasks = rval.get("tasks") if isinstance(rval.get("tasks"), list) else []
        if action == "revise" and revised_tasks:
            lines.append("**修订后任务分工**")
            lines.append("")
            for t in revised_tasks:
                if not isinstance(t, dict):
                    continue
                t_deps = t.get("depends_on") if isinstance(t.get("depends_on"), list) else []
                deps = f"（前置：{', '.join(str(x) for x in t_deps)}）" if t_deps else ""
                lines.append(f"- **{t.get('id')}** · {t.get('role', '')}{deps}：{t.get('deliverable', '')}")
            lines.append("")

    draft_jobs = [(name, job) for name, job in jobs.items() if isinstance(job, dict) and str(name).startswith("draft/")]
    if draft_jobs:
        lines.append("### 实际负责人与接替顺序")
        lines.append("")
        for name, job in draft_jobs:
            raw_atts = job.get("attempts") if isinstance(job.get("attempts"), list) else []
            attempts = " → ".join(
                f"{a.get('member', '')}（第 {a.get('number', '?')} 轮，{a.get('state', '')}）"
                for a in raw_atts if isinstance(a, dict)
            )
            lines.append(f"- **{str(name).split('/', 1)[1]}**：{attempts}")
        lines.append("")

    # 3. 独立复核人盲算基线
    baseline_job = jobs.get("baseline") if isinstance(jobs.get("baseline"), dict) else {}
    if isinstance(baseline_job.get("result"), dict) and isinstance(baseline_job["result"].get("value"), dict):
        bval = baseline_job["result"]["value"]
        lines.extend([f"## 二、独立复核人的盲算基线（{baseline_job['result'].get('member', '')}）", ""])
        if bval.get("assessment"):
            lines.extend([f"**独立初判**　{bval['assessment']}", ""])
        if bval.get("checks"):
            checks = bval["checks"]
            if isinstance(checks, list):
                lines.append("**重点核查项**")
                lines.append("")
                for item in checks:
                    lines.append(f"- {item}")
                lines.append("")
            else:
                lines.extend([f"**重点核查项**　{checks}", ""])

    # 4. 各席初稿核心主张
    draft_with_res = [(name, job) for name, job in draft_jobs if isinstance(job.get("result"), dict) and isinstance(job["result"].get("value"), str)]
    if draft_with_res:
        lines.extend(["## 三、各席初稿要点", ""])
        for name, job in draft_with_res:
            tid = name.split("/", 1)[1]
            res = job["result"]
            lines.extend([f"### {tid} 初稿 · {res.get('member', '')}", "", _excerpt(res["value"]), ""])

    # 5. 成员交叉质询、反对意见、举证交锋与争议裁决
    debate_jobs = [
        (name, job) for name, job in jobs.items()
        if isinstance(job, dict) and job.get("stage") in ("question", "reply", "resolve", "adjudicate") and isinstance(job.get("result"), dict)
    ]
    if debate_jobs:
        lines.extend(["## 四、交叉质询、反对意见与举证交锋", ""])
        pos_map = {"keep": "坚持原观点（keep）", "revise": "接受意见并修订（revise）", "withdraw": "撤回原观点（withdraw）"}
        verdict_map = {
            "clear": "✅ 核对通过（clear）",
            "resolved": "✅ 争议已解决（resolved）",
            "followup": "🔁 仍有缺口，继续追问（followup）",
            "block": "⛔ 无法解决，阻断（block）",
        }
        adj_verdict_map = {
            "revise_pass": "✅ 修订后放行（revise_pass）",
            "conditional_pass": "⚠️ 附条件放行（conditional_pass）",
            "noncore_pass": "✅ 非核心争议放行（noncore_pass）",
            "block": "⛔ 核心争议阻断（block）",
        }
        trigger_map = {
            "resolve_block": "质询方提出阻断（resolve_block）",
            "repeated_followup": "追问重复度过高（repeated_followup）",
            "max_turns": "达到最大交锋轮次仍未收敛（max_turns）",
        }
        for name, job in debate_jobs:
            result = job["result"]
            raw_val = result.get("value")
            value = raw_val if isinstance(raw_val, dict) else {}
            pending = job.get("pending") if isinstance(job.get("pending"), dict) else {}
            if job["stage"] == "adjudicate":
                tid = str(name).split("/", 1)[1] if "/" in str(name) else str(name)
                host_tag = "（前台宿主）" if result.get("transport") == "host" else ""
                lines.extend([f"### 争议影响裁决 · {tid} · {result.get('member', '发起人')}{host_tag}", ""])
                trigger = pending.get("trigger")
                if trigger:
                    tlabel = trigger_map.get(trigger, trigger) if isinstance(trigger, str) else str(trigger)
                    treason = pending.get("trigger_reason")
                    ttext = f"{tlabel}：{treason}" if treason else tlabel
                    lines.extend([f"**触发原因**　{ttext}", ""])
                raw_v = value.get("verdict")
                if raw_v is not None and raw_v != "":
                    v_text = adj_verdict_map.get(raw_v, raw_v) if isinstance(raw_v, str) else str(raw_v)
                    lines.extend([f"**裁决结论**　{v_text}", ""])
                if value.get("reason"):
                    lines.extend([f"**裁决理由**　{value['reason']}", ""])
                elif isinstance(raw_val, str) and raw_val.strip():
                    lines.extend([f"**裁决理由**　{raw_val.strip()}", ""])
                if value.get("conditions"):
                    lines.extend([f"**适用条件 / 限制**　{value['conditions']}", ""])
                continue
            peer = pending.get("from") if job["stage"] == "reply" else pending.get("to")
            member_name = result.get("member", "")
            route = f"{member_name} → {peer}" if peer else member_name
            if job["stage"] == "question":
                label = "核对通过" if value.get("verdict") == "clear" else "提出反对/质询"
            elif job["stage"] == "reply":
                label = "原作者举证与回应"
            else:
                label = "质询人裁定"
            lines.extend([f"### {label} · {str(name).split('/', 1)[1]} · {route}", ""])
            if job["stage"] == "reply" and pending.get("ask_authors"):
                lines.extend([f"**用户点名求证的原话**　{pending['ask_authors']}", ""])
            raw_v = value.get("verdict")
            if raw_v is not None and raw_v != "":
                v_text = verdict_map.get(raw_v, raw_v) if isinstance(raw_v, str) else str(raw_v)
                lines.extend([f"**结论**　{v_text}", ""])
            raw_pos = value.get("position")
            if raw_pos is not None and raw_pos != "":
                pos_text = pos_map.get(raw_pos, raw_pos) if isinstance(raw_pos, str) else str(raw_pos)
                lines.extend([f"**原作者表态**　{pos_text}", ""])
            if job["stage"] == "question" and value.get("verdict") == "clear" and value.get("checked"):
                checked = value["checked"]
                if isinstance(checked, list):
                    lines.append("**已核查项**")
                    lines.append("")
                    for item in checked:
                        lines.append(f"- {item}")
                    lines.append("")
                elif isinstance(checked, str) and checked.strip():
                    lines.extend([f"**已核查项**　{checked.strip()}", ""])
            reason_label = "核查说明 / 负结果" if (job["stage"] == "question" and value.get("verdict") == "clear") else "裁定理由"
            for field, flabel in (("quote", "引用的原文"), ("question", "反对意见 / 质询"), ("impact", "对结论的影响"),
                                  ("basis", "原作者举证与依据"), ("answer_to_user", "原作者对点名问题的答复"),
                                  ("reason", reason_label)):
                if value.get(field):
                    lines.extend([f"**{flabel}**　{value[field]}", ""])
            if not value and isinstance(raw_val, str) and raw_val.strip():
                lines.extend([f"**说明**　{raw_val.strip()}", ""])

    # 6. 跨稿圆桌核对与双边交锋（如有）
    rt_nom_jobs = [
        (name, job) for name, job in jobs.items()
        if isinstance(job, dict) and job.get("stage") == "roundtable_nom" and isinstance(job.get("result"), dict)
    ]
    rt_debate_jobs = [
        (name, job) for name, job in jobs.items()
        if isinstance(job, dict) and job.get("stage") == "roundtable_debate" and isinstance(job.get("result"), dict)
    ]
    rt_summary = state.get("roundtable") if isinstance(state.get("roundtable"), dict) else None
    has_roundtable = bool(rt_nom_jobs or rt_debate_jobs or rt_summary)
    if has_roundtable:
        lines.extend(["## 五、跨稿圆桌核对与双边交锋", ""])
        if rt_nom_jobs:
            lines.extend(["### 跨稿冲突与遗漏提名", ""])
            for name, job in rt_nom_jobs:
                res = job["result"]
                raw_val = res.get("value")
                val = raw_val if isinstance(raw_val, dict) else {}
                member = res.get("member") or str(name).split("/", 1)[1]
                missing = val.get("missing_points") if isinstance(val.get("missing_points"), list) else []
                conflicts = val.get("conflicts") if isinstance(val.get("conflicts"), list) else []
                if not missing and not conflicts:
                    lines.append(f"- **{member}**：无新增遗漏或跨稿冲突")
                else:
                    lines.append(f"- **{member}**")
                    for pt in missing:
                        lines.append(f"  - 遗漏要点：{pt}")
                    for cf in conflicts:
                        if isinstance(cf, dict):
                            cid = cf.get("id") or "C?"
                            pair = f"{cf.get('task_a', '')} ↔ {cf.get('task_b', '')}".strip(" ↔")
                            pair_text = f"（{pair}）" if pair else ""
                            lines.append(f"  - 提名冲突：`{cid}`{pair_text}：{cf.get('summary', '')}")
                        else:
                            lines.append(f"  - 提名冲突：{cf}")
            lines.append("")
        elif rt_summary and (rt_summary.get("missing_points") or rt_summary.get("conflicts")):
            lines.extend(["### 跨稿冲突与遗漏汇总", ""])
            for pt in (rt_summary.get("missing_points") if isinstance(rt_summary.get("missing_points"), list) else []):
                lines.append(f"- 遗漏要点：{_format_inline(pt)}")
            for cf in (rt_summary.get("conflicts") if isinstance(rt_summary.get("conflicts"), list) else []):
                if isinstance(cf, dict):
                    cid = cf.get("id") or "C?"
                    pair = f"{cf.get('task_a', '')} ↔ {cf.get('task_b', '')}".strip(" ↔")
                    pair_text = f"（{pair}）" if pair else ""
                    lines.append(f"- 冲突 `{cid}`{pair_text}：{cf.get('summary', '')}")
                else:
                    lines.append(f"- 冲突：{cf}")
            lines.append("")

        if rt_debate_jobs:
            lines.extend(["### 双边交锋与修订补丁", ""])
            rt_pos_map = {
                "revise": "接受冲突并提交补充修订（revise）",
                "rebut": "维持立场并反驳（rebut）",
            }
            for name, job in rt_debate_jobs:
                res = job["result"]
                raw_val = res.get("value")
                val = raw_val if isinstance(raw_val, dict) else {}
                pending = job.get("pending") if isinstance(job.get("pending"), dict) else {}
                parts = str(name).split("/")
                cid = pending.get("conflict_id") or (parts[1] if len(parts) > 1 else "")
                member = res.get("member") or (parts[2] if len(parts) > 2 else "")
                own_task = pending.get("own_task", "")
                peer_task = pending.get("peer_task", "")
                pair_note = f"（{own_task} vs {peer_task}）" if own_task and peer_task else ""
                lines.extend([f"#### {cid} · {member}{pair_note}", ""])
                raw_rpos = val.get("position")
                if raw_rpos is not None and raw_rpos != "":
                    rpos_text = rt_pos_map.get(raw_rpos, raw_rpos) if isinstance(raw_rpos, str) else str(raw_rpos)
                    lines.extend([f"**立场**　{rpos_text}", ""])
                if val.get("quote"):
                    lines.extend([f"**引用原文**　{val['quote']}", ""])
                if val.get("patch"):
                    lines.extend([f"**补充修订 / 回应**　{val['patch']}", ""])
                elif not val and isinstance(raw_val, str) and raw_val.strip():
                    lines.extend([f"**补充修订 / 回应**　{raw_val.strip()}", ""])

        open_disagreements = (rt_summary or {}).get("open_disagreements") or []
        if open_disagreements:
            lines.extend(["### 未收敛分歧（open_disagreements）", ""])
            for item in open_disagreements:
                if isinstance(item, dict):
                    cid = item.get("id") or item.get("conflict_id")
                    prefix = f"`{cid}` " if cid else ""
                    pair = f"（{item['task_a']} ↔ {item['task_b']}）" if item.get("task_a") and item.get("task_b") else ""
                    summary = item.get("summary") or item.get("reason") or _format_inline(item)
                    extra = f" — {item['reason']}" if item.get("summary") and item.get("reason") else ""
                    lines.append(f"- {prefix}{pair}{summary}{extra}")
                else:
                    lines.append(f"- {item}")
            lines.append("")

    if mode == "hybrid" and (delib is not None or any(isinstance(k, str) and k.startswith("hybrid/") for k in jobs)):
        try:
            import team_deliberate
            lines.append(team_deliberate.render_deliberate_discussion(state, request, embedded=True).rstrip())
            lines.append("")
        except ImportError:
            pass

    # 7. 多轮独立复核与退修记录
    def _strip_hybrid(job_key):
        return job_key[7:] if isinstance(job_key, str) and job_key.startswith("hybrid/") else str(job_key)

    def _review_sort_key(item):
        norm = _strip_hybrid(item[0])
        stage_part, _, suffix = norm.partition("/")
        rnd_num = int(suffix) if suffix.isdigit() else 999
        return (rnd_num, 1 if stage_part == "review_substitute" else 0, 1 if str(item[0]).startswith("hybrid/") else 0, item[0])

    review_jobs = sorted(
        [(name, job) for name, job in jobs.items()
         if _strip_hybrid(name).startswith(("review/", "review_substitute/"))
         and isinstance(job, dict) and isinstance(job.get("result"), dict)],
        key=_review_sort_key,
    )
    review_heading = "## 六、独立复核与签收" if has_roundtable else "## 五、独立复核与签收"
    lines.extend([review_heading, ""])
    if review_jobs:
        rv_map = {"pass": "✅ 复核通过（pass）", "approve": "✅ 复核通过（approve）", "revise": "🔁 要求退修（revise）", "block": "⛔ 复核阻断（block）"}
        for name, job in review_jobs:
            norm = _strip_hybrid(name)
            stage_part, _, rnd = norm.partition("/")
            res = job["result"]
            raw_val = res.get("value")
            val = raw_val if isinstance(raw_val, dict) else {}
            raw_verdict = val.get("verdict")
            verdict = rv_map.get(raw_verdict, raw_verdict) if isinstance(raw_verdict, str) else ""
            if not str(name).startswith("hybrid/") and stage_part == "review":
                lines.extend([f"### 第 {rnd} 轮独立复核 · {res.get('member', '')}（{verdict}）", ""])
            else:
                role_label = "替补独立复核" if stage_part == "review_substitute" else "独立复核"
                lines.extend([f"### 第 {rnd} 轮{role_label}（{name}） · {res.get('member', '')}（{verdict}）", ""])
            finding = val.get("finding")
            findings_raw = val.get("findings")
            if finding:
                findings = [finding]
            elif isinstance(findings_raw, list):
                findings = findings_raw
            elif findings_raw:
                findings = [findings_raw]
            else:
                findings = []
            for f_item in findings:
                if isinstance(f_item, dict):
                    for fk, fl in (("issue", "反对意见 / 发现问题"), ("quote", "引用终稿原文"),
                                   ("change", "要求修改 / 补充证明"), ("prior_quote", "对照先前裁决")):
                        if f_item.get(fk):
                            lines.extend([f"**{fl}**　{f_item[fk]}", ""])
                elif f_item:
                    lines.extend([f"**退修问题 / 反对意见**　{f_item}", ""])
            if val.get("reason"):
                lines.extend([f"**复核意见**　{val['reason']}", ""])
            elif isinstance(raw_val, str) and raw_val.strip():
                lines.extend([f"**复核意见**　{raw_val.strip()}", ""])
    else:
        review = state.get("review")
        if isinstance(review, dict) and review:
            lines.append(f"{review.get('member', '独立复核席')} 的终审意见：{review.get('reason', '')}")
            lines.append("")

    seal = state.get("seal") if isinstance(state.get("seal"), dict) else {}
    if seal:
        seal_job = jobs.get("seal") if isinstance(jobs.get("seal"), dict) else {}
        seal_res = seal_job.get("result") if isinstance(seal_job.get("result"), dict) else {}
        seal_transport = seal_res.get("transport")
        seal_type = seal.get("seal_type") or (delib or {}).get("seal_status")
        type_note = f"（签收类型：`{seal_type}`）" if seal_type else ""
        if seal_transport == "host" or (isinstance(request, dict) and request.get("host_initiator")):
            lines.extend([f"**最终签收**　{seal.get('member', '')} 已在前台宿主会话确认交付{type_note}（通道：`foreground-host`）。正文校验值为 `{seal.get('sha256', '')}`。", ""])
        else:
            lines.extend([f"**最终签收**　{seal.get('member', '')} 已在原发起会话确认交付{type_note}。正文校验值为 `{seal.get('sha256', '')}`。", ""])
    block_category = state.get("block_category")
    if block_category:
        cat_map = {"dispute": "争议阻断（dispute）", "technical": "技术阻断（technical）"}
        lines.extend([f"**阻断类别**　{cat_map.get(block_category, block_category)}", ""])
    if state.get("reason"):
        lines.extend([f"**运行状态说明**　{state['reason']}", ""])
    return "\n".join(lines).rstrip() + "\n"


def resume(directory):
    state = read(directory / "status.json")
    if state.get("phase") == "awaiting_host":
        return
    original = state.get("initiator_session") or (read(directory / "request.json").get("initiator_session")
                                                 if (directory / "request.json").is_file() else None)
    if (state.get("phase") in TERMINAL | ARCHIVE_PHASES and not team_archive.pending(directory)
            and not team_desktop.outstanding(directory, original)):
        settle_status(directory, state)
        return
    service = f"gui/{os.getuid()}/{job_label(directory)}"
    if subprocess.run(["/bin/launchctl", "print", service], capture_output=True).returncode:
        register(directory)
    else:
        # Without -k, launchd leaves an active worker alone.
        subprocess.run(["/bin/launchctl", "kickstart", service], check=True)


def _parse_scoring_dims(raw):
    text = (raw or "").strip()
    if not text:
        raise ValueError("scoring-dims 不能为空")
    if text.startswith("["):
        try:
            items = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"scoring-dims JSON 无效：{exc}") from None
        if not isinstance(items, list) or not items:
            raise ValueError("scoring-dims JSON 须为非空数组")
        return items
    parts = [p.strip() for p in re.split(r"[,，]", text) if p.strip()]
    if not parts:
        raise ValueError("scoring-dims 不能为空")
    return parts


def _parse_weights(raw, scoring_dims=None):
    text = (raw or "").strip()
    if not text:
        raise ValueError("weights 不能为空")
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"weights JSON 无效：{exc}") from None
        if not isinstance(obj, dict) or not obj:
            raise ValueError("weights JSON 须为非空对象")
        return obj
    parts = [p.strip() for p in re.split(r"[,，;；]", text) if p.strip()]
    if not parts:
        raise ValueError("weights 不能为空")
    if "=" not in text:
        if not scoring_dims:
            raise ValueError("使用位置权重列表时必须同时指定 --scoring-dims")
        dim_names = []
        for item in scoring_dims:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
                dim_names.append(item["name"].strip())
            elif isinstance(item, str) and item.strip():
                dim_names.append(item.strip())
            else:
                raise ValueError("scoring-dims 含无效维度名称，无法匹配位置权重")
        values = []
        for part in parts:
            try:
                fv = float(part)
            except ValueError:
                raise ValueError(f"weights 值须为数字：{part}") from None
            if not math.isfinite(fv) or fv <= 0:
                raise ValueError(f"weights 值须为正有限数值：{part}")
            values.append(fv)
        if len(values) != len(dim_names):
            raise ValueError(f"weights 数量（{len(values)}）须与 scoring-dims 数量（{len(dim_names)}）一致")
        return dict(zip(dim_names, values))
    weights = {}
    for pair in parts:
        if "=" not in pair:
            raise ValueError(f"weights 项格式须为 key=value：{pair}")
        k, v = pair.split("=", 1)
        k = k.strip()
        if not k:
            raise ValueError("weights 键名不能为空")
        try:
            fv = float(v.strip())
        except ValueError:
            raise ValueError(f"weights 值须为数字：{v}") from None
        if not math.isfinite(fv) or fv <= 0:
            raise ValueError(f"weights 值须为正有限数值：{v}")
        weights[k] = fv
    if not weights:
        raise ValueError("weights 不能为空")
    return weights


def _parse_str_list_arg(values, name):
    if values is None:
        return None
    items = []
    for raw in values:
        text = (raw or "").strip()
        if not text:
            continue
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise ValueError(f"{name} JSON 无效：{exc}") from None
            if not isinstance(parsed, list):
                raise ValueError(f"{name} JSON 须为字符串数组")
            items.extend(str(x).strip() for x in parsed if str(x).strip())
        elif ";" in text or "；" in text:
            items.extend(p.strip() for p in re.split(r"[;；]", text) if p.strip())
        elif len(values) == 1 and ("," in text or "，" in text):
            items.extend(p.strip() for p in re.split(r"[,，]", text) if p.strip())
        else:
            items.append(text)
    return items


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    start = commands.add_parser("start")
    start.add_argument("--topic", required=True)
    start.add_argument("--input-file", type=Path)
    start.add_argument("--members", default=None,
                       help="逗号分隔的成员名单；省略时默认启用全部 4 位原生命令行成员（codex,claude,deepseek,qoder），不依赖 Agent HUD")
    start.add_argument("--initiator", default=None,
                       help="发起人；省略时自动识别当前客户端（Antigravity 默认启用前台宿主发起模式，其余 CLI 成员运行纯后台模式）")
    start.add_argument("--reviewer", default=None,
                       help="独立复核人；省略时优先选 claude（发起人为 claude 时选 codex）")
    start.add_argument("--transport", choices=("cli", "auto", "hud"), default="cli",
                       help="成员通道策略：cli（默认，纯原生隔离 CLI，零 Agent HUD 依赖）、auto（可选，面板优先 + CLI 兜底）、hud（可选，强制面板）")
    start.add_argument("--mode", choices=("split", "deliberate", "hybrid"), default="split",
                       help="协作路由模式：split（默认分段执行）、deliberate（V2 决策研讨）、hybrid（局部子议题升级研讨）")
    start.add_argument("--gate", choices=("one_way", "two_way"), default=None,
                       help="决策可逆性门类型：one_way（单向门，deliberate/hybrid 默认）或 two_way（双向门）")
    start.add_argument("--scoring-dims", default=None,
                       help="评分维度（逗号分隔名称或 JSON 数组，支持含 name/description/weight 的对象）")
    start.add_argument("--weights", default=None,
                       help="评分维度权重（JSON 对象或逗号/分号分隔 key=value 对，自动归一化为 1.0）")
    start.add_argument("--hard-constraints", action="append", default=None,
                       help="硬约束条目（可重复传入，或传入 JSON 数组 / 分号或逗号分隔列表）")
    start.add_argument("--revisit-triggers", action="append", default=None,
                       help="可观察重评触发器（可重复传入，或传入 JSON 数组 / 分号或逗号分隔列表）")
    start.add_argument("--hybrid-subtopics", action="append", default=None,
                       help="仅用于 hybrid 模式的预设子议题列表（可重复传入或 JSON/分隔列表）")
    start.add_argument("--budget-calls", type=int, default=None,
                       help="全局后台调用预算上限（1–100；deliberate/hybrid 默认 14）")
    start.add_argument("--wall-clock", type=int, default=None,
                       help="全局活跃墙钟上限秒数（1–7200，不含宿主等待；deliberate/hybrid 默认 720）")
    pilot_group = start.add_mutually_exclusive_group()
    pilot_group.add_argument("--allow-unreviewed-two-way-pilot", dest="allow_unreviewed_two_way_pilot",
                             action="store_true", default=None,
                             help="双向门缺少合格替补/复核未完成时允许限量试行（limited_pilot，deliberate/hybrid 默认启用）")
    pilot_group.add_argument("--no-unreviewed-two-way-pilot", "--no-allow-unreviewed-two-way-pilot",
                             dest="allow_unreviewed_two_way_pilot", action="store_false",
                             help="即使双向门也禁止未经独立复核路线限量试行")
    start.add_argument("--host-initiator", action="store_true",
                       help="启用前台宿主发起模式：当前前台宿主亲自执行 plan/freeze_issue/revise_plan/adjudicate/select_disagreements/synthesize/seal，后台 CLI 成员并行执行其余阶段")
    start.add_argument("--plan-file", type=Path,
                       help="前台宿主发起模式下，启动时直接提交 plan（或 deliberate 模式 freeze_issue）JSON 文件，跳过首次暂停")
    start.add_argument("--initiator-session", help="接续已结束或正在交接的发起人专用会话")
    start.add_argument("--desktop-handoff", action="store_true",
                       help="由当前 Codex 桌面会话自行提交；若仍持有写入权，允许向其原生输入队列投递纯文本")
    start.add_argument("--wait-for-pid", type=int, help="在该发起进程退出后才恢复同一会话")
    start.add_argument("--timeout", type=int, default=None,
                       help="单次调用超时秒数（split 默认 180，deliberate/hybrid 默认 120）")
    start.add_argument("--member-config", type=Path, help="逐成员的本机客户端设置 JSON")
    start.add_argument("--timeout-drill", action="store_true", help="仅验收用，延迟首项首轮的交回")
    start.add_argument("--ask-authors", help="要求同伴就此问题向各项原作者求证")
    for action in ("status", "resume", "report", "trace", "host-turn"):
        commands.add_parser(action).add_argument("run_id")
    submit_host = commands.add_parser("submit-host", help="提交前台宿主当前轮次（plan / freeze_issue / revise_plan / adjudicate / select_disagreements / synthesize / seal）的回复并继续后台运行")
    submit_host.add_argument("run_id")
    submit_host.add_argument("--file", type=Path, help="包含前台宿主回复正文的文件路径")
    submit_host.add_argument("--text", help="直接传入前台宿主回复正文")
    wait_cmd = commands.add_parser("wait", help="等待后台团队运行进入 awaiting_host 或终态（completed/blocked）后退出")
    wait_cmd.add_argument("run_id")
    wait_cmd.add_argument("--poll", type=float, default=4.0, help="状态轮询间隔（秒）")
    commands.add_parser("worker", help=argparse.SUPPRESS).add_argument("directory", type=Path)
    return parser


def main(argv=None):
    from team_engine import Blocked as EngineBlocked
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.action == "worker":
            worker(args.directory)
            return
        if args.action == "start":
            explicit_members = args.members is not None
            members = [name.strip() for name in args.members.split(",")] if explicit_members else list(DEFAULT_MEMBERS)
            detected = detect_initiator()
            host_initiator = bool(args.host_initiator)
            if args.initiator:
                initiator = args.initiator
            elif host_initiator:
                initiator = detected
            elif detected == "antigravity" and args.transport == "cli" and (not explicit_members or "antigravity" in members):
                host_initiator = True
                initiator = "antigravity"
            elif detected in members:
                initiator = detected
            else:
                initiator = "codex" if "codex" in members else members[0]
            if (host_initiator or not explicit_members) and initiator not in members:
                members.insert(0, initiator)
            timeout = args.timeout if args.timeout is not None else (180 if args.mode == "split" else 120)
            if not args.topic.strip() or timeout < 5:
                raise ValueError("主题不能为空，常规单次调用的超时至少为 5 秒")
            if args.wait_for_pid and (args.wait_for_pid <= 1 or not args.initiator_session):
                raise ValueError("等待发起进程退出时须同时提供其专用会话编号")
            if args.plan_file and not host_initiator:
                raise ValueError("--plan-file 仅用于前台宿主发起模式（请启用 --host-initiator 或在 Antigravity 宿主默认发起）")
            config = read(args.member_config) if args.member_config else {}
            # Narrow the on-disk manifest to selected members and routing information.
            if not isinstance(config, dict):
                raise ValueError("成员配置应为按成员名分组的 JSON 对象")
            if host_initiator:
                if initiator not in config:
                    config[initiator] = {"transport": "host"}
                elif config[initiator].get("transport") != "host":
                    raise ValueError("前台宿主发起人的 transport 须为 host")
            initiator_session = args.initiator_session
            hud_sessions = None
            need_hud_probe = args.transport != "cli" or (
                "antigravity" in members and not (host_initiator and initiator == "antigravity")
                and config.get("antigravity", {}).get("transport") != "host"
            )
            if need_hud_probe:
                try:
                    hud_sessions = hud("list_sessions").get("sessions", [])
                except (WorkflowError, OSError, ValueError):
                    hud_sessions = []
            for name in list(members):
                if name in config:
                    continue
                if args.transport != "cli" or name == "antigravity":
                    target = default_hud_target(name, hud_sessions)
                    if target:
                        route = {"transport": "hud", "target": target}
                        if args.transport == "auto" and name != "antigravity":
                            route["fallback_cli"] = True
                            if name == "deepseek":
                                model = desktop_deepseek_model()
                                if model:
                                    route["account_model"] = model
                        config[name] = route
                        continue
                    if args.transport == "hud":
                        raise ValueError(f"未检测到可用的 {name} 面板会话；请先在桌面端打开对应会话或改用 --transport auto")
                if name == "deepseek":
                    model = desktop_deepseek_model()
                    config[name] = {"account_model": model} if model else {}
                elif name == "antigravity":
                    if not explicit_members and initiator != "antigravity" and args.reviewer != "antigravity":
                        members.remove("antigravity")
                        print("提示：未检测到运行中的 Antigravity 会话，本轮暂以其余 4 位成员启动。", file=sys.stderr)
                    else:
                        raise ValueError("未检测到可用的反重力助手桌面会话；请先打开 Antigravity 或在 --member-config 中明确指定 hud 和 target")
            reviewer = args.reviewer or default_reviewer(members, initiator)
            validate_members(members, initiator, reviewer, host_initiator=host_initiator)
            validate_routes(config, members)
            request = {"topic": args.topic, "input": args.input_file.read_text() if args.input_file else "",
                       "members": members, "initiator": initiator, "reviewer": reviewer,
                       "timeout_seconds": timeout, "max_attempts": 2, "member_config": config}
            if args.mode != "split":
                request["mode"] = args.mode
            if args.gate is not None:
                request["gate"] = args.gate
            parsed_dims = _parse_scoring_dims(args.scoring_dims) if args.scoring_dims is not None else None
            if parsed_dims is not None:
                request["scoring_dims"] = parsed_dims
            if args.weights is not None:
                request["weights"] = _parse_weights(args.weights, scoring_dims=parsed_dims)
            if args.hard_constraints is not None:
                request["hard_constraints"] = _parse_str_list_arg(args.hard_constraints, "hard-constraints")
            if args.revisit_triggers is not None:
                request["revisit_triggers"] = _parse_str_list_arg(args.revisit_triggers, "revisit-triggers")
            if args.hybrid_subtopics is not None:
                request["hybrid_subtopics"] = _parse_str_list_arg(args.hybrid_subtopics, "hybrid-subtopics")
            if args.budget_calls is not None:
                request["budget_calls"] = args.budget_calls
            if args.wall_clock is not None:
                request["wall_clock_seconds"] = args.wall_clock
            if args.allow_unreviewed_two_way_pilot is not None:
                request["allow_unreviewed_two_way_pilot"] = args.allow_unreviewed_two_way_pilot
            if host_initiator:
                request["host_initiator"] = True
            if initiator_session:
                request["initiator_session"] = initiator_session
            if args.desktop_handoff:
                if (host_initiator or initiator != "codex" or not args.initiator_session
                        or os.environ.get("CODEX_THREAD_ID") != args.initiator_session):
                    raise ValueError("桌面交接须由当前 Codex 会话提交，且发起会话编号须与本会话一致")
                request["desktop_queue_if_busy"] = True
            if args.timeout_drill:
                request["timeout_drill"] = {"task": "first", "timeout_seconds": 3, "delay_seconds": 6}
            if args.ask_authors:
                request["ask_authors"] = args.ask_authors
            from team_engine import validate as engine_validate
            validated = engine_validate(copy.deepcopy(request))
            initial_plan = None
            if args.plan_file:
                from team_engine import Blocked as EngineBlocked, accept as engine_accept
                initial_plan = args.plan_file.read_text(encoding="utf-8")
                authors = [m for m in members if m not in (reviewer, initiator)]
                try:
                    if args.mode == "deliberate":
                        import team_deliberate
                        team_deliberate.accept_deliberate(
                            "freeze_issue",
                            initial_plan,
                            {"mode": "deliberate", "gate": validated.get("gate")},
                            cfg=validated,
                        )
                    else:
                        plan_val = engine_accept("plan", initial_plan, {"authors": authors})
                        if args.timeout_drill:
                            target = request["timeout_drill"]["task"]
                            if target != "first" and target not in [t["id"] for t in plan_val["tasks"]]:
                                raise ValueError("计划没有指定的演练任务")
                except EngineBlocked as exc:
                    raise ValueError(f"预置计划不可为阻断状态：{exc}") from None
            print(submit(request, wait_pid=args.wait_for_pid, initial_plan=initial_plan))
            return
        directory = run_dir(args.run_id)
        if args.action == "resume":
            resume(directory)
        elif args.action == "host-turn":
            state = read(directory / "status.json")
            turn_path = directory / "host-turn.json"
            if state.get("phase") == "awaiting_host" and turn_path.is_file():
                print(json.dumps(read(turn_path), ensure_ascii=False, indent=2))
            else:
                print(json.dumps({
                    "run_id": args.run_id,
                    "phase": state.get("phase"),
                    "awaiting": state.get("awaiting"),
                }, ensure_ascii=False, indent=2))
        elif args.action == "submit-host":
            if args.file is not None and args.text is not None:
                raise ValueError("--file 与 --text 不可同时指定")
            if args.file is not None:
                raw_text = args.file.read_text(encoding="utf-8")
            elif args.text is not None:
                raw_text = args.text
            else:
                raw_text = sys.stdin.read()
            state_before = read(directory / "status.json")
            submitted_job = (state_before.get("awaiting") or {}).get("job")
            from team_engine import submit_host_turn
            state = submit_host_turn(directory, raw_text)
            payload = {
                "run_id": args.run_id,
                "phase": state.get("phase"),
                "job": submitted_job,
            }
            if state.get("phase") in TERMINAL:
                materialize_terminal(directory, state)
                payload["report"] = str(directory / "report.md")
                payload["discussion"] = str(directory / "discussion.md")
                if state.get("phase") == "completed" and isinstance(state.get("deliberate"), dict) and state["deliberate"].get("seal_status"):
                    payload["seal_status"] = state["deliberate"]["seal_status"]
                if state.get("reason"):
                    payload["reason"] = state["reason"]
                if state.get("block_category"):
                    payload["block_category"] = state["block_category"]
            else:
                resume(directory)
            print(json.dumps(payload, ensure_ascii=False))
        elif args.action == "report":
            state = read(directory / "status.json")
            if state.get("phase") in ARCHIVE_PHASES or team_archive.pending(directory) and state.get("phase") in TERMINAL:
                raise ValueError("团队工作已结束，原会话归档尚未确认；可用 status 检查、resume 重试")
            if state.get("phase") not in TERMINAL:
                raise ValueError("后台尚在运行，可用 status 查看进度")
            materialize_terminal(directory, state)
            print((directory / "report.md").read_text())
        elif args.action == "trace":
            req = read(directory / "request.json") if (directory / "request.json").is_file() else None
            print(discussion(read(directory / "status.json"), req))
        elif args.action == "wait":
            interval = max(1.0, float(args.poll))
            while True:
                state = read(directory / "status.json")
                phase = state.get("phase")
                if phase == "awaiting_host":
                    print(json.dumps({
                        "run_id": args.run_id,
                        "phase": phase,
                        "awaiting": state.get("awaiting"),
                    }, ensure_ascii=False))
                    break
                if phase in TERMINAL:
                    materialize_terminal(directory, state)
                    out = {
                        "run_id": args.run_id,
                        "phase": phase,
                        "reason": state.get("reason", ""),
                        "discussion": str(directory / "discussion.md"),
                        "report": str(directory / "report.md"),
                    }
                    if phase == "completed" and isinstance(state.get("deliberate"), dict) and state["deliberate"].get("seal_status"):
                        out["seal_status"] = state["deliberate"]["seal_status"]
                    if state.get("block_category"):
                        out["block_category"] = state["block_category"]
                    print(json.dumps(out, ensure_ascii=False))
                    break
                if phase == "archive_failed":
                    raise ValueError("原会话归档重试失败，请运行 status/resume 排查")
                time.sleep(interval)
        else:
            state = read(directory / "status.json")
            archive = team_archive.receipt(directory)
            if archive:
                state["initiator_archive"] = archive
                if archive["state"] == "return_due" and state.get("phase") in TERMINAL:
                    state["team_phase"] = state["phase"]
                    state["phase"] = "archive_failed" if archive.get("failures", 0) >= 3 else "finalizing_archive"
            print(json.dumps(state, ensure_ascii=False, indent=2))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, EngineBlocked) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
