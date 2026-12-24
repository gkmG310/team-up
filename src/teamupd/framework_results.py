"""Framework-owned results for explicitly requested, trusted local Python tests.

This is a library entry point, not a sandbox or a remote command handler. The
test process runs with the caller's permissions. No log or serialized check
can be imported as a successful run. Do not use this to run untrusted code.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, NamedTuple
import unittest


class _Counts(NamedTuple):
    passed: int
    failed: int
    errors: int
    skipped: int
    unexpected: int


class _UnittestResult(unittest.TextTestResult):
    successes = 0
    _current_test = None
    _passed = False
    _disqualified = False

    def startTest(self, test):
        self._current_test = test
        self._passed = False
        self._disqualified = False
        super().startTest(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        if not self._disqualified:
            self._passed = True

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is None:
            if not self._disqualified:
                self._passed = True
        elif not issubclass(err[0], unittest.SkipTest):
            self._disqualified = True
            self._passed = False

    def addSkip(self, test, reason):
        if test is self._current_test:
            self._disqualified = True
            self._passed = False
        super().addSkip(test, reason)

    def addFailure(self, test, err):
        self._disqualified = True
        self._passed = False
        super().addFailure(test, err)

    def addError(self, test, err):
        self._disqualified = True
        self._passed = False
        super().addError(test, err)

    def addExpectedFailure(self, test, err):
        self._disqualified = True
        self._passed = False
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test):
        self._disqualified = True
        self._passed = False
        super().addUnexpectedSuccess(test)

    def stopTest(self, test):
        # One method may report N successful subtests and then addSuccess.
        if self._passed and not self._disqualified:
            self.successes += 1
        self._current_test = None
        super().stopTest(test)


class _Runner(unittest.TextTestRunner):
    resultclass = _UnittestResult
    last_result = None

    def _makeResult(self):
        result = super()._makeResult()
        type(self).last_result = result
        return result


def _unittest(args: list[str]) -> tuple[int, _Counts | None, str]:
    _Runner.last_result = None
    try:
        program = unittest.main(module=None, argv=["unittest", *args], testRunner=_Runner, exit=False)
    except KeyboardInterrupt:
        r = _Runner.last_result
        if r is not None and not r.wasSuccessful():
            counts = _Counts(
                r.successes, len(r.failures), len(r.errors),
                len(r.skipped) + len(r.expectedFailures), len(r.unexpectedSuccesses),
            )
            return 1, counts, "completed"
        return 2, None, "interrupted"
    r = program.result
    if r.shouldStop and r.wasSuccessful():
        return 2, None, "interrupted"
    code = int(not r.wasSuccessful())
    counts = _Counts(
        r.successes, len(r.failures), len(r.errors),
        len(r.skipped) + len(r.expectedFailures), len(r.unexpectedSuccesses),
    )
    return code, counts, "completed"


class _PytestEvents:
    """Record outcomes, not display symbols or counts inferred from collection."""

    def __init__(self):
        self.passed = self.failed = self.errors = self.skipped = self.unexpected = 0
        self.subtests: dict[str, bool] = {}
        self.finished = False
        self.interrupted = False

    def pytest_keyboard_interrupt(self, excinfo):
        self.interrupted = True

    def pytest_internalerror(self, excrepr, excinfo=None):
        self.errors += 1

    def pytest_collectreport(self, report):
        if report.failed:
            self.errors += 1
        elif report.skipped:
            self.skipped += 1

    def pytest_runtest_logreport(self, report):
        sub = hasattr(report, "context") and report.when == "call"
        if sub:
            # pytest 9 also emits a passed parent for all-skipped subtests.
            self.subtests.setdefault(report.nodeid, False)
        if report.failed:
            if report.when == "call":
                self.failed += 1
            else:
                self.errors += 1
        elif report.skipped:
            self.skipped += 1
        elif report.when == "call" and report.passed:
            if hasattr(report, "wasxfail"):
                if not sub:
                    self.unexpected += 1
            elif sub:
                self.subtests[report.nodeid] = True
            elif self.subtests.get(report.nodeid, True):
                self.passed += 1
        if report.when == "teardown":
            self.subtests.pop(report.nodeid, None)

    def pytest_sessionfinish(self, session, exitstatus):
        self.finished = True
        if session.testsfailed and not (self.failed or self.errors):
            self.errors += 1


def _pytest(args: list[str]) -> tuple[int, _Counts | None, str]:
    import pytest

    events = _PytestEvents()
    code = int(pytest.main(args, plugins=[events]))
    has_failures = bool(events.failed or events.errors or events.unexpected)
    if not events.finished or (events.interrupted and not has_failures):
        return code, None, "interrupted"
    counts = _Counts(events.passed, events.failed, events.errors, events.skipped, events.unexpected)
    return code, counts, "completed"


def _main() -> int:
    # Remove the private channel from the framework's CLI before loading tests.
    _, destination, nonce, framework, *args = sys.argv
    sys.argv[:] = [framework, *args]
    if not sys.flags.safe_path:
        script_dir = Path(__file__).resolve().parent
        if sys.path and sys.path[0] and Path(sys.path[0]).resolve() == script_dir:
            sys.path[0] = os.getcwd()
    code, counts, receipt_state = {"unittest": _unittest, "pytest": _pytest}[framework](args)
    if receipt_state == "completed" and counts is not None:
        with open(destination, "xb") as out:
            out.write(json.dumps([nonce, framework, code, counts]).encode("ascii"))
    elif receipt_state == "interrupted":
        with open(destination, "xb") as out:
            out.write(json.dumps([nonce, framework, code, "interrupted"]).encode("ascii"))
    return code


@dataclass(frozen=True, slots=True)
class _FrameworkCheck(Mapping[str, Any]):
    """One immutable result. A copied dict has no authority to promote L2."""
    argv: tuple[str, ...]
    status: str
    exit_code: int | None
    counts: _Counts | None
    stdout: str = field(repr=False)
    stderr: str = field(repr=False)
    receipt_state: str = "missing"

    def __iter__(self) -> Iterator[str]:
        return iter(("argv", "name", "exitCode", "stdout", "stderr"))

    def __len__(self) -> int:
        return 5

    def __getitem__(self, key: str) -> Any:
        if key == "name":
            return self.argv[3]
        if key == "exitCode":
            return self.exit_code
        if key in ("argv", "stdout", "stderr"):
            return getattr(self, key)
        raise KeyError(key)


def _read_receipt(path: Path, nonce: str, framework: str, exit_code: int) -> tuple[str, _Counts | None]:
    import stat

    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 1024
                or getattr(info, "st_file_attributes", 0) & 0x400):
            return "missing", None
        with path.open("rb") as f:
            payload = json.loads(f.read(1025).decode("ascii"))
        if not isinstance(payload, list) or len(payload) != 4:
            return "missing", None
        token, name, code, body = payload
        if token != nonce or name != framework or type(code) is not int or code != exit_code:
            return "missing", None
        if body == "interrupted":
            return "interrupted", None
        if (not isinstance(body, list) or len(body) != len(_Counts._fields)
                or not all(type(n) is int and n >= 0 for n in body)):
            return "missing", None
        return "completed", _Counts(*body)
    except (OSError, ValueError, RecursionError):
        return "missing", None


def _read_counts(path: Path, nonce: str, framework: str, exit_code: int) -> _Counts | None:
    _, counts = _read_receipt(path, nonce, framework, exit_code)
    return counts


def run_python_test_check(
    framework: str, args: Sequence[str], *, cwd: Path, timeout: float = 180,
    env: Mapping[str, str] | None = None,
) -> _FrameworkCheck:
    """Run one trusted local suite once. Pass the returned object directly to checks.

    argv describes the logical module invocation. The child uses the fixed runner
    in this file to register hooks. It never executes an argv supplied as evidence.
    """
    from trisession.headless_job import run_headless_process

    if framework not in ("pytest", "unittest") or not (
        isinstance(args, Sequence) and not isinstance(args, (str, bytes, bytearray))
    ):
        raise ValueError("unsupported_test_command")
    from . import resolve_python_executable
    py_exe = resolve_python_executable()
    argv = (py_exe, "-B", "-m", framework, *args)
    if not all(isinstance(a, str) and a.strip() and "\x00" not in a for a in argv):
        raise ValueError("invalid_test_argument")
    child_env = dict(os.environ if env is None else env)
    child_env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    with tempfile.TemporaryDirectory(prefix="teamup-check-") as td:
        path = Path(td).resolve() / "result"
        nonce = os.urandom(16).hex()
        proc = run_headless_process(
            [py_exe, "-B", str(Path(__file__).resolve()), str(path), nonce, *argv[3:]],
            Path(cwd).resolve(strict=True), timeout=timeout, env=child_env,
        )
        receipt_state = "missing"
        counts = None
        if proc.status == "exited" and type(proc.exit_code) is int:
            receipt_state, counts = _read_receipt(path, nonce, framework, proc.exit_code)
        return _FrameworkCheck(
            argv, proc.status, proc.exit_code, counts,
            proc.stdout.decode("utf8", "replace"), proc.stderr.decode("utf8", "replace"),
            receipt_state=receipt_state,
        )


if __name__ == "__main__":
    raise SystemExit(_main())
