"""Exclusive per-deployment coordinator lifetime lock for the six-host test."""
from contextlib import contextmanager
import copy
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import threading

from .admin_auth import (_K32, INVALID_HANDLE_VALUE, GENERIC_READ, GENERIC_WRITE, SIX_DEPLOYMENT_RE,
                         get_current_windows_token_identity, verify_protected_path)

_OPEN_ALWAYS = 4
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_REPARSE = 0x400
_DIRECTORY = 0x10
_ACTIVE = {}
_GENERATIONS = {}
_PHASE_VERIFIED = {}
_CONNECTIONS = {}
_POISONED = set()
_ACTIVE_GUARD = threading.Lock()
_RETAINED_HANDLES = []


class LifecycleLockRetained(RuntimeError):
    """A server may still write: keep the OS handle until process termination."""


def _lifecycle_key(deployment: dict):
    return (os.getpid(), threading.get_ident(), str(deployment.get("deployment_id") or ""),
            os.path.normcase(os.path.normpath(str(deployment.get("state_root") or ""))))


def holds_coordinator_lifecycle(deployment: dict) -> bool:
    with _ACTIVE_GUARD:
        return _lifecycle_key(deployment) in _ACTIVE


def capture_coordinator_lifecycle(deployment: dict, *, require_phase: bool = False):
    """Capture this lifetime, not a later lock acquired for the same deployment."""
    with _ACTIVE_GUARD:
        generation = _GENERATIONS.get(_lifecycle_key(deployment))
        phase = _PHASE_VERIFIED.get(generation)
    if require_phase:
        if not phase or phase['deployment'] != deployment:
            return None
        try:
            verify_transition_state(deployment, phase['config_dir'], expected_phase=phase['phase'],
                                    expected_config_sha256=phase['sha256'])
        except (OSError, ValueError, PermissionError):
            return None
        with _ACTIVE_GUARD:
            if _GENERATIONS.get(_lifecycle_key(deployment)) is not generation or _PHASE_VERIFIED.get(generation) != phase:
                return None
    return generation


def coordinator_lifecycle_is_live(deployment: dict, generation) -> bool:
    if generation is None:
        return False
    prefix = (os.getpid(), str(deployment.get("deployment_id") or ""),
              os.path.normcase(os.path.normpath(str(deployment.get("state_root") or ""))))
    with _ACTIVE_GUARD:
        return any((key[0], key[2], key[3]) == prefix and value is generation
                   for key, value in _GENERATIONS.items())


def poison_coordinator_lifecycle(generation) -> None:
    """An unconfirmed connection close requires retaining the OS lock."""
    with _ACTIVE_GUARD:
        if generation in _GENERATIONS.values():
            _POISONED.add(generation)


def verify_phase_parent_acl(deployment: dict, config_dir: Path) -> None:
    """Protect the policy directory and every ancestor against service replacement."""
    from .admin_auth import (_MODIFY_RIGHTS, _REPLACE_CHILD_RIGHTS, _WINDOWS_INSTALLER_ANCESTOR,
                             _path_access_is_protected)
    config_dir = Path(config_dir)
    active = config_dir / 'deployment.json'
    admins = {'S-1-5-18', 'S-1-5-32-544'}
    sid = str(deployment.get('service_sid') or '')
    # Service may read, but neither it nor the desktop may replace policy/marker.
    if (not verify_protected_path(active, service_sid=sid, private=True, exact_trust=True)
            or not _path_access_is_protected(config_dir, admins, _MODIFY_RIGHTS | _REPLACE_CHILD_RIGHTS)
            or not _path_access_is_protected(active, admins, _MODIFY_RIGHTS)
            or any(not _path_access_is_protected(parent, admins | {_WINDOWS_INSTALLER_ANCESTOR},
                                                 _REPLACE_CHILD_RIGHTS)
                   for parent in config_dir.parents)):
        raise PermissionError('shared phase configuration ACL is invalid')


