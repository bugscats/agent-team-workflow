import sys as _sys
from pathlib import Path as _Path
_SCRIPTS_DIR = str(_Path(__file__).resolve().parent.parent / 'scripts')
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import team_clients as c
import team_desktop as desktop


SESSION = '9035a297-769f-4313-b30a-1806455dbf79'
OTHER = '608148f2-f908-4b1e-8df0-8e230933d2f2'


class DesktopQueueTests(unittest.TestCase):
    def test_only_final_reply_to_unique_matching_turn_is_accepted(self):
        u = dict(type="userMessage", content=[dict(type="text", text="本次任务 123")])
        a = dict(type="agentMessage", phase="final_answer", text="该轮终答")
        t = dict(id="the-turn", items=[u, a], status="completed")
        h = desktop.signature("本次任务 123")
        self.assertIsNone(desktop.reply_in(t, desktop.signature("另一个任务")))
        self.assertIsNone(desktop.reply_in(dict(t, status="inProgress"), h))
        self.assertEqual(desktop.reply_in(t, h)["text"], "该轮终答")
        for items in ([u, u, a], [u, dict(a, phase="commentary")], [u, a, a]):
            with self.assertRaises(c.DeliveryUncertain):
                desktop.reply_in(dict(t, items=items), h)

    def test_lost_enqueue_ack_is_observed_without_sending_twice(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "attempt.desktop.json"
            with patch.object(desktop, "rpc", side_effect=RuntimeError("ack lost")) as send, \
                    patch.object(desktop, "observe", return_value={"text":"完成"}):
                for _ in range(2):
                    self.assertEqual(desktop.send_once("codex", SESSION, "核算", path, 3)["text"], "完成")
                self.assertEqual(send.call_count, 1)
                with self.assertRaises(c.DeliveryUncertain):
                    desktop.send_once("codex", OTHER, "核算", path, 3)


def stream(*events):
    return '\n'.join(json.dumps(event) for event in events)


def codex_reply(session=SESSION, completed=True):
    events = [{'type': 'thread.started', 'thread_id': session}, {'type': 'turn.started'},
              {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '已核对。'}}]
    if completed:
        events.append({'type': 'turn.completed'})
    return stream(*events)


class MemberTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def ask(self, name, **opts):
        return c.call(name, '请核对。', directory=self.directory, timeout=15, **opts)

    @patch('team_clients._run')
    def test_codex_resumes_an_external_uuid_and_preserves_read_only_policy(self, run):
        run.return_value = codex_reply()
        result = self.ask('codex', session=SESSION)
        self.assertEqual((result['session'], result['text']), (SESSION, '已核对。'))
        args = run.call_args.args[0]
        self.assertIn('resume', args)
        self.assertIn(SESSION, args)
        self.assertNotIn('--ephemeral', args)
        self.assertIn('read-only', args)
        self.assertIn('--ignore-user-config', args)
        self.assertNotIn('请核对。', args)

    @patch('team_clients._run')
    def test_codex_rejects_different_thread_and_partial_answers(self, run):
        for response in (codex_reply(OTHER), codex_reply(completed=False)):
            run.return_value = response
            with self.assertRaises(c.WorkflowError):
                self.ask('codex', session=SESSION)

    @patch('team_clients._run')
    def test_cli_resumes_exact_id_and_disables_qoder_and_claude_tools(self, run):
        for member in ('qoder', 'claude'):
            run.return_value = json.dumps({'type': 'result', 'subtype': 'success', 'result': '四项。', 'session_id': SESSION})
            self.assertEqual(self.ask(member, session=SESSION)['session'], SESSION)
            args = run.call_args.args[0]
            self.assertEqual(args[args.index('--tools')+1], '')
            self.assertEqual(args[args.index('--resume')+1], SESSION)
            self.assertIn('--strict-mcp-config', args)
            run.return_value = json.dumps({'type': 'result', 'is_error': True, 'result': 'failed', 'session_id': SESSION})
            with self.assertRaises(c.WorkflowError):
                self.ask(member)

    @patch('team_clients._run')
    def test_claude_cli_loads_default_and_custom_settings(self, run):
        run.return_value = json.dumps({'type': 'result', 'subtype': 'success', 'result': '收到。', 'session_id': SESSION})
        with TemporaryDirectory() as tmp:
            fake_app = Path(tmp)
            default_cfg = fake_app / 'claude-team' / '.claude' / 'settings.local.json'
            default_cfg.parent.mkdir(parents=True)
            default_cfg.write_text('{"env":{}}')
            with patch.object(c, 'APP_DATA', fake_app):
                self.assertEqual(self.ask('claude')['text'], '收到。')
                args = run.call_args.args[0]
                self.assertEqual(args[args.index('--settings') + 1], str(default_cfg))
            custom_cfg = fake_app / 'custom.json'
            custom_cfg.write_text('{"env":{}}')
            self.ask('claude', member_config={'settings': str(custom_cfg)})
            args = run.call_args.args[0]
            self.assertEqual(args[args.index('--settings') + 1], str(custom_cfg))
            with self.assertRaises(c.WorkflowError):
                self.ask('claude', member_config={'settings': str(fake_app / 'missing.json')})

    @patch('team_clients._cli')
    @patch('team_clients._hud_call')
    def test_hud_falls_back_to_cli_only_on_pre_delivery_failure(self, hud_call, cli):
        hud_call.side_effect = c.WorkflowError('面板会话不可达')
        cli.return_value = {'text': 'CLI兜底成功', 'session': SESSION, 'transport': 'claude-cli'}
        res = self.ask('claude', member_config={'transport': 'hud', 'target': SESSION, 'fallback_cli': True})
        self.assertEqual(res['transport'], 'claude-cli')
        cli.reset_mock()
        hud_call.side_effect = c.DeliveryUncertain('已投递未回执', 'm-123456789abc')
        with self.assertRaises(c.DeliveryUncertain):
            self.ask('claude', member_config={'transport': 'hud', 'target': SESSION, 'fallback_cli': True})
        cli.assert_not_called()

    @patch('team_clients._run')
    def test_dsh_native_identity_final_event_and_failure(self, run):
        ident = 'session-' + SESSION
        run.return_value = stream({'type': 'session', 'sessionId': ident}, {'type': 'final', 'sessionId': ident, 'reason': {'kind':'completed'}, 'text':'完成。'})
        self.assertEqual(self.ask('deepseek',session=ident)['text'], '完成。')
        args = run.call_args.args[0]
        self.assertEqual(args[args.index('--session-id')+1], ident)
        self.assertIn('read-only', args)
        run.return_value = stream({'type': 'session', 'sessionId': ident}, {'type': 'final', 'sessionId': ident, 'reason': {'kind':'error'}, 'text':'半截回答'})
        with self.assertRaises(c.WorkflowError):
            self.ask('deepseek')

    @patch('team_clients._run')
    def test_deepseek_account_overlay_only_contains_plugin_flags_and_model_selection(self, run):
        ident = 'session-' + SESSION
        def inspect(args, directory, timeout, prompt):
            patch_path = Path(args[args.index('--patch') + 1])
            entries = {row['id']: row for row in json.loads(patch_path.read_text())}
            self.assertEqual(args[0], '/usr/bin/sandbox-exec')
            self.assertIn('deny file-write*', args[2])
            self.assertEqual(entries['agent-default-model']['config'],
                             {'provider':'deepseek-account', 'model':'deepseek-flash'})
            self.assertTrue(entries['tool-web']['disabled'])
            self.assertTrue(entries['tool-bash']['disabled'])
            self.assertTrue(all(set(row) == {'id', 'disabled'} for key, row in entries.items()
                                if key != 'agent-default-model'))
            return stream({'type':'session', 'sessionId':ident},
                          {'type':'final', 'sessionId':ident, 'reason':{'kind':'completed'}, 'text':'确认。'})

        run.side_effect = inspect
        with patch.object(Path, 'is_file', return_value=True):
            self.assertEqual(self.ask('deepseek', member_config={'account_model':'deepseek-flash'})['session'], ident)

    @patch('team_clients._run')
    def test_unknown_member_or_flag_cannot_start_a_process(self, run):
        for client, session in [('workbuddy', None), ('codex', '--last'), ('qoder', '--continue')]:
            with self.assertRaises(c.WorkflowError):
                self.ask(client, session=session)
        run.assert_not_called()

    @patch('team_clients.hud')
    @patch('team_clients._send_claude')
    def test_hud_checks_recipient_type_and_actual_receipt(self, dispatch, hud):
        target = SESSION  # HUD also returns bare UUIDs for Claude.
        mid = 'm-123456789abc'
        record = Mock()
        cfg = dict(transport='hud', target=target, _record_delivery=record)
        hud.side_effect = [{'sessions':[{'client':'wrong','id':target,'reachable':True}]}]
        with self.assertRaises(c.WorkflowError):
            self.ask('claude',member_config=cfg)
        dispatch.assert_not_called()
        hud.side_effect = [{'sessions':[{'client':'claude','id':target,'reachable':True}]},
                           {'id':mid, 'to':{'sessionId':target,'client':'claude'},'state':'done','answer':'看过了。'}]
        dispatch.return_value = {'id':mid, 'state':'queued'}
        actual = self.ask('claude',member_config=cfg)
        record.assert_called_once_with(mid)
        self.assertEqual((actual['message_id'], actual['text'], actual['session']), (mid, '看过了。', target))

        ag_target = f'antigravity:{SESSION}'
        ag_record = Mock()
        hud.side_effect = [{'sessions':[{'client':'antigravity','id':ag_target,'reachable':None}]},
                           {'id':mid, 'to':{'sessionId':ag_target,'client':'antigravity'},'state':'done','answer':'由反重力规划。'}]
        with patch('team_clients._dispatch') as legacy_relay:
            ag_actual = self.ask('antigravity', member_config=dict(transport='hud', target=ag_target, _record_delivery=ag_record))
            legacy_relay.assert_not_called()
        ag_record.assert_called_once_with(mid)
        self.assertEqual((ag_actual['message_id'], ag_actual['text'], ag_actual['session']), (mid, '由反重力规划。', ag_target))

    @patch('team_clients.hud')
    @patch('team_clients._send_claude')
    def test_unconfirmed_hud_delivery_must_not_be_retried(self, dispatch, hud):
        hud.return_value = {'sessions':[{'client':'claude','id':SESSION,'reachable':True}]}
        dispatch.return_value = None
        with self.assertRaises(c.DeliveryUncertain):
            self.ask('claude',member_config={'transport':'hud','target':SESSION})
        self.assertEqual(dispatch.call_count,1)

    def test_claude_native_send_uses_original_payload_and_does_not_resend_on_ack_loss(self):
        mid = 'm-123456789abc'
        payload = dict(to=SESSION, text='保留原稿的引号 " 和换行\n以及中文。', reply_hint=False)
        cases = [
            ({'structuredContent': {'state': 'queued', 'id': mid}}, None),
            ({'content': [{'type': 'text', 'text': '{"state":"queued","id":"m-123456789abc"}'}]}, None),
            ({'structuredContent': {'state': 'refused', 'reason': '会话不可达'}}, c.WorkflowError),
            (RuntimeError('lost ack'), c.DeliveryUncertain),
            ({'isError': True, 'content': []}, c.DeliveryUncertain),
            ({'content': [None, {'type': 'text', 'text': '已排队'}, {'type': 'text',
              'text': json.dumps({'id': mid, 'state': 'queued'})}]}, None),
            ({'content': None}, c.DeliveryUncertain),
        ]
        for response, error in cases:
            with self.subTest(response=response):
                exchange = AsyncMock(side_effect=[
                    {'thread': {'id': OTHER}},
                    {'data': [{'name': 'agent-hud', 'tools': {'send_message': {}}}]},
                    response,
                ])
                @asynccontextmanager
                async def connection(*args, **kwargs):
                    yield exchange
                with patch.object(desktop, 'rpc_session', connection):
                    call = c._send_claude('codex', self.directory, payload, 3)
                    if error:
                        with self.assertRaises(error) as exc:
                            asyncio.run(call)
                        self.assertIs(type(exc.exception), error)
                    else:
                        self.assertEqual(asyncio.run(call)['id'], mid)
                self.assertEqual(exchange.await_count, 3)
                exchange.assert_awaited_with(4, 'mcpServer/tool/call', {
                    'threadId': OTHER, 'server': 'agent-hud', 'tool': 'send_message', 'arguments': payload})

    def test_claude_preflight_failure_does_not_mark_a_message_as_sent(self):
        for problem in (FileNotFoundError(), asyncio.TimeoutError(), RuntimeError('startup')):
            exchange = AsyncMock(side_effect=problem)
            @asynccontextmanager
            async def connection(*args, **kwargs):
                yield exchange
            with self.subTest(error=type(problem)), patch.object(desktop, 'rpc_session', connection):
                with self.assertRaisesRegex(c.WorkflowError, '尚未投递') as exc:
                    asyncio.run(c._send_claude('codex', self.directory, {}, 2))
                self.assertIs(type(exc.exception), c.WorkflowError)
                self.assertEqual(exchange.await_count, 1)

    def test_dispatch_collects_exact_tool_result_before_a_stalled_sender_exits(self):
        mid = 'm-123456789abc'
        payload = {'to': SESSION, 'text': '只看题面。', 'reply_hint': False}
        native_result = {'id':mid, 'state':'queued'}
        tool_event = {'type':'item.completed','item':{
            'type':'mcp_tool_call', 'server':'agent-hud', 'tool':'send_message',
            'status':'completed', 'arguments':payload,
            'result':{'content':[{'type':'text','text':json.dumps(native_result)}]}}}
        emit = 'import sys,time; print(sys.stdin.read(), flush=True); time.sleep(10)'
        actual = c._dispatch([sys.executable, '-c', emit], self.directory, 2, stream(tool_event), payload)
        self.assertEqual(actual, native_result)
        with self.assertRaises(c.DeliveryUncertain) as error:
            c._receipt(tool_event, {**payload,'to':OTHER})
        self.assertEqual(error.exception.message_id, mid)
        self.assertIsNone(c._receipt({'type':'item.completed','item':{'type':'agent_message','text':mid}}, payload))

    @patch('team_clients.hud')
    def test_recovery_only_reads_original_receipt_for_exact_target(self, hud):
        mid = 'm-123456789abc'
        receipt = {'id':mid, 'to':{'sessionId':SESSION, 'client':'claude'}, 'state':'done', 'answer':'已回执。'}
        hud.return_value = receipt
        result = c.recover_hud('claude', target=SESSION, message_id=mid, timeout=2)
        self.assertEqual(result['message_id'], mid)
        self.assertEqual(result['text'], '已回执。')
        hud.assert_called_once_with('get_message', {'id':mid})
        for target, member in [(OTHER, 'claude'), (SESSION, 'deepseek')]:
            with self.assertRaises(c.DeliveryUncertain):
                c.recover_hud(member, target=target, message_id=mid, timeout=2)
        self.assertTrue(all(args[0] == 'get_message' for args, _ in hud.call_args_list))

    def test_worker_killed_mid_call_reclaims_client_and_grandchild(self):
        pidfile = self.directory / 'client-pids'
        child = ('import os, subprocess, time, pathlib, sys\n'
                 'p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])\n'
                 'pathlib.Path(sys.argv[1]).write_text(f"{os.getpid()} {p.pid}")\n'
                 'time.sleep(20)\n')
        worker = ('import sys, team_clients\n'
                  'team_clients._run([sys.executable, "-c", sys.argv[1], sys.argv[2]], ".", 25, "")')
        rpc_worker = ('import asyncio, sys, team_clients, team_desktop\n'
                      'async def check():\n'
                      '    async with team_desktop.rpc_session(sys.executable, '
                      '["-c",sys.argv[1],sys.argv[2]], guard=team_clients.guarded_command): pass\n'
                      'asyncio.run(check())')
        for entry in (worker, rpc_worker):
            with self.subTest(entry=entry):
                pidfile.unlink(missing_ok=True)
                self.check_worker_shutdown(entry, child, pidfile)

    def check_worker_shutdown(self, worker, child, pidfile):
        env = {**os.environ, 'PYTHONPATH':str(Path(c.__file__).parent), 'PYTHONDONTWRITEBYTECODE':'1'}
        with subprocess.Popen([sys.executable, '-c', worker, child, str(pidfile)], cwd=self.directory,
                              env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                start = time.monotonic()
                while not pidfile.exists() and time.monotonic() - start < 5:
                    time.sleep(.02)
                pids = [int(n) for n in pidfile.read_text().split()]
                self.assertEqual(len(pids), 2)
                proc.kill()
                proc.wait(timeout=3)
                end = time.monotonic() + 3
                while time.monotonic() < end:
                    alive = []
                    for pid in pids:
                        try:
                            os.kill(pid, 0)
                            alive.append(pid)
                        except ProcessLookupError:
                            pass
                    if not alive:
                        break
                    time.sleep(.025)
                self.assertEqual(alive, [], 'worker exited while its model client or helper was still alive')
            finally:
                proc.kill()
                if pidfile.exists():
                    for pid in pidfile.read_text().split():
                        try:
                            os.kill(int(pid), signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_managed_client_returns_its_stdout_and_times_out_without_waiting_for_a_sleeper(self):
        args = [sys.executable, '-c', 'import sys; print(sys.stdin.read())']
        self.assertEqual(c._run(args, self.directory, 3, '本地请求').strip(), '本地请求')
        start = time.monotonic()
        with self.assertRaisesRegex(c.WorkflowError, '超时'):
            c._run([sys.executable, '-c', 'import time; time.sleep(20)'], self.directory, .15, '')
        self.assertLess(time.monotonic() - start, 3)
