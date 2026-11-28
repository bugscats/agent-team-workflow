"""Run a single unattended, text-only team turn in the member's own client."""
import asyncio
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import time
from uuid import UUID

from workflow import APP_DATA, HUD, WorkflowError, clean_env, hud


MEMBERS = ('codex', 'qoder', 'deepseek', 'claude', 'antigravity')
INSTRUCTIONS = '你是后台协作成员。只根据本轮和原会话提供的文字作答。不要调用工具、读取文件、操作外部系统、转发消息或要求界面确认。\n'


class DeliveryUncertain(WorkflowError):
    def __init__(self, message, message_id=None):
        super().__init__(message)
        self.message_id = message_id


class ActiveWriter(WorkflowError):
    pass


# This single-threaded launcher forks a guard before exec. The guard stays in the vendor
# client's new process group, keeping that group ID reserved until it kills the group.
_LIFELINE_LAUNCHER = """
import os, signal, sys
lifeline = int(sys.argv[1])
if os.fork():
    os.close(lifeline)
    try:
        os.execvp(sys.argv[2], sys.argv[2:])
    except OSError:
        os._exit(127)
for fd in (0, 1, 2):
    os.close(fd)
try:
    os.read(lifeline, 1)
finally:
    os.killpg(0, signal.SIGKILL)
"""


@contextmanager
def guarded_command(args, inherited_fds=()):
    # Only the worker owns the write end. Even SIGKILL closes it and wakes the group guard.
    reader, writer = os.pipe()
    try:
        cmd = [sys.executable, '-I', '-S', '-c', _LIFELINE_LAUNCHER, str(reader), *args]
        yield cmd, dict(pass_fds=(reader, *inherited_fds), start_new_session=True)
    finally:
        os.close(writer)
        os.close(reader)


@contextmanager
def _member_process(args, directory, *, inherited_fds=(), **streams):
    proc = None
    try:
        with guarded_command(args, inherited_fds) as (cmd, group):
            proc = subprocess.Popen(cmd, cwd=directory, env=clean_env(), **group, **streams)
            yield proc
    finally:
        if proc is not None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=3)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream:
                        stream.close()


def _run(args, directory, timeout, prompt):
    try:
        with _member_process(args, directory, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE) as proc:
            stdout, stderr = proc.communicate(prompt, timeout=timeout)
    except OSError as error:
        raise WorkflowError(f'{Path(args[0]).name} 无法启动：{error.strerror}') from None
    except subprocess.TimeoutExpired:
        raise WorkflowError(f'{Path(args[0]).name} 调用超时') from None
    if proc.returncode:
        if 'resume' in args and len(args) >= 2 and _uuid(args[-2]):
            expected = f"thread {args[-2]} already has an active writer (code -32600)"
            if expected in stderr and '"thread.started"' not in stdout:
                raise ActiveWriter("原桌面客户端仍持有该会话的写入权")
        # CLIs may echo the prompt or credentials in diagnostics. Return known categories only.
        output = (stderr + stdout).lower()
        reason = ''
        if any(tag in output for tag in ('missing_credential', 'not logged in', 'sign_in_required', '401 unauthorized')):
            reason = '，客户端未登录或缺少模型凭据'
        elif any(tag in output for tag in ('rate_limit', 'rate limit', 'insufficient_quota')):
            reason = '，额度不足或请求限流'
        raise WorkflowError(f'{Path(args[0]).name} 退出码 {proc.returncode}{reason}')
    return stdout


def _events(raw):
    try:
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    except ValueError:
        raise WorkflowError('客户端返回了无效的 JSON 事件') from None
    if not events or not all(isinstance(event, dict) for event in events):
        raise WorkflowError('客户端没有返回有效事件')
    return events


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _valid_session(member, value):
    if member == 'deepseek':
        return isinstance(value, str) and value.startswith('session-') and _uuid(value[8:])
    return _uuid(value)


def _codex_args(executable, *, relay=False):
    args = [executable, '-a', 'never', '-s', 'read-only', '-c', 'web_search="disabled"']
    for feature in ('shell_tool', 'apps', 'plugins', 'hooks', 'multi_agent', 'computer_use', 'browser_use', 'image_generation'):
        args.extend(('--disable', feature))
    if relay:
        args.extend(('-c', 'mcp_servers.agent-hud.command=' + json.dumps(str(HUD)),
                     '-c', 'mcp_servers.agent-hud.args=["--mcp"]',
                     '-c', 'mcp_servers.agent-hud.enabled_tools=["send_message"]'))
    return args + ['exec', '--ignore-user-config', '--json', '--skip-git-repo-check']