def verify_transition_state(deployment: dict, config_dir: Path, *, expected_phase: str,
                            expected_config_sha256: str) -> None:
    """Fail closed unless the protected on-disk phase matches the locked start."""
    from .admin_auth import _MODIFY_RIGHTS, _path_access_is_protected
    if expected_phase not in ('bootstrap', 'shared') or not re.fullmatch(r'[a-f0-9]{64}', expected_config_sha256):
        raise PermissionError('shared phase expectation is invalid')
    config_dir = Path(config_dir)
    active = config_dir / 'deployment.json'
    marker = config_dir / 'phase-transition.json'
    admins = {'S-1-5-18', 'S-1-5-32-544'}
    sid = str(deployment.get('service_sid') or '')
    verify_phase_parent_acl(deployment, config_dir)
    raw = active.read_bytes()
    if not 0 < len(raw) <= 1048576 or hashlib.sha256(raw).hexdigest() != expected_config_sha256:
        raise PermissionError('shared phase configuration bytes changed')
    if (deployment.get('shared_ledger_test') is True) != (expected_phase == 'shared'):
        raise PermissionError('shared coordinator phase changed')
    if expected_phase == 'bootstrap':
        try:
            with os.scandir(config_dir) as entries:
                marker_present = any(item.name.casefold() == marker.name.casefold() for item in entries)
        except OSError as exc:
            raise PermissionError('bootstrap transition directory cannot be enumerated') from exc
        if marker_present:
            raise PermissionError('bootstrap transition marker is present')
        return
    if (not verify_protected_path(marker, service_sid=sid, private=True, exact_trust=True)
            or not _path_access_is_protected(marker, admins, _MODIFY_RIGHTS)):
        raise PermissionError('shared transition marker ACL is invalid')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate marker member')
            result[key] = value
        return result
    try:
        data = marker.read_bytes()
        if not 0 < len(data) <= 8192:
            raise ValueError('invalid marker size')
        record = json.loads(data.decode('utf-8'), object_pairs_hook=unique)
    except (OSError, ValueError, UnicodeError) as exc:
        raise PermissionError('shared transition marker is unreadable') from exc
    if (not isinstance(record, dict)
            or set(record) != {'state', 'deployment_id', 'ledger_instance_id', 'bootstrap_sha256', 'shared_sha256', 'target_phase'}
            or record['state'] != 'committed' or record['target_phase'] != 'shared'
            or record['deployment_id'] != deployment.get('deployment_id')
            or record['ledger_instance_id'] != deployment.get('ledger_instance_id')
            or not isinstance(record['bootstrap_sha256'], str)
            or not re.fullmatch(r'[a-f0-9]{64}', record['bootstrap_sha256'])
            or record['shared_sha256'] != expected_config_sha256):
        raise PermissionError('shared transition marker is uncommitted or mismatched')


def authorize_coordinator_phase(deployment: dict, config_dir: Path, *, expected_phase: str,
                                expected_config_sha256: str) -> None:
    """Bind verified disk phase to this exact live lifecycle generation."""
    generation = capture_coordinator_lifecycle(deployment)
    if generation is None:
        raise PermissionError('phase verification requires the lifecycle lock')
    from .admin_auth import load_deployment_config
    current, error = load_deployment_config(Path(config_dir) / 'deployment.json')
    if current != deployment:
        raise PermissionError('phase deployment does not match protected configuration')
    verify_transition_state(deployment, config_dir, expected_phase=expected_phase,
                            expected_config_sha256=expected_config_sha256)
    current, error = load_deployment_config(Path(config_dir) / 'deployment.json')
    if current != deployment:
        raise PermissionError('phase deployment changed during verification')
    with _ACTIVE_GUARD:
        if _GENERATIONS.get(_lifecycle_key(deployment)) is not generation:
            raise PermissionError('lifecycle changed during phase verification')
        _PHASE_VERIFIED[generation] = {'deployment': copy.deepcopy(deployment), 'config_dir': Path(config_dir),
                                       'phase': expected_phase, 'sha256': expected_config_sha256}


