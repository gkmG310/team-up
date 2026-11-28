"""Windows kernel lock semantics; temporary fixtures only, no real services."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch, Mock
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

from trisession.lifecycle import _exclusive_lock_handle


@unittest.skipUnless(os.name == "nt", "Windows lifecycle locking")
class LifecycleLockTests(unittest.TestCase):
    def test_phase_input_rejects_unprotected_path_before_open(self):
        from scripts.six_host_shared_pilot import _read_initial_phase_input
        with patch('trisession.admin_auth.read_path_security_info', return_value={'isFile': False}), \
             patch('trisession.admin_auth.verify_protected_path') as verify, \
             patch('trisession.worktree_acl._open') as open_file:
            with self.assertRaises(PermissionError):
                _read_initial_phase_input(Path('C:/synthetic/input'))
            verify.assert_not_called()
            open_file.assert_not_called()
        with patch('trisession.admin_auth.read_path_security_info', return_value={'isFile': True}), \
             patch('trisession.admin_auth.verify_protected_path', return_value=False), \
             patch('trisession.worktree_acl._open') as open_file:
            with self.assertRaises(PermissionError):
                _read_initial_phase_input(Path('C:/synthetic/input'))
            open_file.assert_not_called()

    def test_phase_input_rejects_oversize_real_file(self):
        from scripts.six_host_shared_pilot import _read_initial_phase_input
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.json'
            path.write_bytes(b'x' * 1048577)
            with patch('trisession.admin_auth.read_path_security_info', return_value={'isFile': True}), \
                 patch('trisession.admin_auth.verify_protected_path', return_value=True):
                with self.assertRaisesRegex(ValueError, 'size'):
                    _read_initial_phase_input(path)

    def test_phase_temp_never_writes_before_handle_acl_validation(self):
        from scripts.six_host_shared_pilot import _write_protected_phase_temp
        from trisession.worktree_acl import _FileInformation
        sid = 'S-1-5-21-1000-1000-1000-1001'
        kernel, advapi = Mock(), Mock()
        def descriptor(_sddl, _revision, out, _size):
            ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(1234)
            return True
        def get_info(_handle, out):
            info = ctypes.cast(out, ctypes.POINTER(_FileInformation)).contents
            info.attributes = 0
            info.links = 1
            return True
        def write(_handle, _buffer, length, out, _overlapped):
            ctypes.cast(out, ctypes.POINTER(ctypes.c_ulong))[0] = length
            return True
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.side_effect = descriptor
        kernel.CreateFileW.return_value = 4321
        kernel.GetFileInformationByHandle.side_effect = get_info
        kernel.WriteFile.side_effect = write
        kernel.FlushFileBuffers.return_value = True
        good = [('S-1-5-18', 0x10000000, 0), ('S-1-5-32-544', 0x10000000, 0), (sid, 0x80000000, 0)]
        with tempfile.TemporaryDirectory() as directory, \
             patch('trisession.admin_auth._K32', kernel), patch('trisession.admin_auth._ADVAPI32', advapi), \
             patch('trisession.worktree_acl._read_acl', return_value=('S-1-5-32-544', True, good)):
            _write_protected_phase_temp(Path(directory) / 'temp', b'synthetic', sid)
            kernel.WriteFile.assert_called_once()
            self.assertEqual(kernel.CreateFileW.call_args.args[2], 0)  # no sharing at creation
        kernel.WriteFile.reset_mock()
        bad = good[:2] + [(sid, 0x40000000, 0)]
        with tempfile.TemporaryDirectory() as directory, \
             patch('trisession.admin_auth._K32', kernel), patch('trisession.admin_auth._ADVAPI32', advapi), \
             patch('trisession.worktree_acl._read_acl', return_value=('S-1-5-32-544', True, bad)):
            with self.assertRaises(PermissionError):
                _write_protected_phase_temp(Path(directory) / 'temp', b'synthetic', sid)
            kernel.WriteFile.assert_not_called()
        kernel.CloseHandle.return_value = 0
        with tempfile.TemporaryDirectory() as directory, \
             patch('trisession.admin_auth._K32', kernel), patch('trisession.admin_auth._ADVAPI32', advapi), \
             patch('trisession.worktree_acl._read_acl', return_value=('S-1-5-32-544', True, good)):
            with self.assertRaisesRegex(OSError, 'did not close'):
                _write_protected_phase_temp(Path(directory) / 'temp', b'synthetic', sid)

    def test_lifecycle_root_and_ancestors_must_deny_replacement(self):
        from trisession.lifecycle import verify_lifecycle_root_acl
        root = Path('C:/ProgramData/TeamUpR9SixTest-01234567/six-test-01234567')
        with patch('trisession.admin_auth._path_access_is_protected', return_value=True) as access:
            verify_lifecycle_root_acl(root)
            self.assertEqual(access.call_args_list[0].args[0], root)
            self.assertEqual(access.call_args_list[0].args[2] & 0xD0000, 0xD0000)
            self.assertEqual({call.args[0] for call in access.call_args_list[1:]}, set(root.parents))
        with patch('trisession.admin_auth._path_access_is_protected', side_effect=[True, False]):
            with self.assertRaises(PermissionError):
                verify_lifecycle_root_acl(root)

    def test_phase_authorization_binds_full_deployment_and_current_disk(self):
        import trisession.lifecycle as lc
        sid = 'S-1-5-21-1000-1000-1000-1001'
        root = Path('C:/ProgramData/TeamUpR9SixTest-01234567')
        dep = {'deployment_id': 'DEP-SIX-TEST-01234567', 'service_sid': sid,
               'service_sid_mode': 'token_user', 'state_root': str(root / 'six-test-01234567'),
               'protected_config_root': str(root / 'private'), 'shared_ledger_test': False,
               'coordinator_pipe': 'pipe-a'}
        token = SimpleNamespace(identity_complete=True, source='windows_process_token', user_sid=sid,
                                integrity_level='Medium', elevated=False, is_admin=False,
                                admin_group_present=False, ui_access=False)
        with tempfile.TemporaryDirectory() as directory:
            actual_open = lc._exclusive_lock_handle
            lock_path = Path(directory) / 'lifecycle.lock'
            with patch.object(lc, '_exclusive_lock_handle', lambda _: actual_open(lock_path)), \
                 patch.object(lc, 'verify_protected_path', return_value=True), \
                 patch.object(lc, 'verify_lifecycle_root_acl'), \
                 patch.object(lc, 'get_current_windows_token_identity', return_value=token), \
                 patch('trisession.worktree_acl._read_acl', return_value=(sid, True, [(sid, 1, 0)])), \
                 patch('trisession.admin_auth.load_deployment_config', return_value=(dep, '')), \
                 patch.object(lc, 'verify_transition_state') as verify:
                with lc.coordinator_lifecycle(dep, root / 'private'):
                    self.assertIsNone(lc.capture_coordinator_lifecycle(dep, require_phase=True))
                    lc.authorize_coordinator_phase(dep, root / 'private', expected_phase='bootstrap',
                                                   expected_config_sha256='a' * 64)
                    self.assertIsNotNone(lc.capture_coordinator_lifecycle(dep, require_phase=True))
                    for changed in ({**dep, 'shared_ledger_test': True}, {**dep, 'coordinator_pipe': 'pipe-b'},
                                    {**dep, 'service_sid': 'S-1-5-21-1000-1000-1000-1009'}):
                        self.assertIsNone(lc.capture_coordinator_lifecycle(changed, require_phase=True))
                    verify.side_effect = PermissionError('disk drift')
                    self.assertIsNone(lc.capture_coordinator_lifecycle(dep, require_phase=True))

    def test_transition_marker_requires_committed_matching_protected_policy(self):
        from trisession.lifecycle import verify_transition_state
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            active = root / 'deployment.json'
            marker = root / 'phase-transition.json'
            active.write_bytes(b'{"phase":"shared"}')
            sha = hashlib.sha256(active.read_bytes()).hexdigest()
            dep = {'deployment_id': 'DEP-SIX-TEST-01234567', 'ledger_instance_id': 'LEDGER-SIX-TEST-01234567',
                   'service_sid': 'S-1-5-21-1000-1000-1000-1001', 'shared_ledger_test': True}
            committed = {'state': 'committed', 'deployment_id': dep['deployment_id'],
                         'ledger_instance_id': dep['ledger_instance_id'], 'bootstrap_sha256': 'b' * 64,
                         'shared_sha256': sha, 'target_phase': 'shared'}
            with patch('trisession.lifecycle.verify_protected_path', return_value=True), \
                 patch('trisession.admin_auth._path_access_is_protected', return_value=True) as access:
                with self.assertRaises(PermissionError):
                    verify_transition_state(dep, root, expected_phase='shared', expected_config_sha256=sha)
                for bad in ({**committed, 'state': 'preparing'}, {**committed, 'shared_sha256': 'c' * 64},
                            {**committed, 'ledger_instance_id': 'other'}):
                    marker.write_text(json.dumps(bad), encoding='utf-8')
                    with self.assertRaises(PermissionError):
                        verify_transition_state(dep, root, expected_phase='shared', expected_config_sha256=sha)
                marker.write_text(json.dumps(committed), encoding='utf-8')
                verify_transition_state(dep, root, expected_phase='shared', expected_config_sha256=sha)
                with self.assertRaises(PermissionError):
                    verify_transition_state({**dep, 'shared_ledger_test': False}, root,
                                            expected_phase='bootstrap', expected_config_sha256=sha)
                marker.unlink()
                verify_transition_state({**dep, 'shared_ledger_test': False}, root,
                                        expected_phase='bootstrap', expected_config_sha256=sha)
                self.assertTrue(any(call.args[0] == root and call.args[2] & 0x6 == 0x6
                                    and dep['service_sid'] not in call.args[1] for call in access.call_args_list))
                self.assertTrue(any(call.args[0] == root.parent and dep['service_sid'] not in call.args[1]
                                    for call in access.call_args_list))

    def test_transition_requires_pinned_high_identity_and_same_exclusive_lock(self):
        import trisession.lifecycle as lc
        sid = 'S-1-5-21-1000-1000-1000-1001'
        desktop = 'S-1-5-21-1000-1000-1000-1002'
        root = Path('C:/ProgramData/TeamUpR9SixTest-01234567')
        dep = {'deployment_id': 'DEP-SIX-TEST-01234567', 'service_sid': sid,
               'service_sid_mode': 'token_user', 'state_root': str(root / 'six-test-01234567'),
               'protected_config_root': str(root / 'private')}
        identity = SimpleNamespace(identity_complete=True, source='windows_process_token', user_sid=desktop,
                                   integrity_level='High', elevated=True, is_admin=True,
                                   admin_group_enabled=True, admin_group_deny_only=False, ui_access=False, session_id=2)
        with tempfile.TemporaryDirectory() as directory:
            actual_open = lc._exclusive_lock_handle
            lock_path = Path(directory) / 'lifecycle.lock'
            lock_path.touch()
            with patch.object(lc, '_exclusive_lock_handle', lambda _, **kw: actual_open(lock_path, **kw)), \
                 patch.object(lc, 'verify_protected_path', return_value=True), \
                 patch.object(lc, 'verify_lifecycle_root_acl'), \
                 patch.object(lc, 'get_current_windows_token_identity', return_value=identity), \
                 patch.object(Path, 'is_file', return_value=True), \
                 patch('trisession.worktree_acl._read_acl', return_value=(sid, True, [(sid, 1, 0)])):
                with lc.transition_lifecycle(dep, root / 'private', desktop_sid=desktop, desktop_session=2):
                    with self.assertRaises(OSError) as competing:
                        with actual_open(lock_path):
                            pass
                    self.assertEqual(competing.exception.winerror, 32)
                for field, value in [('integrity_level', 'Medium'), ('elevated', False),
                                     ('admin_group_enabled', False), ('ui_access', True),
                                     ('user_sid', sid), ('session_id', 3)]:
                    previous = getattr(identity, field)
                    setattr(identity, field, value)
                    with self.assertRaises(PermissionError):
                        with lc.transition_lifecycle(dep, root / 'private', desktop_sid=desktop, desktop_session=2):
                            self.fail('invalid identity accepted')
                    setattr(identity, field, previous)
                with actual_open(lock_path):
                    pass

    def test_pragma_failure_closes_connection_and_marks_failed_close(self):
        from trisession.core import Store
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            failed = Mock()
            fake = Mock()
            fake.execute.side_effect = RuntimeError('pragma failure')
            fake.close.side_effect = OSError('close failure')
            store._lifecycle_close_failed = failed
            with patch('trisession.core.sqlite3.connect', return_value=fake):
                with self.assertRaisesRegex(RuntimeError, 'pragma failure'):
                    with store.connect():
                        self.fail('failed connection must not be returned')
            fake.close.assert_called_once()
            failed.assert_called_once()

    def test_unconfirmed_connection_close_retains_os_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'lifecycle.lock'
            code = r'''
import sys,time
from pathlib import Path
from types import SimpleNamespace
import trisession.lifecycle as lc
import trisession.worktree_acl as wa
from trisession.core import Store
real_open=lc._exclusive_lock_handle
lc._exclusive_lock_handle=lambda _: real_open(Path(sys.argv[1]))
lc.verify_protected_path=lambda *a,**k: True
lc.verify_lifecycle_root_acl=lambda *a,**k: None
sid='S-1-5-21-1000-1000-1000-1001'
lc.get_current_windows_token_identity=lambda: SimpleNamespace(identity_complete=True,source='windows_process_token',user_sid=sid,integrity_level='Medium',elevated=False,is_admin=False,admin_group_present=False,ui_access=False)
wa._read_acl=lambda _: (sid,True,[(sid,1,0)])
root=Path('C:/ProgramData/TeamUpR9SixTest-01234567')
dep={'deployment_id':'DEP-SIX-TEST-01234567','service_sid':sid,'service_sid_mode':'token_user','state_root':str(root/'six-test-01234567'),'protected_config_root':str(root/'private')}
store=Store(Path(sys.argv[2]))
class FailedClose:
    def close(self): raise OSError('synthetic close failure')
try:
    with lc.coordinator_lifecycle(dep,root/'private'):
        generation=lc.capture_coordinator_lifecycle(dep)
        store._lifecycle_connection=lambda: lc.coordinator_lifecycle_connection(dep,generation)
        store._lifecycle_close_failed=lambda: lc.poison_coordinator_lifecycle(generation)
        store._open=lambda: FailedClose()
        try:
            with store.connect(): pass
        except OSError: pass
except lc.LifecycleLockRetained:
    print('CLOSE_FAILURE_LOCK_RETAINED',flush=True)
    time.sleep(60)
'''
            proc = subprocess.Popen([sys.executable, '-B', '-c', code, str(path), str(Path(directory) / 'state')],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    try:
                        line = pool.submit(proc.stdout.readline).result(timeout=10)
                    except TimeoutError:
                        proc.kill()
                        raise
                if not line:
                    self.fail('close fixture failed: ' + proc.stderr.read())
                self.assertEqual(line.strip(), 'CLOSE_FAILURE_LOCK_RETAINED')
                with self.assertRaises(OSError) as competing:
                    with _exclusive_lock_handle(path):
                        pass
                self.assertEqual(competing.exception.winerror, 32)
                proc.kill()
                proc.wait(timeout=5)
                with _exclusive_lock_handle(path):
                    pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()
                proc.stderr.close()

    def test_open_store_connection_retains_os_lock_on_lifecycle_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'lifecycle.lock'
            code = r'''
import sys,time,threading
from pathlib import Path
from types import SimpleNamespace
import trisession.lifecycle as lc
import trisession.worktree_acl as wa
from trisession.core import Store
real_open=lc._exclusive_lock_handle
lc._exclusive_lock_handle=lambda _: real_open(Path(sys.argv[1]))
lc.verify_protected_path=lambda *a,**k: True
lc.verify_lifecycle_root_acl=lambda *a,**k: None
sid='S-1-5-21-1000-1000-1000-1001'
lc.get_current_windows_token_identity=lambda: SimpleNamespace(identity_complete=True,source='windows_process_token',user_sid=sid,integrity_level='Medium',elevated=False,is_admin=False,admin_group_present=False,ui_access=False)
wa._read_acl=lambda _: (sid,True,[(sid,1,0)])
root=Path('C:/ProgramData/TeamUpR9SixTest-01234567')
dep={'deployment_id':'DEP-SIX-TEST-01234567','service_sid':sid,'service_sid_mode':'token_user','state_root':str(root/'six-test-01234567'),'protected_config_root':str(root/'private')}
entered=threading.Event(); release=threading.Event()
store=Store(Path(sys.argv[2]))
try:
    with lc.coordinator_lifecycle(dep,root/'private'):
        generation=lc.capture_coordinator_lifecycle(dep)
        store._lifecycle_guard=lambda: lc.coordinator_lifecycle_is_live(dep,generation)
        store._lifecycle_connection=lambda: lc.coordinator_lifecycle_connection(dep,generation)
        def holder():
            with store.connect() as conn:
                conn.execute('BEGIN IMMEDIATE'); entered.set(); release.wait(60)
        threading.Thread(target=holder,daemon=True).start()
        if not entered.wait(5): raise RuntimeError('connection not opened')
except lc.LifecycleLockRetained:
    print('CONNECTION_LOCK_RETAINED',flush=True)
    time.sleep(60)
'''
            proc = subprocess.Popen([sys.executable, '-B', '-c', code, str(path), str(Path(directory) / 'state')],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    try:
                        line = pool.submit(proc.stdout.readline).result(timeout=10)
                    except TimeoutError:
                        proc.kill()
                        raise
                if not line:
                    self.fail('connection fixture failed: ' + proc.stderr.read())
                self.assertEqual(line.strip(), 'CONNECTION_LOCK_RETAINED')
                with self.assertRaises(OSError) as competing:
                    with _exclusive_lock_handle(path):
                        pass
                self.assertEqual(competing.exception.winerror, 32)
                proc.kill()
                proc.wait(timeout=5)
                with _exclusive_lock_handle(path):
                    pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()
                proc.stderr.close()

    def test_shared_real_final_acceptance_rejects_raw_statement_and_unsigned_accept(self):
        from trisession.core import Service, DomainError
        with tempfile.TemporaryDirectory() as directory:
            service = Service(Path(directory))
            service.source = 'real'
            service._shared_ledger_test = True
            for call, expected in ((lambda: service._public_acceptor_intent('T-test', None), 'shared_codex_origin_not_ready'),
                                   (lambda: service.accept_task(task_id='T-test'), 'codex_identity_unverified')):
                with self.assertRaises(DomainError) as result:
                    call()
                self.assertEqual(result.exception.code, expected)

    def test_store_cannot_escape_or_reuse_later_lifecycle(self):
        import trisession.lifecycle as lc
        from trisession.core import Store, DomainError
        sid = 'S-1-5-21-1000-1000-1000-1001'
        root = Path('C:/ProgramData/TeamUpR9SixTest-01234567')
        dep = {'deployment_id': 'DEP-SIX-TEST-01234567', 'service_sid': sid,
               'service_sid_mode': 'token_user', 'state_root': str(root / 'six-test-01234567'),
               'protected_config_root': str(root / 'private')}
        identity = SimpleNamespace(identity_complete=True, source='windows_process_token', user_sid=sid,
                                   integrity_level='Medium', elevated=False, is_admin=False,
                                   admin_group_present=False, ui_access=False)
        with tempfile.TemporaryDirectory() as directory:
            actual_open = lc._exclusive_lock_handle
            lock_path = Path(directory) / 'lifecycle.lock'
            with patch.object(lc, '_exclusive_lock_handle', lambda _: actual_open(lock_path)), \
                 patch.object(lc, 'verify_protected_path', return_value=True), \
                 patch.object(lc, 'verify_lifecycle_root_acl'), \
                 patch.object(lc, 'get_current_windows_token_identity', return_value=identity), \
                 patch('trisession.worktree_acl._read_acl', return_value=(sid, True, [(sid, 1, 0)])):
                with lc.coordinator_lifecycle(dep, root / 'private'):
                    old_generation = lc.capture_coordinator_lifecycle(dep)
                    store = Store(Path(directory) / 'state')
                    store._lifecycle_guard = lambda: lc.coordinator_lifecycle_is_live(dep, old_generation)
                    store._lifecycle_connection = lambda: lc.coordinator_lifecycle_connection(dep, old_generation)
                    with self.assertRaises(DomainError):
                        store._open()
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        self.assertTrue(pool.submit(lambda: store.rows('tasks') == []).result(timeout=5))
                with self.assertRaises((DomainError, PermissionError)):
                    store.rows('tasks')
                with lc.coordinator_lifecycle(dep, root / 'private'):
                    self.assertIsNot(old_generation, lc.capture_coordinator_lifecycle(dep))
                    with self.assertRaises((DomainError, PermissionError)):
                        store.rows('tasks')

    def test_real_pipe_blocked_handler_keeps_lock_after_stop_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lifecycle.lock"
            pipe_name = "teamup-lifecycle-test-" + uuid.uuid4().hex
            code = r'''
import sys,time,threading
from pathlib import Path
from types import SimpleNamespace
import trisession.lifecycle as lc
import trisession.worktree_acl as wa
from trisession.admin_auth import AdminPipeServer, call_admin_pipe, get_current_windows_token_identity
actual_sid=get_current_windows_token_identity().user_sid
real_open=lc._exclusive_lock_handle
lc._exclusive_lock_handle=lambda _: real_open(Path(sys.argv[1]))
lc.verify_protected_path=lambda *a,**k: True
lc.verify_lifecycle_root_acl=lambda *a,**k: None
sid='S-1-5-21-1000-1000-1000-1001'
lc.get_current_windows_token_identity=lambda: SimpleNamespace(identity_complete=True,source='windows_process_token',user_sid=sid,integrity_level='Medium',elevated=False,is_admin=False,admin_group_present=False,ui_access=False)
wa._read_acl=lambda _: (sid,True,[(sid,1,0)])
root=Path('C:/ProgramData/TeamUpR9SixTest-01234567')
dep={'deployment_id':'DEP-SIX-TEST-01234567','service_sid':sid,'service_sid_mode':'token_user','state_root':str(root/'six-test-01234567'),'protected_config_root':str(root/'private')}
entered=threading.Event(); release=threading.Event()
def handler(req, caller):
    entered.set(); release.wait(60); return {'ok':True}
server=AdminPipeServer(sys.argv[2],handler,allowed_sids=[actual_sid],owner_sid=actual_sid)
def client():
    try: call_admin_pipe(sys.argv[2],{'op':'synthetic'},timeout_sec=15)
    except Exception: pass
try:
    with lc.coordinator_lifecycle(dep,root/'private'):
        lc.register_shutdown_check(dep,lambda: (server._thread is None or not server._thread.is_alive()) and not server._initial_handle and not server._stop_event)
        server.start()
        threading.Thread(target=client,daemon=True).start()
        if not entered.wait(5): raise RuntimeError('handler did not enter')
        try: server.stop()
        except TimeoutError: pass
except lc.LifecycleLockRetained:
    print('REAL_PIPE_LOCK_RETAINED',flush=True)
    time.sleep(60)
'''
            proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(path), pipe_name],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    try:
                        line = pool.submit(proc.stdout.readline).result(timeout=12)
                    except TimeoutError:
                        proc.kill()
                        raise
                if not line:
                    self.fail("pipe fixture failed: " + proc.stderr.read())
                self.assertEqual(line.strip(), "REAL_PIPE_LOCK_RETAINED")
                with self.assertRaises(OSError) as competing:
                    with _exclusive_lock_handle(path):
                        pass
                self.assertEqual(competing.exception.winerror, 32)
                proc.kill()
                proc.wait(timeout=5)
                with _exclusive_lock_handle(path):
                    pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()
                proc.stderr.close()

    def test_unstopped_server_retains_lock_until_process_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lifecycle.lock"
            code = r'''
import sys,time,threading
from pathlib import Path
from types import SimpleNamespace
import trisession.lifecycle as lc
import trisession.worktree_acl as wa
real_open=lc._exclusive_lock_handle
lc._exclusive_lock_handle=lambda _: real_open(Path(sys.argv[1]))
lc.verify_protected_path=lambda *a,**k: True
lc.verify_lifecycle_root_acl=lambda *a,**k: None
sid='S-1-5-21-1000-1000-1000-1001'
lc.get_current_windows_token_identity=lambda: SimpleNamespace(identity_complete=True,source='windows_process_token',user_sid=sid,integrity_level='Medium',elevated=False,is_admin=False,admin_group_present=False,ui_access=False)
wa._read_acl=lambda _: (sid,True,[(sid,1,0)])
root=Path('C:/ProgramData/TeamUpR9SixTest-01234567')
dep={'deployment_id':'DEP-SIX-TEST-01234567','service_sid':sid,'service_sid_mode':'token_user','state_root':str(root/'six-test-01234567'),'protected_config_root':str(root/'private')}
entered=threading.Event(); release=threading.Event()
def blocked_handler():
    entered.set(); release.wait(60)
handler=threading.Thread(target=blocked_handler,daemon=True); handler.start(); assert entered.wait(5)
try:
    with lc.coordinator_lifecycle(dep,root/'private'):
        lc.register_shutdown_check(dep,lambda: not handler.is_alive())
except lc.LifecycleLockRetained:
    print('LOCK_RETAINED',flush=True)
    time.sleep(60)
'''
            proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(path)], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8")
            try:
                pool = ThreadPoolExecutor(max_workers=1)
                try:
                    line = pool.submit(proc.stdout.readline).result(timeout=8)
                except TimeoutError:
                    proc.kill()
                    raise
                finally:
                    pool.shutdown(wait=True)
                self.assertEqual(line.strip(), "LOCK_RETAINED")
                with self.assertRaises(OSError) as competing:
                    with _exclusive_lock_handle(path):
                        pass
                self.assertEqual(competing.exception.winerror, 32)
                proc.kill()
                proc.wait(timeout=5)
                with _exclusive_lock_handle(path):
                    pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()
                proc.stderr.close()

    def test_competition_delete_and_exit_release(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lifecycle.lock"
            with _exclusive_lock_handle(path):
                with self.assertRaises(OSError) as competing:
                    with _exclusive_lock_handle(path):
                        pass
                self.assertEqual(competing.exception.winerror, 32)
                with self.assertRaises(OSError) as deletion:
                    path.unlink()
                self.assertEqual(deletion.exception.winerror, 32)
            with _exclusive_lock_handle(path):
                self.assertTrue(path.exists())

    def test_process_crash_releases_lock_while_child_still_alive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lifecycle.lock"
            code = ("import json,subprocess,sys,time; from pathlib import Path; "
                    "from trisession.lifecycle import _exclusive_lock_handle; "
                    "guard=_exclusive_lock_handle(Path(sys.argv[1])); guard.__enter__(); "
                    "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
                    "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=True); "
                    "print(json.dumps({'child':child.pid}),flush=True); time.sleep(60)")
            parent = subprocess.Popen([sys.executable, "-B", "-c", code, str(path)], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True, encoding="utf-8", close_fds=True)
            child_handle = None
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.WaitForSingleObject.restype = ctypes.c_uint32
            k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.TerminateProcess.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            try:
                pool = ThreadPoolExecutor(max_workers=1)
                try:
                    line = pool.submit(parent.stdout.readline).result(timeout=8)
                except TimeoutError:
                    parent.kill()
                    raise
                finally:
                    pool.shutdown(wait=True)
                child_pid = json.loads(line)["child"]
                child_handle = k32.OpenProcess(0x1000 | 0x0001 | 0x00100000, False, child_pid)
                self.assertTrue(child_handle)
                with self.assertRaises(OSError) as competing:
                    with _exclusive_lock_handle(path):
                        pass
                self.assertEqual(competing.exception.winerror, 32)
                parent.kill()
                parent.wait(timeout=5)
                self.assertEqual(k32.WaitForSingleObject(child_handle, 0), 258)
                with _exclusive_lock_handle(path):
                    self.assertEqual(k32.WaitForSingleObject(child_handle, 0), 258)
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)
                if child_handle:
                    if k32.WaitForSingleObject(child_handle, 0) == 258:
                        k32.TerminateProcess(child_handle, 1)
                        k32.WaitForSingleObject(child_handle, 5000)
                    k32.CloseHandle(child_handle)
                parent.stdout.close()
                parent.stderr.close()