def _deepseek(executable, prompt, directory, timeout, session, model):
    # The shipped headless profile supports model/permission overlays without editing user profiles.
    tools = ('web', 'bash', 'pwsh', 'jobs', 'fs', 'fs-search', 'working-directory', 'skill',
             'agent-team', 'subagent-control', 'subagent', 'subagent-fork', 'workflow', 'plugin-manager',
             'todo', 'goal')
    patch = [dict(id='tool-' + name, disabled=True) for name in tools]
    args = [executable, 'headless']
    if model is not None:
        if not isinstance(model, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}', model):
            raise WorkflowError('DeepSeek 帐号模式需要有效模型标识')
        if not Path('/usr/bin/sandbox-exec').is_file():
            raise WorkflowError('此系统不能以只读方式使用本机 DeepSeek 帐号')
        patch.extend(dict(id=name, disabled=False) for name in ('credentials', 'authorization', 'deepseek-account'))
        patch.append(dict(id='agent-default-model', config=dict(provider='deepseek-account', model=model)))
        # The official account provider can invalidate an expired credential. Disallow those writes,
        # including its atomic replacement and writer lock, while allowing ordinary session storage.
        policy = r'(version 1)(allow default)(deny file-write* (regex #"/\.credentials\.yaml([^/]*)$"))'
        args = ['/usr/bin/sandbox-exec', '-p', policy] + args
    with TemporaryDirectory(prefix='agent-hud-dsh-') as scratch:
        path = Path(scratch) / 'read-only.json'
        path.write_text(json.dumps(patch))
        args.extend(('--patch', str(path), '--json', '--permission-mode', 'read-only', '--approval-policy', 'never'))
        if session:
            args.extend(('--session-id', session))
        return _run(args + ['-'], directory, timeout, INSTRUCTIONS + prompt)


def _claude_settings_path(config):
    custom = config.get('settings')
    if custom:
        path = Path(custom).expanduser()
        if not path.is_file():
            raise WorkflowError('指定的 Claude 配置文件不存在')
        return str(path)
    default = APP_DATA / 'claude-team' / '.claude' / 'settings.local.json'
    return str(default) if default.is_file() else None


def _cli(member, prompt, directory, timeout, session, config):
    names = {'codex':'codex', 'qoder':'qodercli', 'deepseek':'dsh', 'claude':'claude'}
    executable = config.get('executable') or shutil.which(names[member]) or names[member]
    if member == 'codex':
        args = _codex_args(executable)
        if session:
            args.extend(('resume', '--ignore-user-config', '--json', '--skip-git-repo-check', session))
        args.append('-')
    elif member == 'deepseek':
        raw = _deepseek(executable, prompt, directory, timeout, session, config.get('account_model'))
    else:
        args = [executable, '-p', '--tools', '', '--strict-mcp-config', '--output-format', 'json']
        if member == 'qoder':
            args.extend(('--mcp-config', '{"mcpServers":{}}', '--permission-mode', 'dont_ask'))
        else:
            args.extend(('--safe-mode', '--permission-mode', 'dontAsk'))
            settings = _claude_settings_path(config)
            if settings:
                args.extend(('--settings', settings))
        if session:
            args.extend(('--resume', session))

    if member != 'deepseek':
        began = time.monotonic()
        try:
            raw = _run(args, directory, timeout, INSTRUCTIONS + prompt)
        except ActiveWriter:
            if member != 'codex' or not session or not config.get('_desktop_receipt'):
                raise
            from team_desktop import send_once
            remaining = timeout - (time.monotonic() - began)
            if remaining <= 0:
                raise WorkflowError('本次桌面投递已到期') from None
            return send_once(executable, session, prompt, config['_desktop_receipt'], remaining)
    events = _events(raw)
    if member == 'codex':
        starts = [e.get('thread_id') for e in events if e.get('type') == 'thread.started']
        if len(starts) != 1 or events[-1].get('type') != 'turn.completed':
            raise WorkflowError('Codex 未完成本轮或未返回唯一线程')
        identity = starts[0]
        messages = [e['item'].get('text') for e in events if e.get('type') == 'item.completed'
                    and e.get('item', {}).get('type') == 'agent_message']
        answer = messages[-1] if messages else None
    elif member == 'deepseek':
        event = events[-1]
        identity = event.get('sessionId')
        sessions = [e.get('sessionId') for e in events if e.get('type') == 'session']
        if event.get('type') != 'final' or sessions != [identity] or (event.get('reason') or {}).get('kind') != 'completed':
            raise WorkflowError('DeepSeek 未正常完成本轮')
        answer = event.get('text')
    else:
        event = events[-1]
        if event.get('type') != 'result' or event.get('is_error') or event.get('subtype') != 'success':
            raise WorkflowError(f'{member} 未正常完成本轮')
        identity, answer = event.get('session_id'), event.get('result')
    if not _valid_session(member, identity) or (session and identity != session):
        raise WorkflowError(f'{member} 返回的会话身份无效或与请求不一致')
    if not isinstance(answer, str) or not answer.strip():
        raise WorkflowError(f'{member} 未返回答复正文')
    return dict(text=answer.strip(), session=identity, transport=f'{member}-cli')