@contextmanager
def coordinator_lifecycle_connection(deployment: dict, generation):
    """Pin the OS lock while a store connection may still perform I/O."""
    prefix = (os.getpid(), str(deployment.get("deployment_id") or ""),
              os.path.normcase(os.path.normpath(str(deployment.get("state_root") or ""))))
    with _ACTIVE_GUARD:
        live = any((key[0], key[2], key[3]) == prefix and value is generation
                   for key, value in _GENERATIONS.items())
        if generation is None or not live:
            raise PermissionError("shared lifecycle is no longer active")
        _CONNECTIONS[generation] = _CONNECTIONS.get(generation, 0) + 1
    try:
        yield
    finally:
        with _ACTIVE_GUARD:
            remaining = _CONNECTIONS[generation] - 1
            if remaining:
                _CONNECTIONS[generation] = remaining
            else:
                del _CONNECTIONS[generation]


def register_shutdown_check(deployment: dict, check) -> None:
    if not callable(check):
        raise ValueError("lifecycle shutdown check is required")
    with _ACTIVE_GUARD:
        key = _lifecycle_key(deployment)
        if key not in _ACTIVE or _ACTIVE[key] is not None:
            raise PermissionError("shared lifecycle is absent or already registered")
        _ACTIVE[key] = check


@contextmanager
def _exclusive_lock_handle(path: Path, *, existing: bool = False):
    """Open one non-inheritable, non-shareable regular-file handle until exit."""
    if os.name != "nt" or _K32 is None:
        raise OSError("Windows lifecycle locking is unavailable")
    from .worktree_acl import _FileInformation

    handle = _K32.CreateFileW(str(path), GENERIC_READ | GENERIC_WRITE, 0, None, _OPEN_EXISTING if existing else _OPEN_ALWAYS,
                              _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT, None)
    if not handle or handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    retained = False
    try:
        info = _FileInformation()
        if not _K32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.attributes & (_REPARSE | _DIRECTORY) or info.links != 1:
            raise PermissionError("lifecycle lock is not an exclusive regular file")
        yield handle
    except LifecycleLockRetained:
        # Never hand over a possibly live coordinator's lock to another process.
        with _ACTIVE_GUARD:
            _RETAINED_HANDLES.append(handle)
        retained = True
        raise
    finally:
        if not retained:
            _K32.CloseHandle(handle)


def verify_lifecycle_root_acl(root: Path) -> None:
    """Prevent the service from replacing the directory containing its lock."""
    from .admin_auth import _path_access_is_protected, _REPLACE_CHILD_RIGHTS, _WINDOWS_INSTALLER_ANCESTOR
    admins = {'S-1-5-18', 'S-1-5-32-544'}
    # DELETE / WRITE_DAC / WRITE_OWNER / GENERIC_ALL; ordinary file creation is allowed.
    root_replacement_rights = 0x100D0000
    if (not _path_access_is_protected(root, admins, root_replacement_rights)
            or any(not _path_access_is_protected(parent, admins | {_WINDOWS_INSTALLER_ANCESTOR},
                                                 _REPLACE_CHILD_RIGHTS)
                   for parent in root.parents)):
        raise PermissionError('shared lifecycle root can be replaced')


@contextmanager
def transition_lifecycle(deployment: dict, config_dir: Path, *, desktop_sid: str, desktop_session: int):
    """Hold the same OS lock during an elevated bootstrap-to-shared transition.

    This guard does not publish configuration or prove that the named pipe has
    disappeared. The caller must first stop/wait for the child, then keep this
    guard and a first-instance pipe reservation until publication completes.
    """
    from .worktree_acl import _read_acl
    dep_id = deployment.get("deployment_id", "")
    sid = deployment.get("service_sid", "")
    root = Path(deployment.get("state_root", ""))
    config_dir = Path(config_dir)
    token = get_current_windows_token_identity()
    match = SIX_DEPLOYMENT_RE.fullmatch(str(dep_id))
    sid_pattern = r"S-1-5-21(?:-[0-9]+){4}"
    if (not match or not re.fullmatch(sid_pattern, str(sid))
            or not re.fullmatch(sid_pattern, str(desktop_sid)) or desktop_sid == sid
            or type(desktop_session) is not int or desktop_session < 1
            or deployment.get("service_sid_mode") != "token_user"
            or not root.is_absolute() or not config_dir.is_absolute()
            or root.name != "six-" + match[1].lower() + "-" + match[2]
            or root.parent.name != "TeamUpR9Six" + match[1].title() + "-" + match[2]
            or root.parent.parent.resolve() != Path("C:/ProgramData").resolve()
            or config_dir != root.parent / "private"
            or config_dir != Path(deployment.get("protected_config_root", ""))
            or not token.identity_complete or token.source != "windows_process_token"
            or token.user_sid != desktop_sid or token.integrity_level != "High"
            or token.session_id != desktop_session
            or token.elevated is not True or token.is_admin is not True
            or token.admin_group_enabled is not True or token.admin_group_deny_only is not False
            or token.ui_access is not False):
        raise PermissionError("shared transition token or deployment is invalid")
    for path in (root, config_dir, config_dir / "deployment.json"):
        if not verify_protected_path(path, service_sid=sid, private=True, exact_trust=True):
            raise PermissionError("shared transition path is not protected")
    verify_lifecycle_root_acl(root)
    lock = root / "coordinator.lifecycle.lock"
    if not lock.is_file():
        raise PermissionError("shared transition lock does not exist")
    trusted = {"S-1-5-18", "S-1-5-32-544", sid}
    with _exclusive_lock_handle(lock, existing=True) as handle:
        owner, _, entries = _read_acl(handle)
        if owner not in trusted or not entries or any(entry[0] not in trusted for entry in entries):
            raise PermissionError("shared transition lock ACL is not protected")
        yield


