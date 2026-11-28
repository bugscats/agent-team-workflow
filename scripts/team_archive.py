"""Borrow only the explicitly bound Codex session and durably return its archive state."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import uuid

from workflow import write_json
from team_desktop import rpc
from team_clients import _member_process


RECEIPT = "initiator-archive.json"


def receipt(directory):
    path = directory / RECEIPT
    return json.loads(path.read_text()) if path.is_file() else {}


def pending(directory):
    return receipt(directory).get("state") == "return_due"


def origin(request):
    session = request.get("initiator_session")
    route = request.get("member_config", {}).get("codex", {})
    if (request.get("manage_initiator_archive") is not True or request.get("initiator") != "codex"
            or route.get("transport", "cli") != "cli" or not session or str(uuid.UUID(session)) != session):
        raise ValueError("自动归档仅支持明确绑定的 Codex 原生会话编号")
    return route.get("executable") or "codex", session


def is_archived(executable, session):
    thread = rpc(executable, "thread/read", {"threadId": session, "includeTurns": False}).get("thread")
    if (not isinstance(thread, dict) or thread.get("id") != session
            or not isinstance(thread.get("path"), str) or not thread["path"]):
        raise RuntimeError("Codex 返回的会话标识或路径不可核验")
    path = Path(thread["path"]).resolve()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    if path.parent == home / "archived_sessions":
        return True
    if (home / "sessions") in path.parents:
        return False
    raise RuntimeError("Codex 返回了无法识别的会话存储位置")


@contextmanager
def mutation_lock(directory):
    # A surviving native child holds the same open-file lock. Recovery waits for it
    # before reading the state, even when the original worker was killed mid-command.
    with (directory / "initiator-archive.lock").open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield handle.fileno()


def change(executable, session, action, fd):
    with _member_process([executable, action, session], Path.cwd(), inherited_fds=(fd,),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        code = proc.wait(timeout=25)
    if is_archived(executable, session) != (action == "archive"):
        raise RuntimeError(f"Codex 执行 {action} 后状态未确认（退出码 {code}）")


def prepare(directory, request):
    executable, session = origin(request)
    with mutation_lock(directory) as fd:
        if not is_archived(executable, session):
            return
        entry = receipt(directory)
        if entry and entry.get("session") != session:
            raise RuntimeError("原会话与归档凭据不一致")
        # Write the obligation before the native state change so a killed worker can finish it.
        entry.update(state="return_due", session=session, borrowed_at=datetime.now(timezone.utc).isoformat())
        write_json(directory / RECEIPT, entry)
        change(executable, session, "unarchive", fd)


def restore(directory, request):
    entry = receipt(directory)
    if entry.get("state") != "return_due":
        return
    executable, session = origin(request)
    if entry["session"] != session:
        raise RuntimeError("原会话与归档凭据不一致")
    with mutation_lock(directory) as fd:
        if not is_archived(executable, session):
            change(executable, session, "archive", fd)
        entry.update(state="returned", returned_at=datetime.now(timezone.utc).isoformat())
        entry.pop("last_error", None)
        write_json(directory / RECEIPT, entry)