def _receipt(event, payload):
    item = event.get('item', {})
    if (event.get('type'), item.get('type'), item.get('server'), item.get('tool')) != (
            'item.completed', 'mcp_tool_call', 'agent-hud', 'send_message'):
        return None
    for block in (item.get('result') or {}).get('content', []):
        if block.get('type') != 'text':
            continue
        try:
            receipt = json.loads(block['text'])
        except (KeyError, ValueError):
            continue
        if isinstance(receipt, dict) and re.fullmatch(r'm-[a-f0-9]{12}', str(receipt.get('id', ''))):
            if item.get('arguments') != payload:
                raise DeliveryUncertain(f'面板实际投递参数与指定原文不符，保留原编号 {receipt["id"]}', receipt['id'])
            return receipt
    return None


def _dispatch(args, directory, timeout, directive, payload):
    # Stop the one-shot relay on the server receipt itself. Waiting for the relay model's
    # final answer could lose an already-delivered id on timeout or let it send twice.
    deadline = time.monotonic() + timeout
    with TemporaryFile() as source:
        source.write(directive.encode())
        source.seek(0)
        with _member_process(args, directory, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            pending = b''
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while selector.select(max(0, deadline - time.monotonic())):
                    block = os.read(proc.stdout.fileno(), 65536)
                    if not block:
                        break
                    lines = (pending + block).split(b'\n')
                    pending = lines.pop()
                    for line in lines:
                        receipt = _receipt(json.loads(line), payload)
                        if receipt:
                            return receipt
                    if time.monotonic() >= deadline:
                        break
    return None


def _native_receipt(result):
    candidates = [result.get('structuredContent')]
    for block in result.get('content') or []:
        if not isinstance(block, dict) or block.get('type') != 'text':
            continue
        try:
            candidates.append(json.loads(block['text']))
        except (KeyError, ValueError, TypeError):
            continue
    for receipt in candidates:
        if not isinstance(receipt, dict):
            continue
        if receipt.get('state') == 'refused' or receipt.get('delivered') is False:
            raise WorkflowError('面板拒绝投递：' + str(receipt.get('reason') or '未说明原因'))
        mid = receipt.get('id')
        if isinstance(mid, str) and re.fullmatch(r'm-[a-f0-9]{12}', mid):
            if result.get('isError'):
                raise DeliveryUncertain('面板返回错误及投递编号，须核验原编号', mid)
            return receipt
        if receipt.get('delivered') is True:
            if result.get('isError'):
                raise DeliveryUncertain('面板返回错误，须核验投递状态')
            return receipt
    raise DeliveryUncertain('面板未确认本次发信，保留原轮次')


async def _send_claude(executable, directory, payload, timeout):
    from team_desktop import rpc_session
    options = ['-c', 'mcp_servers.agent-hud.command=' + json.dumps(str(HUD)),
               '-c', 'mcp_servers.agent-hud.args=["--mcp"]',
               '-c', 'mcp_servers.agent-hud.enabled_tools=["send_message"]']
    sent = False
    receipt = None

    async def deliver():
        nonlocal sent, receipt
        async with rpc_session(executable, options, experimental=True, guard=guarded_command) as exchange:
            thread = await exchange(2, 'thread/start', dict(cwd=str(directory), ephemeral=True,
                                    approvalPolicy='never', sandbox='read-only'))
            identity = thread['thread']['id']
            inventory = await exchange(3, 'mcpServerStatus/list', dict(threadId=identity, serverName='agent-hud'))
            if not any(row.get('name') == 'agent-hud' and 'send_message' in row.get('tools', {})
                       for row in inventory.get('data', [])):
                raise WorkflowError('面板发信工具未就绪，尚未投递')
            sent = True
            result = await exchange(4, 'mcpServer/tool/call', dict(threadId=identity, server='agent-hud',
                                    tool='send_message', arguments=payload))
            receipt = _native_receipt(result)

    try:
        await asyncio.wait_for(deliver(), timeout)
    except WorkflowError:
        raise
    except (RuntimeError, OSError, ValueError, TypeError, AttributeError, KeyError, asyncio.TimeoutError) as error:
        if receipt:
            return receipt  # The HUD acknowledged before local teardown failed.
        if sent:
            raise DeliveryUncertain('发信后未取得面板回执，保留原轮次') from error
        raise WorkflowError('本机发信工具准备失败，尚未投递') from error
    return receipt


def _hud_call(member, prompt, directory, timeout, session, config):
    target = config.get('target') or session
    if not target or (session and session != target):
        raise WorkflowError(f'{member} 需要专用面板会话且后续目标须与原会话一致')
    deadline = time.monotonic() + timeout
    listed = hud('list_sessions').get('sessions', [])
    if not any(row.get('id') == target and row.get('client') == member and row.get('reachable') is not False
               for row in listed):
        raise WorkflowError(f'{member} 面板会话不可达或客户端类型不符')
    budget = deadline - time.monotonic()
    if budget <= 0:
        raise WorkflowError('面板查询超时，尚未投递')
    # HUD authenticates the sender from its native agent. Its only configured MCP tool is send_message.
    executable = config.get('codex_executable') or shutil.which('codex') or 'codex'
    payload = dict(to=target, text=INSTRUCTIONS + prompt, reply_hint=False)
    try:
        receipt = asyncio.run(_send_claude(executable, directory, payload, budget))
    except (OSError, ValueError):
        raise DeliveryUncertain('面板投递中断，避免重复发送') from None
    if not receipt:
        raise DeliveryUncertain('面板未返回可验证的投递编号，避免重复发送')
    mid = receipt.get('id')
    if not mid and receipt.get('delivered') is True:
        if member == 'antigravity':
            match = re.search(r'"ticket"\s*:\s*"([a-f0-9]{16,64})"', prompt)
            marker = match.group(1) if match else prompt.strip()[-80:]
            while time.monotonic() < deadline:
                local_reply = _antigravity_transcript_reply(target, marker)
                if local_reply:
                    return dict(text=local_reply, session=target, transport='hud', message_id=None)
                time.sleep(min(1, max(0, deadline - time.monotonic())))
            raise DeliveryUncertain('面板投递等待 Antigravity 回复超时，避免重复发送')
        raise DeliveryUncertain('面板已确认投递但未返回回执编号，无法轮询答复')
    if receipt.get('state') == 'refused':
        raise WorkflowError(f'面板拒绝投递 {mid}')
    record = config.get('_record_delivery')
    if callable(record):
        try:
            record(mid)
        except Exception:
            raise DeliveryUncertain(f'面板已返回编号 {mid}，本地保存投递编号失败', mid) from None
    return recover_hud(member, target=target, message_id=mid, timeout=max(0, deadline - time.monotonic()))


def _antigravity_transcript_reply(target, mid):
    """Read Antigravity's local transcript when Agent HUD leaves a completed turn in 'started'."""
    if not isinstance(target, str) or not target.startswith('antigravity:'):
        return None
    conv_id = target.split(':', 1)[1]
    if not _uuid(conv_id):
        return None
    for name in ('transcript_full.jsonl', 'transcript.jsonl'):
        log = Path.home() / '.gemini' / 'antigravity' / 'brain' / conv_id / '.system_generated' / 'logs' / name
        if not log.is_file():
            continue
        try:
            lines = log.read_text(encoding='utf-8').splitlines()
        except OSError:
            continue
        matched = False
        reply = None
        for raw in lines:
            if not raw.strip():
                continue
            try:
                step = json.loads(raw)
            except ValueError:
                continue
            stype = step.get('type')
            if stype == 'USER_INPUT':
                if matched:
                    break
                if mid in str(step.get('content') or ''):
                    matched = True
            elif matched and stype == 'PLANNER_RESPONSE' and step.get('status') == 'DONE':
                content = step.get('content')
                if isinstance(content, str) and content.strip() and not step.get('tool_calls'):
                    reply = content.strip()
        if reply:
            return reply
    return None


def recover_hud(member, *, target: str, message_id: str, timeout: float) -> dict:
    """Poll an existing receipt, including after a worker restart. Never dispatch another turn."""
    mid = message_id
    if member not in MEMBERS or not target or not isinstance(mid, str) or not re.fullmatch(r'm-[a-f0-9]{12}', mid):
        raise WorkflowError('恢复面板投递需要有效的成员、目标和原投递编号')
    if not math.isfinite(timeout) or timeout < 0:
        raise WorkflowError('面板恢复超时参数无效')
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = hud('get_message', {'id':mid})
        except (WorkflowError, OSError, ValueError):
            result = None
        if result:
            recipient = result.get('to') or {}
            if result.get('id') != mid or recipient.get('sessionId') != target or recipient.get('client') != member:
                raise DeliveryUncertain(f'面板回执 {mid} 的目标或编号不匹配', mid)
            state = result.get('state')
            if state == 'done' and isinstance(result.get('answer'), str) and result['answer'].strip():
                return dict(text=result['answer'].strip(), session=target, transport='hud', message_id=mid)
            if member == 'antigravity' and state in ('started', 'taken'):
                local_reply = _antigravity_transcript_reply(target, mid)
                if local_reply:
                    return dict(text=local_reply, session=target, transport='hud', message_id=mid)
            if state in ('expired', 'refused'):
                raise WorkflowError(f'面板投递 {mid} 终止：{state}')
            if state in ('uncertain', 'replied', 'done'):
                raise DeliveryUncertain(f'面板投递 {mid} 为 {state}，未获得可验证的本轮答复', mid)
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise DeliveryUncertain(f'面板投递 {mid} 等待超时，保留原编号', mid)


def emit_flight(sender: str, receiver: str, *, lane: str | None = None, from_left: bool = True) -> bool:
    """Fire a visual-only paper-plane animation in Agent HUD for CLI handoffs. Best-effort, never raises."""
    import socket
    if not sender or not receiver or 'unittest' in sys.modules:
        return False
    sock_path = Path.home() / 'Library' / 'Application Support' / 'app.agenthud.mac' / 'tools' / 'mcp.sock'
    if not sock_path.exists():
        return False
    params = {'from': sender, 'to': receiver, 'fromLeft': from_left}
    if lane:
        params['lane'] = lane
    payload = json.dumps({'id': 1, 'method': 'emit_flight', 'params': params}).encode() + b'\n'
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(1.5)
            conn.connect(str(sock_path))
            conn.sendall(payload)
            conn.shutdown(socket.SHUT_WR)
            reply = conn.recv(4096)
        data = json.loads(reply.decode('utf-8', errors='ignore').splitlines()[0]) if reply else {}
        return bool((data.get('result') or {}).get('ok'))
    except Exception:
        return False


def call(member, prompt, *, directory: Path, timeout: float, session: str | None = None,
         member_config: dict | None = None) -> dict:
    """Use the same working directory on native resume. `target` selects an existing HUD recipient."""
    if member not in MEMBERS or not isinstance(prompt, str) or not prompt.strip():
        raise WorkflowError('无效的后台成员或空任务')
    if not math.isfinite(timeout) or timeout <= 0 or not Path(directory).is_dir():
        raise WorkflowError('需要现有工作目录和正数超时')
    config = member_config or {}
    transport = config.get('transport', 'hud' if member == 'antigravity' else 'cli')
    if transport == 'hud' and member in MEMBERS:
        began = time.monotonic()
        try:
            return _hud_call(member, prompt, directory, timeout, session, config)
        except DeliveryUncertain:
            raise
        except WorkflowError:
            if not config.get('fallback_cli') or member == 'antigravity':
                raise
            remaining = timeout - (time.monotonic() - began)
            if remaining <= 0:
                raise WorkflowError('调用超时') from None
            cli_session = session if (session and _valid_session(member, session)) else None
            return _cli(member, prompt, directory, remaining, cli_session, config)
    if transport != 'cli' or member == 'antigravity':
        raise WorkflowError(f'{member} 不支持此传输方式')
    if session is not None and not _valid_session(member, session):
        raise WorkflowError(f'{member} 需要完整原生会话编号')
    return _cli(member, prompt, directory, timeout, session, config)
