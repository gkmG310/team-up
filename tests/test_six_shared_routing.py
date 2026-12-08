"""Shared-ledger endpoint routing must fail closed."""
import unittest
import copy
import json
import hashlib
import io
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from trisession.core import Service, Store
from trisession.admin_auth import AdminTokenContext, load_deployment_config
from scripts.six_host_shared_pilot import (_seal_shared_worktrees_after_stopped, assemble_test_inputs, codex_acceptor_digest, compare_codex_final_observations, enroll_bootstrap_root, extract_codex_desktop_probe, extract_codex_hook_probe, load_pinned_targets, main as bootstrap_main, make_bootstrap_policy, make_codex_final_challenge, make_coordinator_descriptor, make_dsh_client_config,
    make_dsh_bridge_material, make_endpoint_records, make_kimi_plugin_manifests, make_native_connections, make_opencode_client_config, make_policy, make_shared_publication, make_shared_signer_descriptor, make_test_plan, preflight_shared_filesystem, preflight_shared_ledger, run_bootstrap_coordinator, run_shared_coordinator, seed_or_check_shared_ledger, seed_shared_ledger, shared_targets_digest, verify_enrolled_root,
    verify_policy_transition, switch_shared_policy, make_phase_transition_records, decide_phase_recovery, recover_phase_transition, stage_phase_transition)


