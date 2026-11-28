"""Use the native Codex JSON-RPC interface for a specific desktop handoff."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, ExitStack
import fcntl
import hashlib
import json
from pathlib import Path
import time
import uuid

from workflow import clean_env, write_json


@asynccontextmanager
async def rpc_session(executable, options=(), experimental=False, guard=None):
    with ExitStack() as lifecycle:
        args = [executable, *options, "app-server", "--listen", "stdio://"]
        args, group = lifecycle.enter_context(guard(args)) if guard else (args, {})
        proc = await asyncio.create_subprocess_exec(*args, **group,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env=clean_env(), limit=8 * 1024 * 1024)
        async def exchange(number, name, args):
            proc.stdin.write((json.dumps(dict(id=number, method=name, params=args)) + "\n").encode())
            await proc.stdin.drain()
            while line := await proc.stdout.readline():
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    raise RuntimeError("Codex 返回了无效的协议响应")
                if msg.get("id") == number:
                    if not isinstance(msg.get("result"), dict):
                        raise RuntimeError(f"Codex 未确认 {name}")
                    return msg["result"]
            raise RuntimeError("Codex 读取响应时提前结束")
        try:
            await exchange(1, "initialize", {"clientInfo": {"name": "agent_hud_workflow", "version": "1"},
                                             "capabilities": {"experimentalApi": experimental}})
            yield exchange
        finally:
            lifecycle.close()
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.communicate()


async def native_rpc(executable, method, params):
    async with rpc_session(executable) as exchange:
        return await exchange(2, method, params)


def rpc(executable, method, params, timeout=12):
    return asyncio.run(asyncio.wait_for(native_rpc(executable, method, params), timeout=timeout))


def signature(text):
    return hashlib.sha256(text.encode()).hexdigest()


@contextmanager
def receipt_lock(path):
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def reply_in(turn, expected):
    from team_clients import DeliveryUncertain
    messages = [i for i in turn["items"] if i["type"] == "userMessage"]
    texts = [m["content"][0].get("text", "") for m in messages
             if len(m.get("content", ())) == 1 and m["content"][0].get("type") == "text"]
    if not any(signature(text) == expected for text in texts):
        return None
    if len(messages) != 1:
        raise DeliveryUncertain("原会话同一轮还有其他输入，无法唯一归属")
    if turn.get("status") == "inProgress":
        return None
    finals = [i["text"] for i in turn["items"] if i["type"] == "agentMessage"
              and i.get("phase") == "final_answer" and i.get("text")]
    if turn.get("status") != "completed" or len(finals) != 1:
        raise DeliveryUncertain("已匹配到桌面投递，但该轮缺少唯一完整终答")
    return {"text": finals[0], "message_id": turn["id"]}


def find_reply(record, executable, deadline):
    cursor = None
    while time.monotonic() < deadline:
        params = dict(threadId=record["session"], limit=8, itemsView="full", sortDirection="desc")
        if cursor:
            params["cursor"] = cursor
        page = rpc(executable, "thread/turns/list", params, min(12, max(.1, deadline-time.monotonic())))
        for turn in page["data"]:
            answer = reply_in(turn, record["sha256"])
            if answer:
                return dict(**answer, session=record["session"], transport="codex-desktop-queue")
        cursor = page.get("nextCursor")
        if not cursor or any((t.get("startedAt") or time.time()) < record["created"] - 3 for t in page["data"]):
            return None


def observe(path, executable, timeout):
    from team_clients import DeliveryUncertain
    record = json.loads(path.read_text())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        answer = find_reply(record, executable, deadline)
        if answer:
            with receipt_lock(path):
                latest = json.loads(path.read_text())
                if latest.get("settled") == "cancelled":
                    raise DeliveryUncertain("该次投递已取消")
                latest.update(settled="answered", turn_id=answer["message_id"])
                write_json(path, latest)
            return answer
        time.sleep(min(1.5, max(0, deadline - time.monotonic())))
    raise DeliveryUncertain("桌面队列已保留投递凭据，期限内未确认原轮终答")


def outstanding(directory, session):
    result = []
    for path in (directory / "receipts").glob("*.desktop.json"):
        record = json.loads(path.read_text())
        if record.get("session") == session and not record.get("settled"):
            result.append((path, record))
    return result


def settle(directory, session, executable):
    """Release a terminal job's ownership only after observing a turn or removing its exact queued input."""
    for path, _ in outstanding(directory, session):
        with receipt_lock(path):
            record = json.loads(path.read_text())
            if record.get("settled"):
                continue
            answer = find_reply(record, executable, time.monotonic()+12)
            if answer:
                record.update(settled="answered", turn_id=answer["message_id"])
            else:
                page = rpc(executable, "thread/queue/list", dict(threadId=session, limit=100))
                item = next((i for i in page["data"] if i.get("clientUserMessageId") == record["client_id"]
                             and len(i.get("input", [])) == 1 and signature(i["input"][0].get("text", "")) == record["sha256"]), None)
                if not item or (record.get("queue_id") and record["queue_id"] != item["id"]):
                    raise RuntimeError("原桌面投递未获终答且未确认仍在队列，暂时保留原会话占用")
                result = rpc(executable, "thread/queue/delete", dict(threadId=session, queuedSubmissionId=item["id"]))
                if result.get("deleted") is not True:
                    raise RuntimeError("桌面队列未确认撤销本项，保留原会话占用")
                record.update(settled="cancelled", queue_id=item["id"])
            write_json(path, record)


def send_once(executable, session, prompt, path, timeout):
    from team_clients import DeliveryUncertain, INSTRUCTIONS
    path = Path(path)
    text = INSTRUCTIONS + "只作纯文本内部评议，本轮不要调用桌面工具或执行任何外部操作。\n" + prompt
    client_id = str(uuid.uuid4())
    record = dict(session=session, sha256=signature(text), created=time.time(), client_id=client_id)
    with receipt_lock(path):
        if not path.exists():
            write_json(path, record)  # Persist before enqueue. An ambiguous enqueue is never repeated.
            try:
                answer = rpc(executable, "thread/queue/add", dict(threadId=session, clientUserMessageId=client_id,
                             input=[dict(type="text", text=text, text_elements=[])]), min(timeout, 12))
                queued = answer["queuedSubmission"]
                if not isinstance(queued, dict) or queued.get("clientUserMessageId") != client_id or not queued.get("id"):
                    raise ValueError("回执编号不匹配")
                record["queue_id"] = queued["id"]
                write_json(path, record)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                pass  # A lost acknowledgement can still produce a real answer; only observe now.
        else:
            old = json.loads(path.read_text())
            if old.get("session") != session or old.get("sha256") != record["sha256"]:
                raise DeliveryUncertain("原投递的会话或正文不匹配")
    try:
        return observe(path, executable, timeout)
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        raise DeliveryUncertain("桌面投递结果未能唯一确认；保留原回执") from exc