@contextmanager
def coordinator_lifecycle(deployment: dict, config_dir: Path):
    """Authenticate service and hold the protected lock before opening its ledger."""
    from .worktree_acl import _read_acl
    dep_id = deployment.get("deployment_id", "")
    sid = deployment.get("service_sid", "")
    root = Path(deployment.get("state_root", ""))
    config_dir = Path(config_dir)
    token = get_current_windows_token_identity()
    match = SIX_DEPLOYMENT_RE.fullmatch(str(dep_id))
    if (not match or not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", str(sid))
            or deployment.get("service_sid_mode") != "token_user"
            or not root.is_absolute() or not config_dir.is_absolute()
            or root.name != "six-" + match[1].lower() + "-" + match[2]
            or root.parent.name != "TeamUpR9Six" + match[1].title() + "-" + match[2]
            or root.parent.parent.resolve() != Path("C:/ProgramData").resolve()
            or config_dir != root.parent / "private"
            or config_dir != Path(deployment.get("protected_config_root", ""))
            or not token.identity_complete or token.source != "windows_process_token"
            or token.user_sid != sid or token.integrity_level != "Medium"
            or token.elevated is not False or token.is_admin is not False
            or token.admin_group_present or token.ui_access is not False):
        raise PermissionError("shared coordinator token or deployment is invalid")
    for path in (root, config_dir, config_dir / "deployment.json"):
        if not verify_protected_path(path, service_sid=sid, private=True, exact_trust=True):
            raise PermissionError("shared coordinator path is not protected")
    verify_lifecycle_root_acl(root)
    lock = root / "coordinator.lifecycle.lock"
    trusted = {"S-1-5-18", "S-1-5-32-544", sid}
    with _exclusive_lock_handle(lock) as handle:
        owner, _, entries = _read_acl(handle)
        if owner not in trusted or not entries or any(entry[0] not in trusted for entry in entries):
            raise PermissionError("lifecycle lock ACL is not protected")
        key = _lifecycle_key(deployment)
        with _ACTIVE_GUARD:
            if key in _ACTIVE:
                raise PermissionError("shared lifecycle is already active")
            _ACTIVE[key] = None
            _GENERATIONS[key] = object()
        try:
            yield
        finally:
            with _ACTIVE_GUARD:
                check = _ACTIVE.pop(key, None)
                generation = _GENERATIONS.pop(key, None)
                _PHASE_VERIFIED.pop(generation, None)
                active_connections = _CONNECTIONS.get(generation, 0)
                poisoned = generation in _POISONED
                _POISONED.discard(generation)
            if active_connections or poisoned:
                raise LifecycleLockRetained("shared coordinator has live store connections; lifecycle lock retained")
            if check is not None:
                try:
                    stopped = check() is True
                except Exception:
                    stopped = False
                if not stopped:
                    raise LifecycleLockRetained("shared coordinator shutdown is unverified; lifecycle lock retained")