class SharedRoutingTests(unittest.TestCase):
    def test_opencode_first_health_requires_idle_and_registered_connection(self):
        from trisession.opencode_pilot import handle_wake
        service = Mock()
        service.store.lock.return_value = nullcontext()
        service.op_lock = nullcontext()
        service._shared_ledger_test = True
        candidate = {'verified': '0', 'session_id': 'target', 'host_version': '2.4.2',
                     'generation': '1', 'revoked_at': ''}
        service.binding.return_value = candidate
        service._opencode_matches.return_value = True
        endpoint = {'endpointId': 'opencode'}
        service._load_coordinator_mcp_tool.return_value = (Mock(endpoint=endpoint), None, None, None)
        service._mcp_binding.return_value = candidate
        req = {'op': 'opencode_health', 'session_id': 'target', 'host_version': '2.4.2',
               'connection_id': 'connection', 'connection_proof': 'proof', 'running': False}
        with patch('trisession.opencode_pilot.ApprovalQueue.connection') as connection:
            for changed in ({'running': True}, {'session_id': 'other'}, {'host_version': 'old'}):
                self.assertFalse(handle_wake(service, {**req, **changed}, object())['ok'])
            connection.assert_not_called()
            service._verify_shared_live_binding.assert_not_called()
            self.assertTrue(handle_wake(service, req, object())['ok'])
            self.assertEqual(connection.call_count, 2)
            service._verify_shared_live_binding.assert_called_once_with(
                'opencode', endpoint, method='protected-opencode-health-callback')

    def test_phase_command_requires_high_identity_and_dispatches_only_explicit_action(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'TeamUpR9SixTest-01234567'
            config = root / 'private'
            config.mkdir(parents=True)
            desktop = 'S-1-5-21-1000-1000-1000-1001'
            shared = {'deployment_id': 'DEP-SIX-TEST-01234567', 'protected_config_root': str(config),
                      'approval_client_sid': desktop, 'service_sid': 'S-1-5-21-1000-1000-1000-1002'}
            (config / 'deployment.shared.input.json').write_text(json.dumps(shared), encoding='utf-8')
            (config / 'deployment.json').write_text('{}', encoding='utf-8')
            caller = SimpleNamespace(identity_complete=True, source='windows_process_token', user_sid=desktop,
                                     integrity_level='High', elevated=True, is_admin=True,
                                     admin_group_enabled=True, admin_group_deny_only=False, ui_access=False)
            with patch('scripts.six_host_shared_pilot._PROGRAM_DATA', Path(directory)), \
                 patch('trisession.admin_auth.get_current_windows_token_identity', return_value=caller), \
                 patch('scripts.six_host_shared_pilot._read_initial_phase_input', side_effect=lambda p: p.read_bytes()), \
                 patch('scripts.six_host_shared_pilot._read_protected_phase_file', side_effect=lambda p, sid: p.read_bytes()), \
                 patch('scripts.six_host_shared_pilot.stage_phase_transition') as stage, \
                 patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(bootstrap_main(['stage-transition', '--config-dir', str(config)]), 0)
                stage.assert_called_once()
                caller.integrity_level = 'Medium'
                with self.assertRaises(PermissionError):
                    bootstrap_main(['stage-transition', '--config-dir', str(config)])
                self.assertEqual(stage.call_count, 1)

    def test_stage_phase_is_idempotent_and_can_restage_after_bootstrap_recovery(self):
        from contextlib import contextmanager
        desktop = 'S-1-5-21-1000-1000-1000-1001'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shared = {'deployment_id': 'DEP-SIX-TEST-01234567', 'ledger_instance_id': 'LEDGER-SIX-TEST-01234567',
                      'shared_ledger_test': True, 'approval_client_sid': desktop,
                      'service_sid': 'S-1-5-21-1000-1000-1000-1002',
                      'acceptor_client_sid': 'S-1-5-21-1000-1000-1000-1003',
                      'protected_config_root': str(root), 'dsh_windows_session_id': 2}
            bootstrap = make_bootstrap_policy(shared, elevated_desktop_sid=desktop)
            (root / 'deployment.json').write_text(json.dumps(bootstrap), encoding='utf-8')
            source = root / 'deployment.shared.input.json'
            source.write_text(json.dumps(shared), encoding='utf-8')
            @contextmanager
            def lock(*args, **kwargs): yield
            with patch('trisession.lifecycle.transition_lifecycle', side_effect=lock), \
                 patch('trisession.lifecycle.verify_protected_path', return_value=True), \
                 patch('trisession.admin_auth._path_access_is_protected', return_value=True), \
                 patch('scripts.six_host_shared_pilot.verify_enrolled_root', return_value={'generation': 1}), \
                 patch('scripts.six_host_shared_pilot._read_protected_phase_file', side_effect=lambda p, sid: p.read_bytes()), \
                 patch('scripts.six_host_shared_pilot._verify_protected_phase_file'), \
                 patch('scripts.six_host_shared_pilot._write_protected_phase_temp', side_effect=lambda p, data, sid: p.write_bytes(data)):
                with patch('scripts.six_host_shared_pilot._write_protected_phase_temp', side_effect=OSError('synthetic creation failure')):
                    with self.assertRaises(OSError):
                        stage_phase_transition(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, shared_input=source)
                self.assertFalse(any(item.name.endswith('.tmp') for item in root.iterdir()))
                for _ in range(2):
                    stage_phase_transition(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, shared_input=source)
                prep = root / 'phase-transition.preparing.staged.json'
                self.assertEqual(json.loads(prep.read_text())['state'], 'preparing')
                prep.unlink()
                stage_phase_transition(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, shared_input=source)
                self.assertTrue(prep.exists())
                prep.write_text('modified', encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'differs'):
                    stage_phase_transition(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, shared_input=source)

    def test_transition_records_bind_actual_bootstrap_and_shared_bytes(self):
        desktop = 'S-1-5-21-1000-1000-1000-1001'
        shared = {'deployment_id': 'DEP-SIX-TEST-01234567', 'ledger_instance_id': 'LEDGER-SIX-TEST-01234567',
                  'shared_ledger_test': True, 'approval_client_sid': desktop,
                  'service_sid': 'S-1-5-21-1000-1000-1000-1002',
                  'acceptor_client_sid': 'S-1-5-21-1000-1000-1000-1003'}
        bootstrap = make_bootstrap_policy(shared, elevated_desktop_sid=desktop)
        before = json.dumps(bootstrap, indent=2).encode()
        after = json.dumps(shared, indent=2).encode()
        preparing, committed = make_phase_transition_records(before, after, elevated_desktop_sid=desktop)
        self.assertEqual(preparing['state'], 'preparing')
        self.assertEqual(committed['state'], 'committed')
        self.assertEqual(preparing['bootstrap_sha256'], hashlib.sha256(before).hexdigest())
        self.assertEqual(committed['shared_sha256'], hashlib.sha256(after).hexdigest())
        self.assertEqual({k: v for k, v in preparing.items() if k != 'state'},
                         {k: v for k, v in committed.items() if k != 'state'})
        identity = {'deployment_id': shared['deployment_id'], 'ledger_instance_id': shared['ledger_instance_id'],
                    'root_generation': 1}
        self.assertEqual(decide_phase_recovery(preparing, before, **identity), 'bootstrap_unchanged')
        self.assertEqual(decide_phase_recovery(preparing, after, **identity), 'shared_written')
        for bad in (b'unrelated', before + b' '):
            with self.assertRaisesRegex(ValueError, 'phase_transition_corrupted'):
                decide_phase_recovery(preparing, bad, **identity)
        for bad in ({**preparing, 'state': 'committed'}, {**preparing, 'ledger_instance_id': 'other'},
                    {**preparing, 'bootstrap_sha256': preparing['shared_sha256']}):
            with self.assertRaisesRegex(ValueError, 'phase_transition_corrupted'):
                decide_phase_recovery(bad, before, **identity)
        with self.assertRaisesRegex(ValueError, 'phase_transition_corrupted'):
            decide_phase_recovery(preparing, after, **{**identity, 'root_generation': 2})
        with self.assertRaises(ValueError):
            make_phase_transition_records(before, after.replace(b'01234567', b'fedcba98'),
                                          elevated_desktop_sid=desktop)
        with self.assertRaises(ValueError):
            make_phase_transition_records(b'{"x":1,"x":2}', after, elevated_desktop_sid=desktop)

    def test_bootstrap_waiting_at_lock_rejects_switched_configuration(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import contextmanager
        from trisession.cli import _shared_lifecycle_for_args
        args = SimpleNamespace(source='real', command='coordinator-serve', config_dir=str(Path.cwd()))
        bootstrap = {'deployment_id': 'DEP-SIX-TEST-01234567', 'shared_ledger_test': False}
        shared = {**bootstrap, 'shared_ledger_test': True}
        current = [bootstrap]
        waiting, release = threading.Event(), threading.Event()
        @contextmanager
        def delayed_lock(_dep, _config):
            waiting.set()
            if not release.wait(5):
                raise TimeoutError('test release missing')
            yield
        def start():
            with _shared_lifecycle_for_args(args, bootstrap, 'a' * 64):
                return 'incorrectly started'
        with patch('trisession.admin_auth.load_deployment_config', side_effect=lambda _: (current[0], '')), \
             patch('trisession.lifecycle.coordinator_lifecycle', side_effect=delayed_lock), \
             patch('trisession.lifecycle.authorize_coordinator_phase') as authorize, \
             ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(start)
            try:
                self.assertTrue(waiting.wait(5))
                current[0] = shared
            finally:
                release.set()
            with self.assertRaises(PermissionError):
                future.result(timeout=5)
            authorize.assert_not_called()

    def test_phase_switch_and_explicit_recovery_at_replace_boundaries(self):
        from contextlib import contextmanager
        from trisession.lifecycle import LifecycleLockRetained, verify_transition_state as actual_verify_transition
        desktop = 'S-1-5-21-1000-1000-1000-1001'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shared = {'deployment_id': 'DEP-SIX-TEST-01234567', 'ledger_instance_id': 'LEDGER-SIX-TEST-01234567',
                      'shared_ledger_test': True, 'approval_client_sid': desktop,
                      'service_sid': 'S-1-5-21-1000-1000-1000-1002',
                      'acceptor_client_sid': 'S-1-5-21-1000-1000-1000-1003',
                      'protected_config_root': str(root), 'dsh_windows_session_id': 2,
                      'coordinator_pipe': r"\\.\pipe\test-phase"}
            bootstrap = make_bootstrap_policy(shared, elevated_desktop_sid=desktop)
            before, after = json.dumps(bootstrap).encode(), json.dumps(shared).encode()
            preparing, committed = make_phase_transition_records(before, after, elevated_desktop_sid=desktop)
            active = root / 'deployment.json'
            staged = root / 'deployment.shared.staged.json'
            marker = root / 'phase-transition.json'
            prep = root / 'phase-transition.preparing.staged.json'
            commit = root / 'phase-transition.committed.staged.json'
            (root / 'deployment.bootstrap.recovery.json').write_bytes(before)
            (root / 'deployment.shared.recovery.json').write_bytes(after)
            (root / 'deployment.shared.input.json').write_bytes(after)
            def reset():
                active.write_bytes(before); staged.write_bytes(after)
                prep.write_text(json.dumps(preparing, sort_keys=True, separators=(',', ':'), ensure_ascii=True), encoding='utf-8')
                commit.write_text(json.dumps(committed, sort_keys=True, separators=(',', ':'), ensure_ascii=True), encoding='utf-8')
                marker.unlink(missing_ok=True)
            @contextmanager
            def lock(*args, **kwargs): yield
            class Sentinel:
                def __init__(self, *args, **kwargs):
                    self._thread = None; self._initial_handle = None; self._stop_event = None
                def start(self):
                    self._thread = SimpleNamespace(is_alive=lambda: True)
                    self._initial_handle = 1; self._stop_event = 1
                def stop(self):
                    self._thread = None; self._initial_handle = None; self._stop_event = None
            real_replace = os.replace
            with patch('trisession.lifecycle.transition_lifecycle', side_effect=lock), \
                 patch('trisession.lifecycle.verify_transition_state'), \
                 patch('trisession.lifecycle.verify_phase_parent_acl'), \
                 patch('trisession.admin_auth.AdminPipeServer', Sentinel), \
                 patch('trisession.admin_auth.load_deployment_config', side_effect=lambda p: ({**shared, 'shared_ledger_test': p == staged}, '')), \
                 patch('scripts.six_host_shared_pilot._read_protected_phase_file', side_effect=lambda p, sid: p.read_bytes()), \
                 patch('scripts.six_host_shared_pilot._verify_protected_phase_file'), \
                 patch('scripts.six_host_shared_pilot._write_protected_phase_temp', side_effect=lambda p, data, sid: p.write_bytes(data)), \
                 patch('scripts.six_host_shared_pilot.verify_enrolled_root', return_value={'generation': 1}):
                reset()
                switch_shared_policy(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, staged_path=staged)
                self.assertEqual(active.read_bytes(), after)
                self.assertEqual(json.loads(marker.read_text()), committed)
                for boundary in (1, 2):
                    reset()
                    calls = [0]
                    def interrupt(src, dst):
                        calls[0] += 1
                        real_replace(src, dst)
                        if calls[0] == boundary: raise OSError('lost response after replace')
                    with patch('scripts.six_host_shared_pilot.os.replace', side_effect=interrupt):
                        with self.assertRaises(LifecycleLockRetained):
                            switch_shared_policy(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, staged_path=staged)
                    self.assertEqual(json.loads(marker.read_text()), preparing)
                    outcome = recover_phase_transition(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root)
                    self.assertEqual(outcome, 'bootstrap_unchanged' if boundary == 1 else 'shared_written')
                    self.assertEqual(marker.exists(), boundary == 2)
                    if boundary == 2: self.assertEqual(json.loads(marker.read_text()), committed)
                    else:
                        stage_phase_transition(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root,
                                               shared_input=root / 'deployment.shared.input.json')
                        switch_shared_policy(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, staged_path=staged)
                        self.assertEqual(active.read_bytes(), after)
                        self.assertEqual(json.loads(marker.read_text()), committed)
                reset()
                with patch.object(Sentinel, 'start', side_effect=PermissionError('pipe occupied')):
                    with self.assertRaises(PermissionError):
                        switch_shared_policy(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, staged_path=staged)
                self.assertEqual(active.read_bytes(), before)
                self.assertFalse(marker.exists())
                reset()
                with patch('trisession.admin_auth.load_deployment_config', return_value=(None, 'bad schema')):
                    with self.assertRaisesRegex(ValueError, 'schema'):
                        switch_shared_policy(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, staged_path=staged)
                self.assertEqual(active.read_bytes(), before)
                self.assertFalse(marker.exists())
                reset()
                (root / 'deployment.shared.recovery.json').write_bytes(b'wrong')
                with self.assertRaisesRegex(ValueError, 'recovery snapshots'):
                    switch_shared_policy(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, staged_path=staged)
                self.assertEqual(active.read_bytes(), before)
                self.assertFalse(marker.exists())
                (root / 'deployment.shared.recovery.json').unlink()
                with self.assertRaises(FileNotFoundError):
                    switch_shared_policy(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, staged_path=staged)
                self.assertEqual(active.read_bytes(), before)
                self.assertFalse(marker.exists())
                (root / 'deployment.shared.recovery.json').write_bytes(after)
                with patch('scripts.six_host_shared_pilot._read_protected_phase_file', side_effect=PermissionError('ACL')):
                    with self.assertRaises(PermissionError):
                        switch_shared_policy(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root, staged_path=staged)
                self.assertEqual(active.read_bytes(), before)
                self.assertFalse(marker.exists())
                reset()
                child_code = r'''
import json, os, sys, time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from trisession.lifecycle import _exclusive_lock_handle
from scripts.six_host_shared_pilot import switch_shared_policy
root=Path(sys.argv[1]); desktop=sys.argv[2]
active=root/'deployment.json'; staged=root/'deployment.shared.staged.json'
bootstrap=json.loads(active.read_text(encoding='utf-8')); shared=json.loads(staged.read_text(encoding='utf-8'))
@contextmanager
def lock(*a,**k):
    with _exclusive_lock_handle(root/'test.lifecycle.lock'): yield
class Sentinel:
    def __init__(self,*a,**k): self._thread=None; self._initial_handle=None; self._stop_event=None
    def start(self): self._thread=SimpleNamespace(is_alive=lambda: True); self._initial_handle=1; self._stop_event=1
    def stop(self): self._thread=None; self._initial_handle=None; self._stop_event=None
real_replace=os.replace; calls=[0]
def barrier(src,dst):
    calls[0]+=1; real_replace(src,dst)
    if calls[0]==2:
        print('POLICY_REPLACED',flush=True); time.sleep(60)
with patch('trisession.lifecycle.transition_lifecycle',side_effect=lock), \
     patch('trisession.lifecycle.verify_transition_state'), \
     patch('trisession.admin_auth.AdminPipeServer',Sentinel), \
     patch('trisession.admin_auth.load_deployment_config',side_effect=lambda p: ({**shared,'shared_ledger_test':p==staged},'')), \
     patch('scripts.six_host_shared_pilot._read_protected_phase_file',side_effect=lambda p,sid:p.read_bytes()), \
     patch('scripts.six_host_shared_pilot.verify_enrolled_root',return_value={'generation':1}), \
     patch('scripts.six_host_shared_pilot.os.replace',side_effect=barrier):
    switch_shared_policy(bootstrap,shared,elevated_desktop_sid=desktop,config_dir=root,staged_path=staged)
'''
                from concurrent.futures import ThreadPoolExecutor
                from trisession.lifecycle import _exclusive_lock_handle
                child = subprocess.Popen([sys.executable, '-B', '-c', child_code, str(root), desktop],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
                try:
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        try:
                            line = pool.submit(child.stdout.readline).result(timeout=10)
                        except TimeoutError:
                            child.kill()
                            raise
                    if not line:
                        self.fail('phase crash fixture failed: ' + child.stderr.read())
                    self.assertEqual(line.strip(), 'POLICY_REPLACED')
                    with self.assertRaises(OSError):
                        with _exclusive_lock_handle(root / 'test.lifecycle.lock'): pass
                    child.kill()
                    child.wait(timeout=5)
                    with _exclusive_lock_handle(root / 'test.lifecycle.lock'): pass
                    self.assertEqual(active.read_bytes(), after)
                    self.assertEqual(json.loads(marker.read_text()), preparing)
                    with patch('trisession.lifecycle.verify_protected_path', return_value=True), \
                         patch('trisession.admin_auth._path_access_is_protected', return_value=True):
                        for policy, phase, sha in ((bootstrap, 'bootstrap', preparing['bootstrap_sha256']),
                                                   (shared, 'shared', preparing['shared_sha256'])):
                            with self.assertRaises(PermissionError):
                                actual_verify_transition(policy, root, expected_phase=phase, expected_config_sha256=sha)
                    outcome = recover_phase_transition(bootstrap, shared, elevated_desktop_sid=desktop, config_dir=root)
                    self.assertEqual(outcome, 'shared_written')
                    self.assertEqual(json.loads(marker.read_text()), committed)
                finally:
                    if child.poll() is None:
                        child.kill(); child.wait(timeout=5)
                    child.stdout.close(); child.stderr.close()

    def test_shared_preflight_runs_before_service_construction(self):
        from trisession.cli import App
        pipe = r"\\.\pipe\test-shared"
        args = SimpleNamespace(command="coordinator-serve", source="real", mode="native", state_dir=str(Path.cwd()),
                               config_dir=str(Path.cwd()), pipe_name=pipe, coordinator_pipe="", grant_file="",
                               allow_client_sid=[], control_role="")
        dep = {"deployment_id": "DEP-SIX-TEST-01234567", "coordinator_pipe": pipe,
               "allowed_mcp_client_sids": [], "shared_ledger_test": True}
        with patch("trisession.cli.build_registry"), patch("trisession.admin_auth.load_deployment_config", return_value=(dep, "")), \
             patch("scripts.six_host_shared_pilot.verify_enrolled_root"), \
             patch("scripts.six_host_shared_pilot.preflight_shared_filesystem", side_effect=ValueError("tampered")), \
             patch("trisession.cli.Service") as service:
            with self.assertRaises(Exception) as denied:
                App(args, _locked_shared_deployment=dep)
        self.assertEqual(getattr(denied.exception, "code", ""), "shared_preflight_unverified")
        service.assert_not_called()
        with patch("trisession.cli.build_registry"), patch("trisession.admin_auth.load_deployment_config", return_value=(dep, "")), \
             patch("scripts.six_host_shared_pilot.verify_enrolled_root", side_effect=ValueError("missing root")), \
             patch("scripts.six_host_shared_pilot.preflight_shared_filesystem") as preflight, \
             patch("trisession.cli.Service") as service:
            with self.assertRaises(Exception) as denied:
                App(args, _locked_shared_deployment=dep)
        self.assertEqual(getattr(denied.exception, "code", ""), "shared_preflight_unverified")
        preflight.assert_not_called()
        service.assert_not_called()

    def test_shared_cli_lifecycle_guards_app_and_policy_switch(self):
        from contextlib import contextmanager
        from trisession.cli import App, _shared_lifecycle_for_args
        pipe = r"\\.\pipe\test-shared"
        args = SimpleNamespace(command="coordinator-serve", source="real", mode="native", state_dir=str(Path.cwd()),
                               config_dir=str(Path.cwd()), pipe_name=pipe, coordinator_pipe="", grant_file="",
                               allow_client_sid=[], control_role="")
        dep = {"deployment_id": "DEP-SIX-TEST-01234567", "coordinator_pipe": pipe,
               "allowed_mcp_client_sids": [], "shared_ledger_test": True}
        order = []
        @contextmanager
        def hold(_dep, _config):
            order.append("acquire")
            try:
                yield
            finally:
                order.append("release")
        with patch("trisession.cli.build_registry"), patch("trisession.admin_auth.load_deployment_config", return_value=(dep, "")), \
             patch("trisession.cli.Service") as service:
            with self.assertRaises(Exception) as denied:
                App(args)
        self.assertEqual(getattr(denied.exception, "code", ""), "shared_lifecycle_unlocked")
        service.assert_not_called()
        with patch("trisession.admin_auth.load_deployment_config", return_value=(dep, "")), \
             patch("trisession.lifecycle.coordinator_lifecycle", side_effect=hold), \
             patch("trisession.lifecycle.authorize_coordinator_phase"):
            with _shared_lifecycle_for_args(args, dep, 'a' * 64) as locked:
                self.assertEqual(locked, dep)
                order.append("inside")
        self.assertEqual(order, ["acquire", "inside", "release"])
        order.clear()
        with patch("trisession.admin_auth.load_deployment_config", side_effect=[(dep, ""), ({**dep, "deployment_id": "changed"}, "")]), \
             patch("trisession.lifecycle.coordinator_lifecycle", side_effect=hold):
            with self.assertRaises(PermissionError):
                with _shared_lifecycle_for_args(args, dep, 'a' * 64):
                    self.fail("changed deployment must not enter")
        self.assertEqual(order, ["acquire", "release"])
        order.clear()
        bootstrap = {**dep, "shared_ledger_test": False}
        with patch("trisession.admin_auth.load_deployment_config", return_value=(dep, "")), \
             patch("trisession.lifecycle.coordinator_lifecycle", side_effect=hold):
            with self.assertRaises(PermissionError):
                with _shared_lifecycle_for_args(args, bootstrap, 'a' * 64):
                    self.fail("late bootstrap must not start as shared")
        self.assertEqual(order, [])

    def test_shared_writable_service_rejects_missing_lifecycle_before_store(self):
        dep = {"deployment_id": "DEP-SIX-TEST-01234567", "state_root": str(Path.cwd()),
               "service_sid": "S-1-5-21-1000-1000-1000-1001", "protected_config_owner_sids": []}
        with patch.object(Service, "_load_deployment", return_value=(dep, "")), \
             patch("trisession.admin_auth.verify_service_identity", return_value=(True, "", "")), \
             patch("trisession.admin_auth.verify_deployment_source", return_value=(True, "", "")), \
             patch("trisession.lifecycle.capture_coordinator_lifecycle", return_value=None) as capture, \
             patch("trisession.core.Store") as store:
            with self.assertRaises(Exception) as denied:
                Service(Path.cwd(), source="real", deployment_config=Path.cwd() / "deployment.json",
                        coordinator_service=True)
        self.assertEqual(getattr(denied.exception, "code", ""), "shared_lifecycle_unlocked")
        capture.assert_called_once_with(dep, require_phase=True)
        store.assert_not_called()

    def test_codex_workspace_does_not_follow_service_user_profile(self):
        from scripts.six_host_shared_pilot import _CODEX_WORKSPACE
        script = "from scripts.six_host_shared_pilot import _CODEX_WORKSPACE; print(_CODEX_WORKSPACE)"
        proc = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, encoding="utf-8",
                              env={**os.environ, "USERPROFILE": r"C:\Users\different-service-account", "PYTHONUTF8": "1"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(Path(proc.stdout.strip()), _CODEX_WORKSPACE)
        self.assertNotIn("different-service-account", proc.stdout)

    def test_shared_coordinator_seeds_before_opening_pipe_and_stops_on_seed_failure(self):
        from trisession.cli import App
        order = []
        dep = {"deployment_id": "DEP-SIX-TEST-01234567", "service_sid": "S-1-5-21-1000-1000-1000-1001", "allowed_admin_sids": ["S-1-5-18"],
               "allowed_mcp_client_sids": [], "kimiwork_manual": {}, "shared_ledger_test": True}
        service = SimpleNamespace(_load_deployment=lambda: (dep, ""), handle_coordinator_pipe_request=Mock())
        args = SimpleNamespace(source="real", pipe_name=r"\\.\pipe\test-shared")
        app = SimpleNamespace(service=service, args=args, config=Path.cwd())
        server = SimpleNamespace(_thread=SimpleNamespace(is_alive=lambda: False),
                                 start=lambda: order.append("pipe"), stop=lambda: order.append("stop"))
        with patch("trisession.admin_auth.grant_coordinator_identity_queries"), \
             patch("trisession.admin_auth.AdminPipeServer", return_value=server), \
             patch("trisession.lifecycle.register_shutdown_check", side_effect=lambda *_: order.append("shutdown-check")), \
             patch("scripts.six_host_shared_pilot.preflight_shared_ledger", side_effect=lambda *_: order.append("preflight")), \
             patch("trisession.kimiwork_coordinator.initialize_manual_runtimes", side_effect=lambda *_: order.append("runtimes")), \
             patch("scripts.six_host_shared_pilot.seed_or_check_shared_ledger", side_effect=lambda *_: order.append("seed")):
            self.assertTrue(App.cmd_coordinator_serve(app)[0]["ok"])
        self.assertEqual(order, ["preflight", "runtimes", "seed", "shutdown-check", "pipe", "stop"])
        order.clear()
        with patch("trisession.admin_auth.grant_coordinator_identity_queries"), \
             patch("trisession.admin_auth.AdminPipeServer", return_value=server), \
             patch("scripts.six_host_shared_pilot.preflight_shared_ledger", side_effect=lambda *_: order.append("preflight")), \
             patch("trisession.kimiwork_coordinator.initialize_manual_runtimes", side_effect=lambda *_: order.append("runtimes")), \
             patch("scripts.six_host_shared_pilot.seed_or_check_shared_ledger", side_effect=RuntimeError("partial")):
            with self.assertRaises(Exception) as denied:
                App.cmd_coordinator_serve(app)
        self.assertEqual(getattr(denied.exception, "code", ""), "shared_seed_unverified")
        self.assertEqual(order, ["preflight", "runtimes"])
        order.clear()
        with patch("trisession.admin_auth.grant_coordinator_identity_queries"), \
             patch("trisession.admin_auth.AdminPipeServer", return_value=server), \
             patch("scripts.six_host_shared_pilot.preflight_shared_ledger", side_effect=RuntimeError("tampered")), \
             patch("trisession.kimiwork_coordinator.initialize_manual_runtimes", side_effect=lambda *_: order.append("runtimes")):
            with self.assertRaises(Exception) as denied:
                App.cmd_coordinator_serve(app)
        self.assertEqual(getattr(denied.exception, "code", ""), "shared_preflight_unverified")
        self.assertEqual(order, [])

    def test_coordinator_serve_reads_the_protected_phase_stop_file(self):
        from trisession.cli import App

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            for shared, phase in ((False, 'bootstrap'), (True, 'shared')):
                with self.subTest(phase=phase):
                    dep = {'deployment_id': 'DEP-SIX-TEST-01234567', 'service_sid': 'S-1-5-21-1-2-3-1001',
                           'allowed_admin_sids': ['S-1-5-18'], 'allowed_mcp_client_sids': [],
                           'shared_ledger_test': shared}
                    stop = config / (phase + '.stop')
                    stop.touch()
                    service = SimpleNamespace(_load_deployment=lambda: (dep, ''), handle_coordinator_pipe_request=Mock())
                    app = SimpleNamespace(service=service, args=SimpleNamespace(source='real', pipe_name='fixture'),
                                          config=config)
                    server = Mock()
                    server._thread.is_alive.side_effect = [True, False]
                    with patch('trisession.admin_auth.AdminPipeServer', return_value=server), \
                         patch('trisession.admin_auth.grant_coordinator_identity_queries'), \
                         patch('trisession.lifecycle.register_shutdown_check'), \
                         patch('scripts.six_host_shared_pilot.preflight_shared_ledger'), \
                         patch('scripts.six_host_shared_pilot.seed_or_check_shared_ledger'), \
                         patch('trisession.admin_auth.verify_protected_path', return_value=True) as check, \
                         patch('trisession.admin_auth._path_access_is_protected', return_value=True):
                        self.assertEqual(App.cmd_coordinator_serve(app)[1], 0)
                    check.assert_called_once_with(stop, service_sid=dep['service_sid'], private=True, exact_trust=True)
                    server.stop.assert_called_once_with()
                    self.assertEqual(server._thread.is_alive.call_count, 1)

    def test_seed_creates_only_unverified_bindings_and_unconfirmed_plan(self):
        from trisession.adapters import build_registry
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "TeamUpR9SixTest-01234567"
            versions = {"codex": "0.171.0-alpha.13.2", "dsh": "0.2.2-rc.5", "kimiwork": "3.2.29.38",
                        "kimicode": "1.5.1", "opencode": "2.4.2", "antigravity": "2.35.2.0"}
            hosts = {"codex": "codex-desktop", "dsh": "dsh-desktop", "kimiwork": "kimi-work-desktop",
                     "kimicode": "kimi-code-desktop", "opencode": "opencode-desktop", "antigravity": "antigravity-desktop"}
            targets = {role: {"sessionId": role + "-session", "host": hosts[role], "account": "fixture",
                              "workspace": str(root / ("workspace-" + role)), "hostVersion": version}
                       for role, version in versions.items()}
            sha = lambda s: hashlib.sha256(s.encode()).hexdigest()
            manual = {role: {"public_key_hex": str(index) * 128, "session_sha256": sha(targets[role]["sessionId"])}
                      for index, role in enumerate(("kimiwork", "kimicode", "antigravity"), start=1)}
            with patch("scripts.six_host_shared_pilot._CODEX_SESSION_SHA", sha("codex-session")), \
                 patch("scripts.six_host_shared_pilot._DSH_SESSION_SHA", sha("dsh-session")), \
                 patch("scripts.six_host_shared_pilot._CODEX_WORKSPACE", Path(targets["codex"]["workspace"])):
                policy = make_policy(root, "01234567", service_sid="S-1-5-21-1000-1000-1000-1001",
                    signer_sid="S-1-5-21-1000-1000-1000-1002", desktop_sid="S-1-5-21-1000-1000-1000-1003",
                    desktop_session=1, codex_key="a" * 128, codex_session_digest=codex_acceptor_digest("codex-session"),
                    manual_hosts=manual, opencode_session_digest=sha("opencode-session"), targets_sha256=shared_targets_digest(targets))
                svc = Service(Path(policy["state_root"]), build_registry(root, mode="synthetic"), source="synthetic")
                # Only the OS-token boundary is simulated; SQL writes use the real Service APIs.
                svc.source = "real"
                svc._coordinator_service = True
                svc._shared_ledger_test = True
                svc._shared_identity = tuple(policy[k] for k in ("deployment_id", "ledger_instance_id", "service_sid", "acceptor_client_sid"))
                svc._shared_targets_sha256 = policy["shared_targets_sha256"]
                svc._manual_runtimes = {role: object() for role in manual}
                svc._load_deployment = Mock(return_value=(policy, ""))
                svc._approval_deployment_matches = Mock(return_value=True)
                svc.adapters.probe = Mock(side_effect=AssertionError("seed must not probe a host"))
                svc.adapters.deliver = Mock(side_effect=AssertionError("seed must not deliver"))
                private = Path(policy["protected_config_root"])
                private.mkdir(parents=True)
                target_file = private / "six-targets.json"
                target_file.write_text(json.dumps(targets), encoding="utf-8")
                with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                    real_ledger_fixture = Store(Path(policy["state_root"]), source="real")
                    before_ledger = hashlib.sha256(real_ledger_fixture.db_path.read_bytes()).hexdigest()
                    self.assertEqual(preflight_shared_filesystem(policy, private)["state"], "fresh")
                    self.assertEqual(hashlib.sha256(real_ledger_fixture.db_path.read_bytes()).hexdigest(), before_ledger)
                    svc._manual_runtimes = {}
                    self.assertEqual(preflight_shared_ledger(svc, policy, private)["state"], "fresh")
                    for field in ("workspace", "account"):
                        altered = copy.deepcopy(targets)
                        altered["dsh"][field] += "-changed"
                        target_file.write_text(json.dumps(altered), encoding="utf-8")
                        with self.subTest(field=field), self.assertRaisesRegex(ValueError, "metadata digest"):
                            preflight_shared_ledger(svc, policy, private)
                        with self.assertRaisesRegex(ValueError, "metadata digest"):
                            preflight_shared_filesystem(policy, private)
                        self.assertEqual(hashlib.sha256(real_ledger_fixture.db_path.read_bytes()).hexdigest(), before_ledger)
                    target_file.write_text(json.dumps(targets), encoding="utf-8")
                    for table, columns, values in (("branches", "task_id,role", ("orphan", "dsh")),
                                                   ("attempts", "task_id,role,attempt_no", ("orphan", "dsh", "1")),
                                                   ("receipts", "receipt_id", ("orphan",)),
                                                   ("messages", "msg_id", ("orphan",))):
                        with closing(sqlite3.connect(real_ledger_fixture.db_path)) as db:
                            db.execute(f"INSERT INTO {table}({columns}) VALUES ({','.join('?' for _ in values)})", values)
                            db.commit()
                        orphan_hash = hashlib.sha256(real_ledger_fixture.db_path.read_bytes()).hexdigest()
                        with self.subTest(orphan=table), self.assertRaisesRegex(RuntimeError, "orphan"):
                            preflight_shared_filesystem(policy, private)
                        self.assertEqual(hashlib.sha256(real_ledger_fixture.db_path.read_bytes()).hexdigest(), orphan_hash)
                        with closing(sqlite3.connect(real_ledger_fixture.db_path)) as db:
                            db.execute(f"DELETE FROM {table}")
                            db.commit()
                    with closing(sqlite3.connect(real_ledger_fixture.db_path)) as db:
                        db.execute("INSERT INTO bindings(role) VALUES ('codex')")
                        db.commit()
                    partial_hash = hashlib.sha256(real_ledger_fixture.db_path.read_bytes()).hexdigest()
                    with self.assertRaisesRegex(RuntimeError, "partial"):
                        preflight_shared_filesystem(policy, private)
                    self.assertEqual(hashlib.sha256(real_ledger_fixture.db_path.read_bytes()).hexdigest(), partial_hash)
                    svc._manual_runtimes = {role: object() for role in manual}
                wrong = {**targets, "dsh": {**targets["dsh"], "sessionId": "wrong-session"}}
                with self.assertRaises(ValueError):
                    seed_shared_ledger(svc, policy, wrong)
                self.assertEqual(svc.store.rows("bindings"), [])
                self.assertEqual(svc.store.rows("tasks"), [])
                for field in ("kimiwork_manual", "opencode_pilot", "attempt_worktree", "trusted_issuers"):
                    changed = copy.deepcopy(policy)
                    if field == "kimiwork_manual":
                        changed[field]["session_sha256"] = "0" * 64
                    elif field == "opencode_pilot":
                        changed[field]["session_sha256"] = "0" * 64
                    elif field == "attempt_worktree":
                        changed[field]["worktree_parent"] += "-other"
                    else:
                        changed[field]["shared-setup"]["key_material"] = "other"
                    with self.subTest(field=field), self.assertRaises(PermissionError):
                        seed_shared_ledger(svc, changed, targets)
                    self.assertEqual(svc.store.rows("bindings"), [])
                    self.assertFalse(svc._shared_setup_active)
                from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
                import threading
                entered, release, rival_started = threading.Event(), threading.Event(), threading.Event()
                original_seed_bind = svc.bind
                def gated_bind(**kwargs):
                    if kwargs["role"] == "codex":
                        entered.set()
                        if not release.wait(5):
                            raise RuntimeError("seed test barrier timed out")
                    return original_seed_bind(**kwargs)
                def concurrent_bind():
                    rival_started.set()
                    try:
                        original_seed_bind(role="intruder", harness="intruder", host="fixture", session_id="other",
                                           account="fixture", workspace=str(root), host_version="fixture")
                    except Exception as error:
                        return getattr(error, "code", type(error).__name__)
                    return "unexpected_success"
                svc.bind = gated_bind
                with ThreadPoolExecutor(max_workers=2) as pool:
                    future = pool.submit(seed_shared_ledger, svc, policy, targets)
                    self.assertTrue(entered.wait(5))
                    rival = pool.submit(concurrent_bind)
                    try:
                        self.assertTrue(rival_started.wait(5))
                        with self.assertRaises(FutureTimeout):
                            rival.result(timeout=.2)
                    finally:
                        release.set()
                    seeded = future.result(timeout=10)
                    self.assertNotEqual(rival.result(timeout=10), "unexpected_success")
                svc.bind = original_seed_bind
                self.assertFalse(seeded["liveCallbackVerified"])
                self.assertFalse(seeded["planConfirmed"])
                self.assertEqual(seeded["dispatchCount"], 0)
                self.assertEqual({row["role"] for row in svc.store.rows("bindings")}, set(versions))
                self.assertTrue(all(row["verified"] == "0" for row in svc.store.rows("bindings")))
                self.assertFalse(svc._plan_confirmed(seeded["taskId"]))
                self.assertEqual(len(svc.store.rows("attempts")), 0)
                with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                    restarted = seed_or_check_shared_ledger(svc, policy, private)
                    self.assertEqual(restarted["state"], "existing")
                    self.assertFalse(restarted["liveCallbackVerified"])
                    changed_targets = copy.deepcopy(targets)
                    changed_targets["dsh"]["workspace"] += "-other"
                    target_file.write_text(json.dumps(changed_targets), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "metadata digest"):
                        seed_or_check_shared_ledger(svc, policy, private)
                    target_file.write_text(json.dumps(targets), encoding="utf-8")
                from trisession.admin_auth import sign_operation_grant
                for active, action, human in ((False, "bind", "登记/变更绑定"),
                                              (True, "dispatch", "派发"),
                                              (True, "confirm_plan", "确认执行计划"),
                                              (True, "revoke_binding", "撤销绑定")):
                    svc._shared_setup_active = active
                    svc.set_operation_grant(sign_operation_grant(secret=policy["trusted_issuers"]["shared-setup"]["key_material"],
                        issuer_id="shared-setup", role="codex", action=action, ledger_id=policy["ledger_instance_id"],
                        deployment_id=policy["deployment_id"], control_generation=1,
                        binding_generation=svc.binding("codex")["generation"], task_id=seeded["taskId"] if action in ("dispatch", "confirm_plan") else ""))
                    with self.subTest(action=action, active=active), self.assertRaisesRegex(Exception, "初始化签发者"):
                        svc._verify_controller_operation_grant(None, "codex", 1, human,
                            task_id=seeded["taskId"] if action in ("dispatch", "confirm_plan") else "")
                svc._shared_setup_active = False
                svc.set_operation_grant(None)
                target = targets['dsh']
                endpoint = {'endpointId': 'dsh', 'hostType': 'dsh', 'sessionKey': 'dsh',
                            'sessionId': target['sessionId'], 'host': target['host'],
                            'account': target['account'], 'workspace': target['workspace']}
                old_generation = svc.binding('dsh')['generation']
                with self.assertRaises(Exception):
                    svc._verify_shared_live_binding('dsh', {**endpoint, 'sessionId': 'wrong'},
                                                    method='tls13-pinned-dsh-health')
                self.assertEqual(svc.binding('dsh')['verified'], '0')
                live = svc._verify_shared_live_binding('dsh', endpoint, method='tls13-pinned-dsh-health')
                self.assertEqual(live['state'], 'binding_verified')
                self.assertEqual(live['hostCompletion'], 'not_verified')
                self.assertEqual(svc.binding('dsh')['verified'], '1')
                self.assertEqual(svc.binding('dsh')['generation'], old_generation)
                from trisession.kimiwork_coordinator import KimiWorkCoordinator
                from contextlib import nullcontext
                import time
                target_kw = targets['kimiwork']
                ep_kw = {'endpointId': 'kimiwork', 'hostType': 'kimiwork', 'sessionKey': 'kimiwork',
                         'sessionId': target_kw['sessionId'], 'host': target_kw['host'],
                         'account': target_kw['account'], 'workspace': target_kw['workspace']}
                issued = svc._execute_shared_pilot_step({'op': 'shared_pilot_step', 'step_id': 'challenge-kw',
                    'task_id': seeded['taskId'], 'action': 'issue_binding_challenge',
                    'payload': {'role': 'kimiwork'}}, policy)
                self.assertTrue(issued['ok'], issued)
                nonce = issued['result']['challenge']
                runtime = object.__new__(KimiWorkCoordinator)
                runtime.service, runtime.endpoint_id, runtime.shared_ledger = svc, 'kimiwork', True
                runtime.desktop_sid, runtime.desktop_session = 'sid', 1
                runtime.config = {'session_sha256': hashlib.sha256(target_kw['sessionId'].encode()).hexdigest(),
                                  'public_key_hex': 'fixture'}
                runtime._sign = Mock(return_value='synthetic-signature')
                req = {'op': 'kimiwork_verify_binding', 'tool_name': 'trisession_list_tasks',
                       'tool_args': {'teamup_binding_challenge': nonce}, 'session_id': target_kw['sessionId'],
                       'host_call_id': 'call-real-transaction'}
                with patch('trisession.kimiwork_coordinator.require_medium_dsh'), patch(
                        'trisession.kimiwork_coordinator.verify_receipt', return_value=True), patch.object(
                        svc, '_load_coordinator_mcp_tool', return_value=(Mock(endpoint=ep_kw), None, None, None)):
                    with svc.store.connect() as db:
                        db.execute("CREATE TRIGGER reject_challenge BEFORE UPDATE ON shared_binding_challenges "
                                   "BEGIN SELECT RAISE(ABORT, 'injected'); END")
                        db.commit()
                    self.assertFalse(runtime.handle(req, object())['ok'])
                    self.assertEqual(svc.binding('kimiwork')['verified'], '0')
                    with svc.store.connect() as db:
                        self.assertEqual(db.execute('SELECT used FROM shared_binding_challenges').fetchone()[0], 0)
                        db.execute('DROP TRIGGER reject_challenge')
                        db.commit()
                    runtime._sign.reset_mock()
                    first = runtime.handle(req, object())
                    self.assertTrue(first['ok'], first)
                    self.assertEqual(svc.binding('kimiwork')['verified'], '1')
                    self.assertEqual(runtime.handle(req, object()), first)
                    self.assertEqual(runtime._sign.call_count, 1)
                    original_rows = svc.store.rows
                    def rows_after_dispatch(table, **fields):
                        if table == 'attempts' and fields.get('role') == 'kimiwork':
                            return [{'role': 'kimiwork'}]
                        return original_rows(table, **fields)
                    with patch.object(svc.store, 'rows', side_effect=rows_after_dispatch):
                        self.assertEqual(runtime.handle(req, object()), first)
                        with self.assertRaises(Exception):
                            svc._verify_shared_live_binding('kimiwork', ep_kw, method='protected-original-session-hook')
                    self.assertFalse(runtime.handle({**req, 'host_call_id': 'different'}, object())['ok'])
                    self.assertFalse(runtime.handle({**req, 'tool_args': {'teamup_binding_challenge': 'b'*64}}, object())['ok'])
                    with svc.store.connect() as db:
                        db.execute('UPDATE shared_binding_challenges SET expires_at=0')
                        db.commit()
                    self.assertFalse(runtime.handle(req, object())['ok'])
                with svc.store.connect() as db:
                    self.assertEqual(tuple(db.execute('SELECT used,call_id FROM shared_binding_challenges WHERE role=?',
                                                      ('kimiwork',)).fetchone()), (1, 'call-real-transaction'))
                task_id = seeded['taskId']
                step = {'op': 'shared_pilot_step', 'step_id': 'confirm-plan-1', 'task_id': task_id,
                        'action': 'confirm_plan', 'payload': {'expected_digest': svc._task_plan_digest(svc.task(task_id))}}
                with patch('trisession.shared_pilot_steps.finish', side_effect=PermissionError('simulated commit failure')):
                    with self.assertRaises(PermissionError):
                        svc._execute_shared_pilot_step({**step, 'step_id': 'confirm-plan-fail'}, policy)
                self.assertFalse(svc._plan_confirmed(task_id))
                desk = policy['approval_client_sid']
                svc._approval_sid = svc._medium_dsh_sid = desk
                svc._medium_dsh_session = 1
                svc._approval_desktop_mode = 'same_desktop_high'
                svc._approval_queue = Mock()
                high = AdminTokenContext(desk, True, True, 'High', 'windows_named_pipe_client_token',
                    session_id=1, identity_complete=True, admin_group_present=True,
                    admin_group_enabled=True, admin_group_deny_only=False, ui_access=False)
                self.assertEqual(svc.handle_coordinator_pipe_request(step, high)['state'], 'committed')
                self.assertTrue(svc._plan_confirmed(task_id))
                self.assertEqual(svc.handle_coordinator_pipe_request(step, high)['state'], 'committed')
                with self.assertRaisesRegex(RuntimeError, "fresh ledger"):
                    seed_shared_ledger(svc, policy, targets)
                svc.adapters.probe.assert_not_called()
                svc.adapters.deliver.assert_not_called()
                other_root = Path(directory) / "TeamUpR9SixTest-fedcba98"
                other_policy = make_policy(other_root, "fedcba98", service_sid=policy["service_sid"],
                    signer_sid=policy["acceptor_client_sid"], desktop_sid=policy["dsh_medium_client_sid"],
                    desktop_session=1, codex_key="a" * 128, codex_session_digest=codex_acceptor_digest("codex-session"),
                    manual_hosts=manual, opencode_session_digest=sha("opencode-session"), targets_sha256=shared_targets_digest(targets))
                partial = Service(Path(other_policy["state_root"]), build_registry(other_root, mode="synthetic"), source="synthetic")
                partial.source = "real"
                partial._coordinator_service = True
                partial._shared_ledger_test = True
                partial._shared_identity = tuple(other_policy[k] for k in ("deployment_id", "ledger_instance_id", "service_sid", "acceptor_client_sid"))
                partial._shared_targets_sha256 = other_policy["shared_targets_sha256"]
                partial._manual_runtimes = {role: object() for role in manual}
                partial._load_deployment = Mock(return_value=(other_policy, ""))
                partial._approval_deployment_matches = Mock(return_value=True)
                original_bind = partial.bind
                def interrupted_bind(**kwargs):
                    if kwargs["role"] == "kimiwork":
                        raise RuntimeError("injected seed interruption")
                    return original_bind(**kwargs)
                partial.bind = interrupted_bind
                with self.assertRaisesRegex(RuntimeError, "injected seed interruption"):
                    seed_shared_ledger(partial, other_policy, targets)
                self.assertEqual({row["role"] for row in partial.store.rows("bindings")}, {"codex", "dsh"})
                self.assertEqual(partial.store.rows("tasks"), [])
                with self.assertRaisesRegex(RuntimeError, "fresh ledger"):
                    seed_shared_ledger(partial, other_policy, targets)
                partial_private = Path(other_policy["protected_config_root"])
                partial_private.mkdir(parents=True)
                (partial_private / "six-targets.json").write_text(json.dumps(targets), encoding="utf-8")
                partial._manual_runtimes = {}
                with patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                     self.assertRaisesRegex(RuntimeError, "partial"):
                    preflight_shared_ledger(partial, other_policy, partial_private)

    def test_dynamic_codex_probe_reloads_exact_task_bound_pin(self):
        from scripts.codex_shared_probe import handle_request, MARKER
        shared = {"shared_ledger_test": True, "deployment_id": "DEP-SIX-TEST-01234567",
                  "ledger_instance_id": "LEDGER-SIX-TEST-01234567", "service_sid": "S-1-5-21-1000-1000-1000-1002",
                  "service_sid_mode": "token_user", "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                  "pipe_io_timeout_sec": 5}
        with patch("scripts.six_host_shared_pilot.time.time", return_value=1003), \
             patch("scripts.six_host_shared_pilot.secrets.token_hex", side_effect=["a" * 32, "b" * 32]):
            first = make_codex_final_challenge(shared, task_id="T-20261127-120000-abcdef", evidence_sha256="c" * 64, ready_at=1000)
            second = make_codex_final_challenge(shared, task_id="T-20261127-120000-abcdef", evidence_sha256="d" * 64, ready_at=1000)
            current = [first]
            call = lambda challenge: handle_request("tools/call", {"name": "r9_cdx_id", "arguments": {"challenge": challenge}}, lambda: current[0])
            self.assertEqual(call(first["challenge"]), {"content": [{"type": "text", "text": MARKER}]})
            current[0] = second
            self.assertIsNone(call(first["challenge"]))
            self.assertEqual(call(second["challenge"]), {"content": [{"type": "text", "text": MARKER}]})
            current[0] = {**second, "evidence_sha256": "0" * 64}
            self.assertIsNone(call(second["challenge"]))
            current[0] = {**second, "ready_at": 600}
            self.assertIsNone(call(second["challenge"]))
            self.assertIsNone(handle_request("tools/call", {"name": "r9_cdx_id", "arguments": {"challenge": second["challenge"], "extra": 1}}, lambda: second))
            self.assertIsNone(handle_request("tools/call", {"name": "r9_cdx_id", "arguments": {"challenge": second["challenge"]}}, lambda: (_ for _ in ()).throw(PermissionError())))

    def test_dynamic_codex_probe_stdio_uses_current_pin_and_fails_closed(self):
        from scripts.codex_shared_probe import serve
        shared = {"shared_ledger_test": True, "deployment_id": "DEP-SIX-TEST-01234567",
                  "ledger_instance_id": "LEDGER-SIX-TEST-01234567", "service_sid": "S-1-5-21-1000-1000-1000-1002",
                  "service_sid_mode": "token_user", "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                  "pipe_io_timeout_sec": 5}
        with patch("scripts.six_host_shared_pilot.time.time", return_value=1003), \
             patch("scripts.six_host_shared_pilot.secrets.token_hex", side_effect=["a" * 32, "b" * 32]):
            first = make_codex_final_challenge(shared, task_id="T-20261127-120000-abcdef", evidence_sha256="c" * 64, ready_at=1000)
            second = make_codex_final_challenge(shared, task_id="T-20261127-120000-abcdef", evidence_sha256="d" * 64, ready_at=1000)
            def request(ident, challenge):
                return {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                        "params": {"name": "r9_cdx_id", "arguments": {"challenge": challenge}}}
            inputs = [request(1, first["challenge"]), request(2, first["challenge"]), request(3, second["challenge"])]
            stdin = SimpleNamespace(buffer=io.BytesIO(("\n".join(json.dumps(x) for x in inputs) + "\n").encode()))
            stdout = io.StringIO()
            with patch("scripts.codex_shared_probe.verify_protected_path", return_value=True), \
                 patch("scripts.codex_shared_probe.protected_pin_reader", side_effect=[first, second, second]), \
                 patch("sys.stdin", stdin), patch("sys.stdout", stdout):
                serve(Path.cwd())
            packets = [json.loads(row) for row in stdout.getvalue().splitlines()]
            self.assertIn("result", packets[0])
            self.assertIn("error", packets[1])
            self.assertIn("result", packets[2])
            self.assertNotIn(first["challenge"], stdout.getvalue())
            self.assertNotIn(second["challenge"], stdout.getvalue())

    def test_dynamic_codex_pin_reader_requires_protected_matching_deployment(self):
        from scripts.codex_shared_probe import protected_pin_reader
        shared = {"shared_ledger_test": True, "deployment_id": "DEP-SIX-TEST-01234567",
                  "ledger_instance_id": "LEDGER-SIX-TEST-01234567", "service_sid": "S-1-5-21-1000-1000-1000-1002",
                  "service_sid_mode": "token_user", "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                  "pipe_io_timeout_sec": 5}
        with tempfile.TemporaryDirectory() as directory, \
             patch("scripts.six_host_shared_pilot.time.time", return_value=1003), \
             patch("scripts.six_host_shared_pilot.secrets.token_hex", side_effect=["a" * 32, "b" * 32]):
            pins = [make_codex_final_challenge(shared, task_id="T-20261127-120000-abcdef", evidence_sha256=x * 64, ready_at=1000) for x in ("c", "d")]
            path = Path(directory) / "codex-final-pin.json"
            with patch("scripts.codex_shared_probe.load_coordinator_client", return_value={"deployment_id": shared["deployment_id"], "service_sid": shared["service_sid"]}), \
                 patch("scripts.codex_shared_probe.verify_protected_path", return_value=True):
                for pin in pins:
                    path.write_text(json.dumps(pin), encoding="utf-8")
                    self.assertEqual(protected_pin_reader(path.parent), pin)
                with patch("scripts.codex_shared_probe.load_coordinator_client", return_value={"deployment_id": "DEP-SIX-TEST-ffffffff", "service_sid": shared["service_sid"]}), self.assertRaises(ValueError):
                    protected_pin_reader(path.parent)
                path.write_text('{"deployment_id":"first","deployment_id":"second"}', encoding="utf-8")
                with self.assertRaises(ValueError):
                    protected_pin_reader(path.parent)
            with patch("scripts.codex_shared_probe.load_coordinator_client", return_value=None), self.assertRaises(PermissionError):
                protected_pin_reader(path.parent)

    def test_dynamic_codex_probe_process_reloads_file_without_restart(self):
        from concurrent.futures import ThreadPoolExecutor
        import time
        shared = {"shared_ledger_test": True, "deployment_id": "DEP-SIX-TEST-01234567",
                  "ledger_instance_id": "LEDGER-SIX-TEST-01234567", "service_sid": "S-1-5-21-1000-1000-1000-1002",
                  "service_sid_mode": "token_user", "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                  "pipe_io_timeout_sec": 5}
        with tempfile.TemporaryDirectory() as directory:
            ready = time.time()
            pins = [make_codex_final_challenge(shared, task_id="T-20261127-120000-abcdef", evidence_sha256=x * 64, ready_at=ready) for x in ("c", "d")]
            path = Path(directory) / "codex-final-pin.json"
            path.write_text(json.dumps(pins[0]), encoding="utf-8")
            code = ("import sys; from pathlib import Path; import scripts.codex_shared_probe as p; "
                    "p.verify_protected_path=lambda *a,**k: True; "
                    "p.load_coordinator_client=lambda _: {'deployment_id':'DEP-SIX-TEST-01234567',"
                    "'service_sid':'S-1-5-21-1000-1000-1000-1002'}; p.serve(Path(sys.argv[1]))")
            proc = subprocess.Popen([sys.executable, "-B", "-c", code, directory], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                    env={**os.environ, "PYTHONUTF8": "1"})
            try:
                def call(ident, challenge):
                    message = {"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params":
                               {"name": "r9_cdx_id", "arguments": {"challenge": challenge}}}
                    proc.stdin.write(json.dumps(message) + "\n")
                    proc.stdin.flush()
                    pool = ThreadPoolExecutor(max_workers=1)
                    try:
                        return json.loads(pool.submit(proc.stdout.readline).result(timeout=5))
                    except TimeoutError:
                        proc.kill()
                        raise
                    finally:
                        pool.shutdown(wait=True)
                self.assertIn("result", call(1, pins[0]["challenge"]))
                path.write_text(json.dumps(pins[1]), encoding="utf-8")
                self.assertIn("error", call(2, pins[0]["challenge"]))
                self.assertIn("result", call(3, pins[1]["challenge"]))
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()
                proc.stderr.close()

    def test_codex_hook_forwarding_uses_pinned_pipe_and_only_hashes(self):
        from scripts.codex_shared_probe import forward_hook
        sid = "synthetic-codex-session"
        session_sha = hashlib.sha256(sid.encode()).hexdigest()
        shared = {"shared_ledger_test": True, "deployment_id": "DEP-SIX-TEST-01234567",
                  "ledger_instance_id": "LEDGER-SIX-TEST-01234567", "service_sid": "S-1-5-21-1000-1000-1000-1002",
                  "service_sid_mode": "token_user", "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                  "pipe_io_timeout_sec": 5}
        with patch("scripts.six_host_shared_pilot.time.time", return_value=1003), \
             patch("scripts.six_host_shared_pilot.secrets.token_hex", return_value="a" * 32), \
             patch("scripts.six_host_shared_pilot._CODEX_SESSION_SHA", session_sha):
            pin = make_codex_final_challenge(shared, task_id="T-20261127-120000-abcdef", evidence_sha256="c" * 64, ready_at=1000)
            event = {"hook_event_name": "PreToolUse", "tool_name": "mcp__r9cdxprobe__r9_cdx_id",
                     "tool_input": {"challenge": pin["challenge"]}, "session_id": sid,
                     "turn_id": "synthetic-turn", "tool_use_id": "synthetic-call", "extra": "discard-me"}
            descriptor = {"coordinator_pipe": shared["coordinator_pipe"], "pipe_io_timeout_sec": 5,
                          "service_sid": shared["service_sid"], "service_sid_mode": "token_user"}
            with patch("scripts.codex_shared_probe.verify_protected_path", return_value=True), \
                 patch("scripts.codex_shared_probe.load_coordinator_client", return_value=descriptor), \
                 patch("scripts.codex_shared_probe.protected_pin_reader", return_value=pin), \
                 patch("scripts.codex_shared_probe.call_admin_pipe", return_value={"ok": True}) as pipe:
                forward_hook(Path.cwd(), event)
                self.assertTrue(pipe.call_args.kwargs["require_server_identity"])
                self.assertEqual(pipe.call_args.kwargs["expected_server_sid"], shared["service_sid"])
                body = json.dumps(pipe.call_args.args[1])
                for raw in (sid, "synthetic-turn", "synthetic-call", "discard-me", pin["challenge"]):
                    self.assertNotIn(raw, body)
                pipe.reset_mock()
                forward_hook(Path.cwd(), {**event, "tool_name": "mcp__other__unrelated"})
                pipe.assert_not_called()
                with self.assertRaises(ValueError):
                    forward_hook(Path.cwd(), {**event, "session_id": "wrong"})
                pipe.assert_not_called()
                pipe.return_value = {"ok": False}
                with self.assertRaises(PermissionError):
                    forward_hook(Path.cwd(), event)

    def test_hook_probe_extracts_only_pinned_original_call_metadata(self):
        sid = "synthetic-codex-session"
        pin = {"session_sha256": hashlib.sha256(sid.encode()).hexdigest(), "challenge": "TEAMUP-SIX-FINAL-" + "a" * 32}
        event = {"hook_event_name": "PreToolUse", "tool_name": "mcp__r9cdxprobe__r9_cdx_id",
                 "tool_input": {"challenge": pin["challenge"]}, "session_id": sid,
                 "turn_id": "turn-fixture", "tool_use_id": "call-fixture", "other": "discarded"}
        with patch("scripts.six_host_shared_pilot._CODEX_SESSION_SHA", pin["session_sha256"]):
            result = extract_codex_hook_probe(pin, event)
            self.assertEqual(result["call_sha256"], hashlib.sha256(b"call-fixture").hexdigest())
            self.assertNotIn("session_id", result)
            self.assertNotIn("other", result)
            invalid = [{**event, "session_id": "other"}, {**event, "turn_id": ""},
                       {**event, "tool_use_id": None}, {**event, "hook_event_name": "PostToolUse"},
                       {**event, "tool_name": "mcp__other__r9_cdx_id"},
                       {**event, "tool_input": {"challenge": "old"}}]
            for bad in invalid:
                with self.subTest(event=bad), self.assertRaises(ValueError):
                    extract_codex_hook_probe(pin, bad)

    def test_desktop_probe_extracts_only_matching_successful_tool_metadata(self):
        sid = "synthetic-codex-session"
        pin = {"session_sha256": hashlib.sha256(sid.encode()).hexdigest(), "challenge": "TEAMUP-SIX-FINAL-" + "a" * 32}
        item = {"type": "mcpToolCall", "id": "call-fixture", "server": "r9cdxprobe", "tool": "r9_cdx_id",
                "arguments": {"challenge": pin["challenge"]}, "status": "completed", "error": None,
                "result": {"content": [{"type": "text", "text": "TEAMUP_CODEX_ID_PROBE_OK"}]}}
        with patch("scripts.six_host_shared_pilot._CODEX_SESSION_SHA", pin["session_sha256"]):
            result = extract_codex_desktop_probe(pin, session_id=sid, turn_id="turn-fixture", item=item)
            self.assertEqual(result["call_sha256"], hashlib.sha256(b"call-fixture").hexdigest())
            self.assertNotIn("arguments", result)
            self.assertNotIn("result", result)
            self.assertNotIn("session_id", result)
            invalid = [
                {**item, "status": "failed"}, {**item, "error": {"message": "fixture"}},
                {**item, "server": "other"}, {**item, "arguments": {"challenge": "old"}},
                {**item, "result": None}, {**item, "result": {"content": []}},
                {**item, "result": {"content": [{"type": "text", "text": "TEAMUP_CODEX_ID_PROBE_"}]}},
                {**item, "result": {**item["result"], "isError": True}},
                {**item, "result": {**item["result"], "isError": None}},
                {**item, "result": {**item["result"], "structuredContent": {"isError": True}}},
                {**item, "result": {**item["result"], "unexpected": "fixture"}},
            ]
            for bad in invalid:
                with self.subTest(item=bad), self.assertRaises(ValueError):
                    extract_codex_desktop_probe(pin, session_id=sid, turn_id="turn-fixture", item=bad)
            with self.assertRaises(ValueError):
                extract_codex_desktop_probe(pin, session_id="wrong", turn_id="turn-fixture", item=item)

    def test_codex_final_challenge_binds_current_task_and_two_observations(self):
        shared = {"shared_ledger_test": True, "deployment_id": "DEP-SIX-TEST-01234567",
                  "ledger_instance_id": "LEDGER-SIX-TEST-01234567", "service_sid": "S-1-5-21-1000-1000-1000-1002",
                  "service_sid_mode": "token_user", "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                  "pipe_io_timeout_sec": 5}
        with patch("scripts.six_host_shared_pilot.time.time", return_value=1003), \
             patch("scripts.six_host_shared_pilot.secrets.token_hex", return_value="a" * 32):
            pin = make_codex_final_challenge(shared, task_id="T-20261127-120000-abcdef",
                                             evidence_sha256="b" * 64, ready_at=1000)
            common = {"session_sha256": pin["session_sha256"], "turn_sha256": "c" * 64,
                      "call_sha256": "d" * 64, "tool_name": "mcp__r9cdxprobe__r9_cdx_id",
                      "challenge_sha256": hashlib.sha256(pin["challenge"].encode()).hexdigest(), "observed_at": 1001}
            hook = {**common, "hook_event": "PreToolUse"}
            desktop = {**common, "observed_at": 1002, "status": "completed", "error": None,
                       "result_is_error": None, "result_sha256": hashlib.sha256(b"TEAMUP_CODEX_ID_PROBE_OK").hexdigest()}
            result = compare_codex_final_observations(pin, hook, desktop)
            self.assertEqual((result["task_id"], result["evidence_sha256"]), (pin["task_id"], pin["evidence_sha256"]))
            invalid = [
                ({**pin, "task_id": "T-20261127-120000-aaaaaa"}, hook, desktop),
                ({**pin, "evidence_sha256": "0" * 64}, hook, desktop),
                ({**pin, "ledger_id": "LEDGER-CODEX-OLD"}, hook, desktop),
                (pin, {**hook, "turn_sha256": "0" * 64}, desktop),
                (pin, hook, {**desktop, "call_sha256": "0" * 64}),
                (pin, hook, {**desktop, "session_sha256": "0" * 64}),
                (pin, hook, {**desktop, "tool_name": "mcp__other__other"}),
                (pin, {**hook, "tool_name": "mcp__other__r9_cdx_id"},
                 {**desktop, "tool_name": "mcp__other__r9_cdx_id"}),
                (pin, hook, {**desktop, "status": "running"}),
                (pin, hook, {**desktop, "error": {"message": "fixture"}}),
                (pin, hook, {**desktop, "result_is_error": True}),
                (pin, hook, {**desktop, "result_sha256": "0" * 64}),
                (pin, hook, {key: value for key, value in desktop.items() if key != "result_sha256"}),
                (pin, hook, {**desktop, "observed_at": 1000}),
                (pin, {**hook, "observed_at": 999}, desktop),
                (pin, hook, {**desktop, "observed_at": True}),
                (pin, hook, {**desktop, "body": "must not be accepted"}),
            ]
            for bad_pin, bad_hook, bad_desktop in invalid:
                with self.subTest(pin=bad_pin, hook=bad_hook, desktop=bad_desktop), self.assertRaises(ValueError):
                    compare_codex_final_observations(bad_pin, bad_hook, bad_desktop)

    def test_shared_manual_runtimes_initialize_as_one_set_before_recovery(self):
        from trisession.kimiwork_coordinator import initialize_manual_runtimes
        service = SimpleNamespace(_manual_runtimes={}, recover_manual_worktrees=Mock(return_value={"ok": 1}))
        dep = {"shared_ledger_test": True}
        with patch("trisession.kimiwork_coordinator.KimiWorkCoordinator", side_effect=lambda *a, **kw: kw["endpoint_id"]):
            self.assertEqual(initialize_manual_runtimes(service, dep), {"ok": 1})
        self.assertEqual(service._manual_runtimes, {host: host for host in ("kimiwork", "kimicode", "antigravity")})
        service.recover_manual_worktrees.assert_called_once_with()
        service.recover_manual_worktrees.reset_mock()
        def fail_on_second(*args, **kwargs):
            if kwargs["endpoint_id"] == "kimicode":
                raise PermissionError("fixture")
            return kwargs["endpoint_id"]
        with patch("trisession.kimiwork_coordinator.KimiWorkCoordinator", side_effect=fail_on_second):
            with self.assertRaises(PermissionError):
                initialize_manual_runtimes(service, dep)
        self.assertEqual(service._manual_runtimes, {})
        service.recover_manual_worktrees.assert_not_called()
        service.recover_manual_worktrees.side_effect = OSError("fixture recovery failure")
        with patch("trisession.kimiwork_coordinator.KimiWorkCoordinator", side_effect=lambda *a, **kw: kw["endpoint_id"]):
            with self.assertRaises(OSError):
                initialize_manual_runtimes(service, dep)
        self.assertEqual(service._manual_runtimes, {})
        standalone = SimpleNamespace(recover_manual_worktrees=Mock(return_value={"ok": 1}))
        with patch("trisession.kimiwork_coordinator.KimiWorkCoordinator", return_value="single"):
            initialize_manual_runtimes(standalone, {"shared_ledger_test": False})
        self.assertEqual(standalone._kimiwork_runtime, "single")

    def test_interrupted_closeout_seals_all_before_checking_live_handles(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            root = data / "TeamUpR9SixTest-01234567"
            state = root / "six-test-01234567"
            attempts = root / "attempts"
            (state / "real").mkdir(parents=True)
            attempts.mkdir()
            for name in "ABCDEFG":
                (attempts / name).mkdir()
            (state / "codex-summary").mkdir()
            policy = {"deployment_id": "DEP-SIX-TEST-01234567", "ledger_instance_id": "LEDGER-SIX-TEST-01234567",
                      "state_root": str(state), "service_sid": "S-1-5-21-1000-1000-1000-1002",
                      "dsh_medium_client_sid": "S-1-5-21-1000-1000-1000-1001", "service_sid_mode": "token_user",
                      "shared_ledger_test": True, "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                      "pipe_io_timeout_sec": 5, "attempt_worktree": {"worktree_parent": str(attempts)}}
            ledger = state / "real" / "hub.sqlite3"
            with closing(sqlite3.connect(ledger)) as db:
                db.execute("CREATE TABLE ledger_meta(id INTEGER, deployment_id TEXT, ledger_instance_id TEXT)")
                db.execute("INSERT INTO ledger_meta VALUES(1,?,?)", (policy["deployment_id"], policy["ledger_instance_id"]))
                db.execute("CREATE TABLE attempts(task_id TEXT,role TEXT,attempt_no TEXT,state TEXT,write_state TEXT,"
                           "target_workspace TEXT,target_workspace_real TEXT,target_workspace_dev TEXT,target_workspace_ino TEXT)")
                for i, (name, role, phase) in enumerate(zip("ABCDE", ("dsh", "opencode", "kimiwork", "kimicode", "antigravity"),
                                                            ("handed_back", "claimed", "claimed", "claimed", "manual_awaiting_claim")), 1):
                    path = str(attempts / name)
                    db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?)", ("T-fixture", role, "1", phase, "writing", path, path, "42", str(i)))
                worker = str(attempts / "G")
                summary = str(state / "codex-summary")
                for task_id, path, inode in (("T-worker", worker, "7"), ("T-summary", summary, "8")):
                    db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?)",
                               (task_id, "codex", "1", "handed_back", "writing", path, path, "42", inode))
                db.commit()
            before = hashlib.sha256(ledger.read_bytes()).hexdigest()
            calls = []
            class FakeAcl:
                def __init__(self, *args): pass
                def seal(self, path, *, require_no_write_handles, expected_root):
                    calls.append((path.name, require_no_write_handles))
                def _check_no_writers(self, path, *, expected_root):
                    calls.append((path.name, True))
                    if path.name == "C":
                        raise PermissionError("simulated held write handle")
                def verify(self, path, *, writable, expected_root):
                    self_expected = (42, ord(path.name) - ord("A") + 1)
                    if expected_root != self_expected or writable:
                        raise AssertionError("unexpected ACL identity")
            def identity(path):
                value = Path(path)
                return {"ok": True, "hasReparseAncestor": False, "realPath": str(value),
                        "device": 42, "inode": ord(value.name) - ord("A") + 1}
            with patch("scripts.six_host_shared_pilot._PROGRAM_DATA", data), \
                 patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("trisession.admin_auth.directory_physical_identity", side_effect=identity), \
                 patch("trisession.worktree_acl.WindowsWorktreeAcl", FakeAcl):
                result = _seal_shared_worktrees_after_stopped(policy)
                by_name = {Path(item["workspace"]).name: item for item in result["worktrees"]}
                self.assertEqual(set(by_name), set("ABCDEFG"))
                self.assertTrue(all(by_name[x]["newWritesRevoked"] for x in "ABCDEFG"))
                self.assertEqual(by_name["G"]["role"], "codex")
                self.assertFalse(by_name["G"]["orphan"])
                self.assertFalse(by_name["C"]["noOpenWriteHandles"])
                self.assertTrue(by_name["D"]["noOpenWriteHandles"])
                self.assertTrue(by_name["F"]["orphan"])
                self.assertFalse(result["writeAccessRevoked"])
                self.assertFalse(result["stopWriteProven"])
                self.assertLess(calls.index(("D", False)), calls.index(("C", True)))
                self.assertEqual(hashlib.sha256(ledger.read_bytes()).hexdigest(), before)
                # An unreadable ledger cannot distinguish true orphans from drifted registered trees.
                calls.clear()
                with patch("trisession.admin_auth.verify_protected_path", side_effect=lambda path, **kw: path != ledger):
                    result = _seal_shared_worktrees_after_stopped(policy)
                self.assertEqual(result["ledgerError"], "PermissionError")
                self.assertEqual(len(result["worktrees"]), 7)
                self.assertFalse(result["newWritesRevoked"])
                self.assertFalse(any(item["newWritesRevoked"] for item in result["worktrees"]))
                self.assertEqual(calls, [])
                calls.clear()
                def drifted(path):
                    item = identity(path)
                    if Path(path).name == "D":
                        item["inode"] += 100
                    if Path(path).name == "E":
                        item["hasReparseAncestor"] = True
                    return item
                with patch("trisession.admin_auth.directory_physical_identity", side_effect=drifted):
                    result = _seal_shared_worktrees_after_stopped(policy)
                by_name = {Path(item["workspace"]).name: item for item in result["worktrees"]}
                self.assertFalse(by_name["D"]["newWritesRevoked"])
                self.assertFalse(by_name["E"]["newWritesRevoked"])
                self.assertFalse(any(name in ("D", "E") for name, _ in calls))
                self.assertFalse(result["writeAccessRevoked"])
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("UPDATE attempts SET target_workspace='' WHERE role='dsh'")
                    db.commit()
                result = _seal_shared_worktrees_after_stopped(policy)
                self.assertFalse(result["writeAccessRevoked"])
                self.assertFalse(next(item for item in result["worktrees"] if item.get("role") == "dsh")["newWritesRevoked"])
                original_iterdir = Path.iterdir
                def inaccessible(path):
                    if path == attempts:
                        raise PermissionError("fixture directory enumeration denied")
                    return original_iterdir(path)
                calls.clear()
                with patch.object(Path, "iterdir", inaccessible):
                    result = _seal_shared_worktrees_after_stopped(policy)
                self.assertEqual(result["scanError"], "PermissionError")
                self.assertFalse(result["writeAccessRevoked"])
                self.assertIn(("D", False), calls)
                attempts.rename(root / "attempts-unavailable")
                calls.clear()
                result = _seal_shared_worktrees_after_stopped(policy)
                self.assertEqual(result["scanError"], "attempt_root_unavailable_or_unprotected")
                self.assertFalse(result["writeAccessRevoked"])
                self.assertEqual(calls, [])

    def test_bootstrap_entry_is_bound_to_service_token_and_isolated_root(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            root = data / "TeamUpR9SixTest-01234567"
            cfg = root / "private"
            cfg.mkdir(parents=True)
            sid = "S-1-5-21-1000-1000-1000-1002"
            bootstrap = {"service_sid": sid, "deployment_id": "DEP-SIX-TEST-01234567",
                         "state_root": str(root / "six-test-01234567")}
            (cfg / "deployment.json").write_text(json.dumps(bootstrap), encoding="utf-8")
            token = AdminTokenContext(sid, False, False, "Medium", "windows_process_token",
                                      identity_complete=True, ui_access=False)
            with patch("scripts.six_host_shared_pilot._PROGRAM_DATA", data), \
                 patch("trisession.admin_auth.get_current_windows_token_identity", return_value=token), \
                 patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("scripts.six_host_shared_pilot.run_bootstrap_coordinator", return_value=0) as start:
                self.assertEqual(bootstrap_main(["bootstrap", "--config-dir", str(cfg)]), 0)
                start.assert_called_once_with(bootstrap, config_dir=cfg)
                start.reset_mock()
                (cfg / "deployment.json").write_text(json.dumps({**bootstrap, "service_sid": "S-1-5-21-1-2-3-9"}), encoding="utf-8")
                with self.assertRaises(PermissionError):
                    bootstrap_main(["bootstrap", "--config-dir", str(cfg)])
                start.assert_not_called()
            with patch("scripts.six_host_shared_pilot._PROGRAM_DATA", data), \
                 patch("trisession.admin_auth.get_current_windows_token_identity", return_value=token), \
                 patch("trisession.admin_auth.verify_protected_path", return_value=False), \
                 patch("scripts.six_host_shared_pilot.run_bootstrap_coordinator") as start, \
                 patch.dict("os.environ", {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
                with self.assertRaises(PermissionError):
                    bootstrap_main(["bootstrap", "--config-dir", str(cfg)])
                start.assert_not_called()
                self.assertNotIn("TRISESSION_ALLOW_REAL_DELIVERY", __import__("os").environ)

    def test_assembled_inputs_share_one_ledger_without_reusing_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "TeamUpR9SixTest-01234567"
            names = {"codex": "codex-desktop", "dsh": "dsh-desktop", "kimiwork": "kimi-work-desktop",
                     "kimicode": "kimi-code-desktop", "opencode": "opencode-desktop", "antigravity": "antigravity-desktop"}
            targets = {role: {"sessionId": "fixture-" + role, "host": host, "workspace": str(root),
                              "account": "fixture", "hostVersion": "fixture"} for role, host in names.items()}
            targets["opencode"].update(hostVersion="2.4.2", projectId="project", nativeDb=str(root / "native.db"))
            sha = lambda role: hashlib.sha256(targets[role]["sessionId"].encode()).hexdigest()
            keys = {role: str(i) * 128 for i, role in enumerate(("kimiwork", "kimicode", "antigravity"), 1)}
            with patch("scripts.six_host_shared_pilot.load_pinned_targets", return_value=targets), \
                 patch("scripts.six_host_shared_pilot._CODEX_SESSION_SHA", sha("codex")), \
                 patch("scripts.six_host_shared_pilot._DSH_SESSION_SHA", sha("dsh")):
                result = assemble_test_inputs({}, test_root=root, codex_workspace=root, codex_evidence=root / "evidence",
                    service_sid="S-1-5-21-1000-1000-1000-1002", signer_sid="S-1-5-21-1000-1000-1000-1003",
                    desktop_sid="S-1-5-21-1000-1000-1000-1001", desktop_session=1,
                    codex_public_key="a" * 128, manual_public_keys=keys)
            self.assertEqual(result["shared"]["ledger_instance_id"], result["bootstrap"]["ledger_instance_id"])
            self.assertEqual(len(result["endpoints"]), 5)
            self.assertEqual(len({entry["proofDb"] for entry in result["endpoints"].values()}), 5)
            self.assertEqual(len(result["plan"]), 6)
            self.assertEqual({entry["participant"] for entry in result["plan"]},
                             {"codex", "dsh", "kimiwork", "kimicode", "opencode", "antigravity"})
            self.assertEqual({entry["participant"] for entry in result["plan"] if entry["write_scope"] == "scope:merge"}, {"codex"})
            self.assertTrue(all(entry["harness"] == entry["session"] == entry["participant"] for entry in result["plan"]))
            self.assertNotIn("client_secrets", result["descriptor"])
            self.assertNotIn("trusted_issuers", result["descriptor"])
            from scripts.six_host_shared_pilot import make_dsh_shared_plugin
            import tarfile
            with patch('scripts.six_host_shared_pilot._PROGRAM_DATA', Path(temp)):
                raw_plugin = make_dsh_shared_plugin(tag='01234567', config_path=root / 'public/dsh-shared-config.json',
                                                    install=Path(__file__).resolve().parents[1])
            with tarfile.open(fileobj=io.BytesIO(raw_plugin), mode='r:gz') as archive:
                self.assertEqual(set(archive.getnames()), {'package/index.js', 'package/package.json',
                    'package/cordis.patch.yml', 'package/guard.js', 'package/approval_client.js', 'package/bridge.js',
                    'package/shared_lifecycle.js'})
                self.assertIn(b"'sessions','agents'", archive.extractfile('package/index.js').read())
            with patch('scripts.six_host_shared_pilot.time.time', return_value=1000):
                publication = make_shared_publication(result, root=root, dsh_port=32123, dsh_cert_sha256='a'*64)
            self.assertEqual(publication['public']['dsh-shared-config.json']['bridge']['lifecycle_expires_at'],
                             (1000 + 180 * 60) * 1000)
            self.assertEqual(publication['signer']['connection.json'], result['signer_descriptor'])
            self.assertEqual(publication['private']['native-registrations.json'], result['registrations'])
            self.assertNotIn('trusted_issuers', publication['public']['coordinator-client.json'])
            altered = copy.deepcopy(result)
            altered['registrations']['opencode']['sha256'] = 'f'*64
            with self.assertRaises(ValueError):
                make_shared_publication(altered, root=root, dsh_port=32123, dsh_cert_sha256='a'*64)
            manifests = make_kimi_plugin_manifests(result["shared"], root=root)
            self.assertEqual(set(manifests), {"kimiwork", "kimicode"})
            for host, manifest in manifests.items():
                server = next(iter(manifest["mcpServers"].values()))
                self.assertIn("--shared-ledger", server["args"])
                self.assertIn(result["shared"]["coordinator_pipe"].rsplit("\\", 1)[-1], server["args"])
                self.assertIn(result["shared"]["service_sid"], server["args"])
                self.assertTrue(all("--shared-ledger" in hook["command"] for hook in manifest["hooks"]))
            with self.assertRaises(ValueError):
                make_kimi_plugin_manifests(result["shared"], root=root / "other")
            from trisession.antigravity_bridge import write_plugin
            agdir = Path(temp) / "ag-plugin"
            client = root / "public" / "client"
            pipe_name = result["shared"]["coordinator_pipe"].rsplit("\\", 1)[-1]
            write_plugin(agdir, client, client / "runtime" / "python.exe", pipe_name,
                         result["shared"]["service_sid"], shared=True)
            ag_mcp = json.loads((agdir / "mcp_config.json").read_text(encoding="utf-8"))
            ag_hooks = json.loads((agdir / "hooks.json").read_text(encoding="utf-8"))
            args = ag_mcp["mcpServers"]["tasks"]["args"]
            self.assertIn("--shared-ledger", args)
            self.assertIn(pipe_name, args)
            self.assertIn(result["shared"]["service_sid"], args)
            for stage in ("PreToolUse", "PostToolUse"):
                command = ag_hooks["teamup-protected-pilot"][stage][0]["hooks"][0]["command"]
                self.assertTrue(command.startswith(f'"{agdir / "hook_launcher.cmd"}"'))
            ag_launcher = (agdir / "hook_launcher.cmd").read_text(encoding="utf-8")
            self.assertIn("--shared-ledger", ag_launcher)
            self.assertIn(pipe_name, ag_launcher)
            self.assertIn(result["shared"]["service_sid"], ag_launcher)
            dsh = make_dsh_client_config(result["shared"], result["endpoints"]["dsh"],
                                         result["client_secrets"]["dsh"], root=root, port=32123)
            self.assertTrue(dsh["guard"]["sharedLedgerPilot"])
            self.assertEqual(dsh["bridge"]["session_id"], targets["dsh"]["sessionId"])
            self.assertEqual(dsh["guard"]["mcp"]["args"][-1], result["shared"]["coordinator_pipe"])
            material = make_dsh_bridge_material(result["shared"], result["endpoints"]["dsh"],
                                                result["client_secrets"]["dsh"], root=root, port=32123, cert_sha256="a" * 64)
            other = make_dsh_bridge_material(result["shared"], result["endpoints"]["dsh"],
                                             result["client_secrets"]["dsh"], root=root, port=32123, cert_sha256="a" * 64)
            self.assertEqual(material["client"], dsh)
            self.assertEqual(material["private_bridge"]["session_id"], dsh["bridge"]["session_id"])
            self.assertEqual(material["private_bridge"]["base_url"], "https://127.0.0.1:32123")
            self.assertEqual(material["private_bridge"]["token_file"], "dsh-bridge.token")
            self.assertNotEqual(material["bridge_token"], other["bridge_token"])
            self.assertNotEqual(material["bridge_token"], result["client_secrets"]["dsh"]["connectionProof"])
            from trisession.mcp_server import load_endpoint
            public = root / "endpoint-load-fixture"
            (public / "mcp").mkdir(parents=True)
            (public / "mcp" / "dsh.json").write_text(json.dumps(material["public_endpoint"]), encoding="utf-8")
            loaded = load_endpoint(public, "dsh", require_session_id=True)
            self.assertEqual(loaded["sessionId"], targets["dsh"]["sessionId"])
            self.assertNotIn("proofDb", loaded)
            self.assertNotIn("allowedClientSids", loaded)
            self.assertNotIn("bridge_token", loaded)
            with self.assertRaises(ValueError):
                make_dsh_client_config(result["shared"], result["endpoints"]["opencode"],
                                       result["client_secrets"]["dsh"], root=root, port=32123)
            oc = make_opencode_client_config(result["shared"], result["endpoints"]["opencode"], targets["opencode"], root=root)
            self.assertTrue(oc["plugins"][0]["options"]["sharedLedgerPilot"])
            self.assertEqual(oc["plugins"][0]["options"]["targetProjectId"], "project")
            with self.assertRaises(ValueError):
                make_opencode_client_config(result["shared"], result["endpoints"]["opencode"],
                                            {**targets["opencode"], "sessionId": "wrong"}, root=root)

    def test_target_loader_rejects_wrong_dsh_and_codex_before_deployment(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = {role: root / (role + ".json") for role in ("codex", "dsh", "kimiwork", "kimicode", "opencode", "antigravity")}
            dsh = {"endpointId": "dsh", "host": "dsh-desktop", "sessionId": "dsh-session", "workspace": str(root), "account": "fixture"}
            evidence = root / "identity-evidence.json"
            evidence.write_bytes(b"fixture-evidence")
            codex = {"sessionId": "codex-session", "sessionSha": hashlib.sha256(b"codex-session").hexdigest(),
                     "identityEvidenceSha": hashlib.sha256(evidence.read_bytes()).hexdigest(), "cliVersion": "0.171.0-alpha.13.2"}
            paths["dsh"].write_text(json.dumps(dsh), encoding="utf-8")
            paths["codex"].write_text(json.dumps(codex), encoding="utf-8")
            work = {"sessionId": "work-session", "workspace": str(root), "account": "fixture", "hostVersion": "3.2.29.38"}
            paths["kimiwork"].write_text(json.dumps(work), encoding="utf-8")
            for role in ("kimicode", "opencode", "antigravity"):
                paths[role].write_text("{}", encoding="utf-8")
            test_root = root / "TeamUpR9SixTest-01234567"
            def other(path):
                role = Path(path).stem
                return {"sessionId": role + "-session", "workspace": str(root), "hostVersion": "fixture",
                        "projectId": "fixture", "nativeDb": str(root / "fixture.db")}
            with patch("scripts.kimiwork_pilot.target", side_effect=other), \
                 patch("scripts.opencode_pilot.target", side_effect=other), \
                 patch("scripts.six_host_shared_pilot._DSH_SESSION_SHA", hashlib.sha256(b"dsh-session").hexdigest()), \
                 patch("scripts.six_host_shared_pilot._CODEX_SESSION_SHA", codex["sessionSha"]), \
                 patch("scripts.six_host_shared_pilot._CODEX_EVIDENCE_SHA", codex["identityEvidenceSha"]), \
                 patch("scripts.kimiwork_pilot.SESSION_SHA", hashlib.sha256(b"work-session").hexdigest()), \
                 patch("scripts.six_host_shared_pilot._DSH_METADATA_SHA", hashlib.sha256(paths["dsh"].read_bytes()).hexdigest()), \
                 patch("scripts.six_host_shared_pilot._CODEX_METADATA_SHA", hashlib.sha256(paths["codex"].read_bytes()).hexdigest()), \
                 patch("scripts.six_host_shared_pilot._KIMIWORK_METADATA_SHA", hashlib.sha256(paths["kimiwork"].read_bytes()).hexdigest()), \
                 patch("scripts.six_host_shared_pilot._KIMICODE_METADATA_SHA", hashlib.sha256(paths["kimicode"].read_bytes()).hexdigest()), \
                 patch("scripts.six_host_shared_pilot._OPENCODE_METADATA_SHA", hashlib.sha256(paths["opencode"].read_bytes()).hexdigest()), \
                 patch("scripts.six_host_shared_pilot._ANTIGRAVITY_METADATA_SHA", hashlib.sha256(paths["antigravity"].read_bytes()).hexdigest()), \
                 patch("scripts.six_host_shared_pilot._PROGRAM_DATA", root), \
                 patch("scripts.six_host_shared_pilot._CODEX_WORKSPACE", root), \
                 patch("trisession.admin_auth.read_path_security_info", side_effect=lambda p: {
                     "exists": Path(p) != test_root, "isDir": Path(p) != test_root,
                     "isReparse": False, "reparseAncestors": []}):
                self.assertEqual(len(codex_acceptor_digest("codex-session")), 64)
                with self.assertRaises(ValueError):
                    codex_acceptor_digest("wrong")
                targets = load_pinned_targets(paths, test_root=test_root, codex_workspace=root, codex_evidence=evidence)
                self.assertEqual(set(targets), set(paths))
                with self.assertRaises(ValueError):
                    load_pinned_targets(paths, test_root=root / "wrong", codex_workspace=root, codex_evidence=evidence)
                with self.assertRaises(ValueError):
                    load_pinned_targets(paths, test_root=test_root, codex_workspace=root / "wrong", codex_evidence=evidence)
                for change in ({"workspace": str(root / "wrong")}, {"account": "wrong"}):
                    paths["dsh"].write_text(json.dumps({**dsh, **change}), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_pinned_targets(paths, test_root=test_root, codex_workspace=root, codex_evidence=evidence)
                paths["dsh"].write_text(json.dumps(dsh), encoding="utf-8")
                paths["kimiwork"].write_text('{"workspace":"wrong"}', encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_pinned_targets(paths, test_root=test_root, codex_workspace=root, codex_evidence=evidence)
                paths["kimiwork"].write_text(json.dumps(work), encoding="utf-8")
                evidence.write_bytes(b"changed-evidence")
                with self.assertRaises(ValueError):
                    load_pinned_targets(paths, test_root=test_root, codex_workspace=root, codex_evidence=evidence)
                evidence.write_bytes(b"fixture-evidence")
                paths["dsh"].write_text(json.dumps({**dsh, "sessionId": "wrong"}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_pinned_targets(paths, test_root=test_root, codex_workspace=root, codex_evidence=evidence)
                paths["dsh"].write_text(json.dumps(dsh), encoding="utf-8")
                paths["codex"].write_text(json.dumps({**codex, "sessionId": "wrong"}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_pinned_targets(paths, test_root=test_root, codex_workspace=root, codex_evidence=evidence)

    def test_shared_test_plan_has_six_unique_roles(self):
        plan = make_test_plan()
        self.assertEqual({item["participant"] for item in plan},
                         {"codex", "dsh", "kimiwork", "kimicode", "opencode", "antigravity"})
        self.assertEqual(len(plan), 6)
        self.assertTrue(all(row["participant"] == row["session"] == row["harness"] for row in plan))
        self.assertEqual([row["participant"] for row in plan if row["write_scope"] == "scope:merge"], ["codex"])

    def test_opencode_pipe_only_allows_message_for_shared_deployment(self):
        class Stream(io.StringIO):
            def reconfigure(self, **_kwargs):
                pass
        script = Path(__file__).resolve().parents[1] / "scripts" / "opencode_pipe_entry.py"
        config = script.parents[1].parent
        def run(deployment):
            descriptor = {"deployment_id": deployment, "coordinator_pipe": "pipe", "pipe_io_timeout_sec": 5,
                          "service_sid": "fixture", "service_sid_mode": "token_user"}
            with patch("trisession.admin_auth.load_coordinator_client", return_value=descriptor), \
                 patch("trisession.admin_auth.call_admin_pipe", return_value={"ok": True}) as call, \
                 patch("sys.argv", [str(script), str(config)]), \
                 patch("sys.stdin", Stream('{"op":"send_mcp_message"}')), \
                 patch("sys.stdout", Stream()), patch("sys.path", list(__import__("sys").path)):
                try:
                    runpy.run_path(str(script), run_name="__main__")
                    return True, call.call_count
                except SystemExit:
                    return False, call.call_count
        self.assertEqual(run("DEP-SIX-TEST-01234567"), (True, 1))
        self.assertEqual(run("r9-oc-fixture"), (False, 0))
        self.assertEqual(run("DEP-SIX-TEST-evil"), (False, 0))

    def test_endpoint_records_pin_five_distinct_host_sessions_and_proof_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            native = {"dsh": "dsh-desktop", "opencode": "opencode-desktop", "kimiwork": "kimi-work-desktop",
                      "kimicode": "kimi-code-desktop", "antigravity": "antigravity-desktop"}
            targets = {role: {"sessionId": "fixture-" + role, "host": host, "workspace": str(root), "account": "fixture"}
                       for role, host in native.items()}
            sha = lambda role: hashlib.sha256(targets[role]["sessionId"].encode()).hexdigest()
            hosts = {role: {"public_key_hex": str(i) * 128, "session_sha256": sha(role)}
                     for i, role in enumerate(("kimiwork", "kimicode", "antigravity"), 1)}
            policy = make_policy(root, "01234567", service_sid="S-1-5-21-1000-1000-1000-1002",
                signer_sid="S-1-5-21-1000-1000-1000-1003", desktop_sid="S-1-5-21-1000-1000-1000-1001",
                desktop_session=1, codex_key="a" * 128, codex_session_digest="b" * 64,
                manual_hosts=hosts, opencode_session_digest=sha("opencode"), targets_sha256="d" * 64)
            records = make_endpoint_records(policy, targets, dsh_session_sha256=sha("dsh"))
            self.assertEqual(set(records), set(targets))
            self.assertEqual(len({item["proofDb"] for item in records.values()}), 5)
            bad = {**targets, "kimiwork": {**targets["kimiwork"], "sessionId": "other"}}
            with self.assertRaises(ValueError):
                make_endpoint_records(policy, bad, dsh_session_sha256=sha("dsh"))
            with self.assertRaises(ValueError):
                make_endpoint_records(policy, targets, dsh_session_sha256="0" * 64)

    def test_shared_policy_builder_generates_distinct_fresh_material(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            hosts = {name: {"public_key_hex": str(i) * 128, "session_sha256": str(i + 3) * 64}
                     for i, name in enumerate(("kimiwork", "kimicode", "antigravity"), 1)}
            kwargs = {"service_sid": "S-1-5-21-1000-1000-1000-1002", "signer_sid": "S-1-5-21-1000-1000-1000-1003",
                      "desktop_sid": "S-1-5-21-1000-1000-1000-1001", "desktop_session": 1,
                      "codex_key": "a" * 128, "codex_session_digest": "b" * 64,
                      "manual_hosts": hosts, "opencode_session_digest": "c" * 64, "targets_sha256": "d" * 64}
            policy = make_policy(root, "01234567", **kwargs)
            descriptor = make_coordinator_descriptor(policy)
            self.assertEqual(set(descriptor), {"deployment_id", "coordinator_pipe", "service_sid", "service_sid_mode", "pipe_io_timeout_sec"})
            signer_descriptor = make_shared_signer_descriptor(policy)
            self.assertEqual(signer_descriptor['keyName'], 'teamup-codex-acceptor-01234567')
            self.assertEqual(signer_descriptor['signerSid'], kwargs['signer_sid'])
            self.assertEqual(signer_descriptor['fingerprint'], hashlib.sha256(bytes.fromhex(kwargs['codex_key'])).hexdigest())
            self.assertNotIn('key_material', json.dumps(signer_descriptor))
            invalid = copy.deepcopy(policy)
            invalid['trusted_issuers']['codex-independent']['fingerprint_sha256'] = '0' * 64
            with self.assertRaises(ValueError):
                make_shared_signer_descriptor(invalid)
            with self.assertRaises(ValueError):
                make_shared_signer_descriptor({**policy, 'acceptor_client_sid': policy['service_sid']})
            with self.assertRaises(ValueError):
                make_coordinator_descriptor({**policy, "coordinator_pipe": r"\\.\pipe\wrong"})
            connections, registrations = make_native_connections(policy)
            self.assertEqual(set(connections), {"dsh", "opencode"})
            for role in connections:
                self.assertEqual(registrations[role]["sha256"], hashlib.sha256(connections[role]["connectionProof"].encode()).hexdigest())
                self.assertNotIn("connectionProof", registrations[role])
            path = root / "deployment.json"
            path.write_text(json.dumps(policy), encoding="utf-8")
            validated, error = load_deployment_config(path)
            self.assertIsNotNone(validated, error)
            bootstrap = make_bootstrap_policy(policy, elevated_desktop_sid=kwargs["desktop_sid"])
            for field in ("deployment_id", "ledger_instance_id", "state_root", "service_sid", "acceptor_client_sid", "trusted_issuers"):
                self.assertEqual(bootstrap[field], policy[field])
            self.assertEqual(bootstrap["allowed_mcp_client_sids"], [])
            self.assertNotIn("kimiwork_manual", bootstrap)
            verify_policy_transition(bootstrap, policy, elevated_desktop_sid=kwargs["desktop_sid"])
            with self.assertRaises(ValueError):
                verify_policy_transition({**bootstrap, "ledger_instance_id": "replaced"}, policy,
                                         elevated_desktop_sid=kwargs["desktop_sid"])
            path.write_text(json.dumps(bootstrap), encoding="utf-8")
            validated_bootstrap, error = load_deployment_config(path)
            self.assertIsNotNone(validated_bootstrap, error)
            cfg = root / "private"
            cfg.mkdir()
            (cfg / "deployment.json").write_text(json.dumps(bootstrap), encoding="utf-8")
            medium = AdminTokenContext(kwargs["service_sid"], False, False, "Medium", "windows_process_token", identity_complete=True, ui_access=False)
            high = AdminTokenContext(kwargs["desktop_sid"], True, True, "High", "windows_process_token", identity_complete=True,
                                     admin_group_present=True, admin_group_enabled=True, ui_access=False)
            with patch("trisession.admin_auth.get_current_windows_token_identity", return_value=medium), \
                 patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("trisession.cli.main", return_value=0) as cli_main, \
                 patch.dict("os.environ", {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
                self.assertEqual(run_bootstrap_coordinator(bootstrap, config_dir=cfg), 0)
                self.assertNotIn("TRISESSION_ALLOW_REAL_DELIVERY", __import__("os").environ)
                cli_main.assert_called_once()
            (cfg / "deployment.json").write_text(json.dumps({**bootstrap, "ledger_instance_id": "changed"}), encoding="utf-8")
            with patch("trisession.admin_auth.get_current_windows_token_identity", return_value=medium), \
                 patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("trisession.cli.main") as cli_main:
                with self.assertRaises(PermissionError):
                    run_bootstrap_coordinator(bootstrap, config_dir=cfg)
                cli_main.assert_not_called()
            with patch("trisession.admin_auth.verify_protected_path", return_value=False), \
                 patch("trisession.cli.main") as cli_main:
                with self.assertRaises(PermissionError):
                    run_bootstrap_coordinator(bootstrap, config_dir=cfg)
                cli_main.assert_not_called()
            with patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("trisession.cli.main") as cli_main:
                with self.assertRaises(PermissionError):
                    run_bootstrap_coordinator(bootstrap, config_dir=root)
                cli_main.assert_not_called()
            (cfg / "deployment.json").write_text(json.dumps(policy), encoding="utf-8")
            def check_shared_env(argv, **kwargs):
                self.assertEqual(__import__("os").environ.get("TRISESSION_ALLOW_REAL_DELIVERY"), "1")
                return 0
            with patch("trisession.admin_auth.get_current_windows_token_identity", return_value=medium), \
                 patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("scripts.six_host_shared_pilot.verify_enrolled_root", return_value={"ok": True}) as root_check, \
                 patch("trisession.cli.main", side_effect=check_shared_env) as cli_main, \
                 patch.dict("os.environ", {"TRISESSION_ALLOW_REAL_DELIVERY": "old"}):
                self.assertEqual(run_shared_coordinator(policy, config_dir=cfg), 0)
                self.assertNotIn("TRISESSION_ALLOW_REAL_DELIVERY", __import__("os").environ)
                root_check.assert_not_called()  # root check occurs in App after the lifecycle lock
                cli_main.assert_called_once()
            with patch("trisession.admin_auth.get_current_windows_token_identity", return_value=medium), \
                 patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("scripts.six_host_shared_pilot.verify_enrolled_root", return_value={"ok": True}), \
                 patch("trisession.cli.main", side_effect=OSError("fixture start failure")), \
                 patch.dict("os.environ", {}, clear=False):
                with self.assertRaises(OSError):
                    run_shared_coordinator(policy, config_dir=cfg)
                self.assertNotIn("TRISESSION_ALLOW_REAL_DELIVERY", __import__("os").environ)
            with patch("trisession.admin_auth.get_current_windows_token_identity", return_value=high), \
                 patch("trisession.admin_auth.call_admin_pipe", return_value={"ok": True, "generation": 1}) as pipe:
                self.assertEqual(enroll_bootstrap_root(policy, bootstrap, elevated_desktop_sid=kwargs["desktop_sid"])["generation"], 1)
                self.assertTrue(pipe.call_args.kwargs["require_server_identity"])
                self.assertEqual(pipe.call_args.kwargs["expected_server_sid"], kwargs["service_sid"])
            with patch("trisession.admin_auth.get_current_windows_token_identity", return_value=high), \
                 patch("trisession.admin_auth.call_admin_pipe", side_effect=TimeoutError("unknown")) as pipe:
                with self.assertRaises(TimeoutError):
                    enroll_bootstrap_root(policy, bootstrap, elevated_desktop_sid=kwargs["desktop_sid"])
                pipe.assert_called_once()
            with patch("trisession.admin_auth.get_current_windows_token_identity", return_value=medium), \
                 patch("trisession.admin_auth.call_admin_pipe") as pipe:
                with self.assertRaises(PermissionError):
                    enroll_bootstrap_root(policy, bootstrap, elevated_desktop_sid=kwargs["desktop_sid"])
                pipe.assert_not_called()
            with self.assertRaises(ValueError):
                make_bootstrap_policy(policy, elevated_desktop_sid=kwargs["signer_sid"])
            later = make_policy(root, "01234567", **kwargs)
            self.assertNotEqual(policy["kimiwork_manual"]["connection_proof"], later["kimiwork_manual"]["connection_proof"])
            self.assertNotEqual(policy["trusted_issuers"]["shared-setup"]["key_material"],
                                later["trusted_issuers"]["shared-setup"]["key_material"])
            with self.assertRaises(ValueError):
                make_policy(root, "01234567", **{**kwargs, "signer_sid": kwargs["desktop_sid"]})
            bad = {**hosts, "kimicode": {**hosts["kimicode"], "public_key_hex": hosts["kimiwork"]["public_key_hex"]}}
            with self.assertRaises(ValueError):
                make_policy(root, "01234567", **{**kwargs, "manual_hosts": bad})
            with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                with self.assertRaises(FileNotFoundError):
                    verify_enrolled_root(policy)
            service = object.__new__(Service)
            service.store = Store(Path(policy["state_root"]), source="real")
            issuer = policy["trusted_issuers"]["codex-independent"]
            with service.store.connect() as db:
                service._ensure_control_tables(db)
                db.execute("INSERT INTO ledger_meta VALUES(1,?,?,?)", (policy["ledger_instance_id"], policy["deployment_id"], "fixture"))
                db.execute("INSERT INTO acceptor_trust_root (id,subject,token_sha256,valid_until,revoked_at,generation,updated_at,issuer_id,deployment_id,ledger_instance_id,public_session_sha256) VALUES(1,'codex',?,'','',1,'fixture','codex-independent',?,?,?)",
                           (issuer["fingerprint_sha256"], policy["deployment_id"], policy["ledger_instance_id"], issuer["acceptor_session_sha256"]))
            with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                self.assertTrue(verify_enrolled_root(policy)["ok"])
            with service.store.connect() as db:
                db.execute("UPDATE acceptor_trust_root SET revoked_at='fixture'")
            with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                with self.assertRaises(ValueError):
                    verify_enrolled_root(policy)
            with patch("trisession.admin_auth.verify_protected_path", return_value=False):
                with self.assertRaises(PermissionError):
                    verify_enrolled_root(policy)

    def test_shared_deployment_requires_distinct_hosts_and_independent_codex_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            public_key = "ab" * 64
            fingerprint = hashlib.sha256(bytes.fromhex(public_key)).hexdigest()
            desk = "S-1-5-21-1000-1000-1000-1001"
            doc = {"deployment_id": "DEP-SIX-TEST-01234567", "ledger_instance_id": "LEDGER-SIX-TEST-01234567",
                   "state_root": str(root / "six-test-01234567"), "service_sid": "S-1-5-21-1000-1000-1000-1002",
                   "acceptor_client_sid": "S-1-5-21-1000-1000-1000-1003", "allowed_admin_sids": ["S-1-5-18"],
                   "allowed_mcp_client_sids": [desk], "dsh_medium_client_sid": desk, "dsh_windows_session_id": 1,
                   "approval_client_sid": desk, "approval_desktop_mode": "same_desktop_high", "shared_ledger_test": True,
                   "shared_targets_sha256": "d" * 64,
                   "allowed_material_fingerprints": [fingerprint],
                   "trusted_issuers": {"codex": {"fingerprint_sha256": fingerprint, "allowed_roles": ["codex"],
                                                   "acceptor_p256": public_key, "acceptor_session_sha256": "f" * 64}},
                   "opencode_pilot": {"session_sha256": "d" * 64, "host_version": "2.4.2"}}
            for i, (host, version) in enumerate((("kimiwork", "3.2.29.38"), ("kimicode", "1.5.1"),
                                                  ("antigravity", "2.35.2.0")), start=1):
                doc[host + "_manual"] = {"key_name": "teamup-" + host + "-receipt-test",
                    "public_key_hex": str(i) * 128, "connection_id": "host-" + str(i),
                    "connection_proof": str(i) * 64, "session_sha256": str(i + 3) * 64, "host_version": version}
            path = root / "deployment.json"
            def validate(value):
                path.write_text(json.dumps(value), encoding="utf-8")
                return load_deployment_config(path)
            self.assertIsNotNone(validate(doc)[0])
            self.assertIsNone(validate({**doc, "shared_targets_sha256": ""})[0])
            self.assertIsNone(validate({**doc, "trusted_issuers": {}})[0])
            self.assertIsNone(validate({**doc, "allowed_material_fingerprints": []})[0])
            self.assertIsNone(validate({**doc, "ledger_instance_id": "wrong"})[0])
            duplicate = dict(doc["kimicode_manual"], connection_proof=doc["kimiwork_manual"]["connection_proof"])
            self.assertIsNone(validate({**doc, "kimicode_manual": duplicate})[0])

    def test_record_attaches_five_proofs_before_event_and_holds_all_locks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            proofs = [root / f"proof-{i}.db" for i in range(5)]
            for path in proofs:
                with closing(sqlite3.connect(path)) as db:
                    db.execute("CREATE TABLE proofs (used INTEGER)")
                    db.execute("INSERT INTO proofs VALUES (1)")
                    db.commit()
            service = object.__new__(Service)
            service.store = Store(root / "state")
            service._pending_proof_consumer = None
            service._pending_op_state_guard = None

            def guard(tx):
                service._ensure_control_tables(tx)
                for path in proofs:
                    alias = service._attach_shared_proof_for_acceptance(tx, path)
                    self.assertEqual(tx.execute(f"SELECT used FROM {alias}.proofs").fetchone()[0], 1)
                for path in proofs:
                    probe = subprocess.run([sys.executable, "-B", "-c",
                        "import sqlite3,sys; c=sqlite3.connect(sys.argv[1],timeout=.05); "
                        "c.execute('UPDATE proofs SET used=0'); c.commit()", str(path)],
                        capture_output=True, timeout=5)
                    self.assertNotEqual(probe.returncode, 0)
                    self.assertIn(b"database is locked", probe.stderr)

            service._record("fixture.accepted", rows={}, actor="codex", extra_tx=guard)
            self.assertEqual(len(service.store.events()), 1)
            for path in proofs:
                with closing(sqlite3.connect(path, timeout=.1)) as db:
                    db.execute("UPDATE proofs SET used=0")
                    db.commit()

    def test_acceptance_holds_proof_read_lock_until_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ledger, proof = root / "ledger.db", root / "proof.db"
            with closing(sqlite3.connect(proof)) as db:
                db.execute("CREATE TABLE proofs (used INTEGER)")
                db.execute("INSERT INTO proofs VALUES (1)")
                db.commit()
            with closing(sqlite3.connect(ledger, isolation_level=None, uri=True)) as tx:
                tx.execute("CREATE TABLE acceptance (accepted INTEGER)")
                tx.execute("BEGIN IMMEDIATE")
                alias = Service._attach_shared_proof_for_acceptance(tx, proof)
                self.assertEqual(tx.execute(f"SELECT used FROM {alias}.proofs").fetchone()[0], 1)
                self.assertEqual(Service._attach_shared_proof_for_acceptance(tx, proof), alias)
                with self.assertRaises(sqlite3.OperationalError):
                    tx.execute(f"UPDATE {alias}.proofs SET used=0")
                with closing(sqlite3.connect(proof, timeout=0.05)) as other:
                    with self.assertRaises(sqlite3.OperationalError):
                        other.execute("UPDATE proofs SET used=0")
                        other.commit()
                    other.rollback()
                probe = subprocess.run([sys.executable, "-B", "-c",
                    "import sqlite3,sys; c=sqlite3.connect(sys.argv[1],timeout=.05); "
                    "c.execute('UPDATE proofs SET used=0'); c.commit()", str(proof)],
                    capture_output=True, timeout=5)
                self.assertNotEqual(probe.returncode, 0)
                self.assertIn(b"database is locked", probe.stderr)
                tx.execute("COMMIT")
            with closing(sqlite3.connect(proof, timeout=0.05)) as other:
                other.execute("UPDATE proofs SET used=0")
                other.commit()

    def test_acceptance_rejects_wal_and_ledger_as_proof(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ledger, proof = root / "ledger.db", root / "proof.db"
            with closing(sqlite3.connect(proof)) as other:
                self.assertEqual(other.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                with closing(sqlite3.connect(ledger, isolation_level=None, uri=True)) as tx:
                    tx.execute("BEGIN IMMEDIATE")
                    with self.assertRaisesRegex(Exception, "账本重合"):
                        Service._attach_shared_proof_for_acceptance(tx, ledger)
                    with self.assertRaisesRegex(Exception, "DELETE"):
                        Service._attach_shared_proof_for_acceptance(tx, proof)
                    with self.assertRaisesRegex(Exception, "DELETE"):
                        Service._attach_shared_proof_for_acceptance(tx, proof)
                    tx.execute("ROLLBACK")

    def test_manual_message_scope_uses_current_claim_and_rejects_old_binding(self):
        s = object.__new__(Service)
        s._shared_ledger_test = True
        s._manual_runtimes = {"kimiwork": object()}
        binding = {"host": "kimiwork", "harness": "kimiwork", "session_id": "session-a",
                   "workspace": "workspace-a", "account": "account-a", "generation": "3",
                   "transport": "mcp-claim"}
        branch = {"role": "kimiwork", "session_key": "kimiwork", "current_attempt": 1}
        attempt = {"delivery_id": "unrelated", "state": "claimed",
                   "worktree_json": '{"dispatch_mode":"manual_wake"}'}
        refs = {"taskId": "task-a", "attempt": 1, "sessionKey": "kimiwork",
                "host": "kimiwork", "targetHost": "kimiwork", "targetSession": "session-a",
                "workspace": "workspace-a", "bindingGeneration": "3", "endpointId": "kimiwork"}
        s.binding = Mock(return_value=binding)
        s.attempt = Mock(return_value=attempt)
        s._same_attempt_target = Mock(return_value=True)
        s._native_mcp_dispatch = Mock(return_value=False)
        s.store = SimpleNamespace(row=Mock(return_value=None))
        s._attempt_receipt = Mock(return_value={"kind": "claim", "state": "accepted", "refs": json.dumps(refs)})
        self.assertEqual(s._message_scope("task-a", branch)["endpointId"], "kimiwork")
        attempt["state"] = "manual_awaiting_claim"
        self.assertIsNone(s._message_scope("task-a", branch))
        attempt["state"] = "claimed"
        refs["bindingGeneration"] = "2"
        s._attempt_receipt.return_value["refs"] = json.dumps(refs)
        self.assertIsNone(s._message_scope("task-a", branch))
        s._attempt_receipt.return_value = None
        self.assertIsNone(s._message_scope("task-a", branch))

    def test_each_endpoint_reaches_only_its_own_runtime(self):
        s = object.__new__(Service)
        s._shared_ledger_test = True
        s._kimiwork_runtime = None
        s._manual_runtimes = {k: Mock() for k in ("kimiwork", "kimicode", "antigravity")}
        for name in s._manual_runtimes:
            self.assertIs(s._manual_runtime_for(name), s._manual_runtimes[name])
        for wrong in ("dsh", "", None, "KIMIWORK"):
            self.assertIsNone(s._manual_runtime_for(wrong))

    def test_deployment_change_invalidates_pinned_signer_and_all_runtimes(self):
        s = object.__new__(Service)
        s._shared_ledger_test = True
        s._shared_identity = ("DEP-SIX-TEST-01234567", "LEDGER-SIX-TEST-01234567", "svc", "signer")
        s._shared_targets_sha256 = "d" * 64
        s._approval_sid = "desk"
        s._approval_desktop_mode = "same_desktop_high"
        s._medium_dsh_sid = "desk"
        s._medium_dsh_session = 1
        s._opencode_pilot = {"version": "fixture"}
        s._kimiwork_runtime = None
        s._manual_runtimes = {k: SimpleNamespace(matches_deployment=lambda _: True)
                              for k in ("kimiwork", "kimicode", "antigravity")}
        dep = {"shared_ledger_test": True, "shared_targets_sha256": "d" * 64, "deployment_id": s._shared_identity[0],
               "ledger_instance_id": s._shared_identity[1], "service_sid": "svc", "acceptor_client_sid": "signer",
               "approval_client_sid": "desk", "approval_desktop_mode": "same_desktop_high",
               "dsh_medium_client_sid": "desk", "dsh_windows_session_id": 1, "opencode_pilot": s._opencode_pilot}
        self.assertTrue(s._approval_deployment_matches(dep))
        for key in ("acceptor_client_sid", "service_sid", "deployment_id", "ledger_instance_id"):
            self.assertFalse(s._approval_deployment_matches({**dep, key: "replaced"}), key)
        del s._manual_runtimes["kimicode"]
        self.assertFalse(s._approval_deployment_matches(dep))

    def test_preflight_allows_pool_codex_solo_rescue_and_antigravity_lead_children(self):
        from scripts.six_host_shared_pilot import _read_shared_preflight
        from trisession.core import DomainError

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "TeamUpR9SixProd-01234567"
            cfg = root / "private"
            state = root / "six-prod-01234567" / "real"
            cfg.mkdir(parents=True)
            state.mkdir(parents=True)
            targets = {
                role: {"sessionId": f"s-{role}", "host": f"h-{role}", "workspace": str(root),
                       "account": "acct", "hostVersion": "1.0"}
                for role in ("codex", "dsh", "opencode", "kimiwork", "kimicode", "antigravity")
            }
            (cfg / "six-targets.json").write_text(json.dumps(targets), encoding="utf-8")
            ledger = state / "hub.sqlite3"
            shared = {
                "deployment_id": "DEP-SIX-PROD-01234567",
                "ledger_instance_id": "LEDGER-SIX-PROD-01234567",
                "shared_ledger_test": True,
                "production_mode": True,
                "protected_config_root": str(cfg),
                "state_root": str(root / "six-prod-01234567"),
                "service_sid": "S-1-5-21-1000-1000-1000-1002",
                "service_sid_mode": "token_user",
                "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                "pipe_io_timeout_sec": 10.0,
            }
            with closing(sqlite3.connect(ledger)) as db:
                db.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, source TEXT, plan_json TEXT)")
                db.execute("CREATE TABLE bindings (role TEXT PRIMARY KEY, harness TEXT, transport TEXT, host TEXT, "
                           "workspace TEXT, account TEXT, host_version TEXT, session_id TEXT, revoked_at TEXT)")
                db.execute("CREATE TABLE dispatch_pool_approvals (task_id TEXT PRIMARY KEY, digest TEXT NOT NULL)")
                db.execute("CREATE TABLE dispatch_pool_runs (task_id TEXT NOT NULL, run_key TEXT NOT NULL, "
                           "role TEXT NOT NULL, execution_task_id TEXT)")
                for role, t in targets.items():
                    db.execute("INSERT INTO bindings VALUES (?,?,?,?,?,?,?,?,NULL)", (
                        role, role, "self" if role == "codex" else "mcp-claim",
                        t["host"], t["workspace"], t["account"], t["hostVersion"], t["sessionId"],
                    ))
                parent_codex_plan = Service.normalize_plan([
                    {"participant": "codex", "task_role": "lead", "write_scope": "scope:merge"},
                    {"participant": "dsh", "task_role": "worker", "write_scope": "scope:branch"},
                ])
                child_codex_solo = Service.normalize_plan([
                    {"participant": "codex", "task_role": "rescue", "write_scope": "scope:branch"},
                ])
                parent_ag_plan = Service.normalize_plan([
                    {"participant": "antigravity", "task_role": "lead", "write_scope": "scope:merge"},
                    {"participant": "dsh", "task_role": "worker", "write_scope": "scope:branch"},
                ])
                child_ag_worker = Service.normalize_plan([
                    {"participant": "antigravity", "task_role": "obs", "write_scope": "scope:readonly"},
                    {"participant": "dsh", "task_role": "worker", "write_scope": "scope:branch"},
                ])
                db.execute("INSERT INTO tasks VALUES ('T-PARENT-CDX','real',?)", (json.dumps(parent_codex_plan),))
                db.execute("INSERT INTO tasks VALUES ('T-CHILD-CDX','real',?)", (json.dumps(child_codex_solo),))
                db.execute("INSERT INTO tasks VALUES ('T-PARENT-AG','real',?)", (json.dumps(parent_ag_plan),))
                db.execute("INSERT INTO tasks VALUES ('T-CHILD-AG','real',?)", (json.dumps(child_ag_worker),))
                db.execute("INSERT INTO dispatch_pool_approvals VALUES ('T-PARENT-CDX','d1')")
                db.execute("INSERT INTO dispatch_pool_approvals VALUES ('T-PARENT-AG','d2')")
                db.execute("INSERT INTO dispatch_pool_runs VALUES ('T-PARENT-CDX','r1','codex','T-CHILD-CDX')")
                db.execute("INSERT INTO dispatch_pool_runs VALUES ('T-PARENT-AG','r2','dsh','T-CHILD-AG')")
                db.commit()

            with patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("scripts.six_host_shared_pilot._validate_shared_targets"), \
                 patch("trisession.headless_coordinator.read_registration", return_value=("sha", ("codex", "dsh"), None)), \
                 patch("trisession.shared_rebind.committed", return_value=False):
                _, status = _read_shared_preflight(shared, cfg, ledger_path=ledger)
                self.assertEqual(status["state"], "existing")

                # Negative checks: orphan non-merge task and self-cycle pool row are both rejected!
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("INSERT INTO tasks VALUES ('T-ORPHAN','real',?)", (json.dumps(
                        Service.normalize_plan([{"participant": "dsh", "task_role": "bad", "write_scope": "scope:branch"}])
                    ),))
                    db.commit()
                with self.assertRaises((DomainError, RuntimeError)):
                    _read_shared_preflight(shared, cfg, ledger_path=ledger)
                with closing(sqlite3.connect(ledger)) as db:
                    db.execute("DELETE FROM tasks WHERE task_id='T-ORPHAN'")
                    db.execute("INSERT INTO dispatch_pool_runs VALUES ('T-PARENT-CDX','r-cyc','codex','T-PARENT-CDX')")
                    db.commit()
                with self.assertRaises((DomainError, RuntimeError)):
                    _read_shared_preflight(shared, cfg, ledger_path=ledger)
