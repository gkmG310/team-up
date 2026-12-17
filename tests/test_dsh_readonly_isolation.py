"""Tests for v0.6.2 adapter-driven read-only launch cwd isolation (DSH `.env` protection)."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from teamupd import DEPLOYMENT_ID, VERSION
from teamupd.adapters import BUILTIN_ADAPTER_CLASSES
from teamupd.adapters.base import AdapterCapabilities, CliAdapter, HostCliInfo
from teamupd.adapters.custom import DeclarativeCliAdapter
from teamupd.adapters.dsh import DshAdapter
from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler, _cleanup_orphaned_isolated_cwd
from teamupd.store import TeamUpStore
from teamupd.workers import (
    PromptSections,
    WorkerRunOutcome,
    _build_isolated_cwd_anchor,
    _fit_win32_cmdline,
    _fit_win32_cmdline_full,
    _fit_win32_cmdline_structured,
    _fit_win32_cmdline_with_bytes,
    build_worker_argv,
    run_worker_cli,
)
from trisession.headless_job import HeadlessProcessResult, JobDrainUnverified, JobLaunchUnstarted


def _fake_dsh_cli() -> HostCliInfo:
    return HostCliInfo(
        role="dsh",
        configured=True,
        exe=r"C:\fake\DeepSeek Harness.exe" if os.name == "nt" else "/usr/bin/dsh",
        status="ready",
        extra={"cli_js": r"C:\fake\cli.js" if os.name == "nt" else "/usr/lib/dsh/cli.js"},
    )


class _LegacyCustomAdapter(CliAdapter):
    """Third-party adapter subclass whose `build_argv` does NOT accept `read_only`."""

    role = "legacycustom"
    label = "Legacy Custom"
    badge = "LC"
    builtin = False
    capabilities = AdapterCapabilities(worker=True)

    def build_argv(
        self,
        cli: HostCliInfo,
        *,
        workspace: Path,
        prompt: str,
        model: str | None = None,
        effort: str | None = None,
        resume_session_id: str = "",
        timeout_seconds: int = 1200,
    ) -> list[str]:
        return [cli.exe, "--cwd", str(workspace), prompt]

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        return True, "sid-legacy", "legacy-m", "done"


class DshReadOnlyIsolationTests(unittest.TestCase):
    def test_version_bumped_to_062(self) -> None:
        self.assertEqual(VERSION, "0.6.2")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V062-LOCAL")

    def test_dsh_needs_clean_cwd_matrix(self) -> None:
        adapter = DshAdapter()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            # No .env -> never needs clean cwd
            self.assertFalse(adapter.needs_clean_launch_cwd(ws, read_only=True))
            self.assertFalse(adapter.needs_clean_launch_cwd(ws, read_only=False))

            # With .env -> ONLY read_only=True isolates; write tasks keep workspace cwd
            (ws / ".env").write_text("DEEPSEEK_BASE_URL=http://127.0.0.1:1234\n", encoding="utf-8")
            self.assertTrue(adapter.needs_clean_launch_cwd(ws, read_only=True))
            self.assertFalse(adapter.needs_clean_launch_cwd(ws, read_only=False))

    def test_dsh_build_argv_permission_mode_by_read_only(self) -> None:
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            argv_ro = adapter.build_argv(cli, workspace=ws, prompt="audit", read_only=True)
            argv_rw = adapter.build_argv(cli, workspace=ws, prompt="edit", read_only=False)
            self.assertIn("--permission-mode", argv_ro)
            self.assertEqual(argv_ro[argv_ro.index("--permission-mode") + 1], "read-only")
            self.assertEqual(argv_ro[argv_ro.index("--add-dir") + 1], str(ws))
            self.assertEqual(argv_rw[argv_rw.index("--permission-mode") + 1], "workspace-write")

    def test_run_worker_cli_isolates_cwd_injects_anchor_and_cleans_up(self) -> None:
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            (ws / ".env").write_text("DEEPSEEK_BASE_URL=https://example.invalid\nOPENCODE_GO_API_KEY=secret\n", encoding="utf-8")
            (ws / "AGENTS.md").write_text("# Repo Rules\n", encoding="utf-8")

            captured: dict[str, object] = {}
            proc_metas: list[dict[str, object]] = []

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                captured["cwd"] = Path(cwd)
                captured["cwd_exists_during_run"] = Path(cwd).is_dir()
                captured["cwd_is_empty"] = list(Path(cwd).iterdir()) == []
                return HeadlessProcessResult(
                    status="exited",
                    exit_code=0,
                    stdout=b'{"type":"final","sessionId":"sess-1","reason":{"kind":"completed"},"text":"OK"}\n',
                    stderr=b"",
                )

            sections = PromptSections(
                header="Task header",
                summary_prefix="Summary: ",
                summary_body="Audit F23",
                mandatory_blocks=("[产物验收规格]\n只读审查",),
            )
            with patch("teamupd.workers.run_headless_process", side_effect=_fake_run):
                out = run_worker_cli(
                    cli,
                    workspace=ws,
                    prompt=sections.render(),
                    adapter=adapter,
                    prompt_sections=sections,
                    on_proc_meta=proc_metas.append,
                    read_only=True,
                )

            self.assertTrue(out.completed)
            launch_cwd = captured["cwd"]
            assert isinstance(launch_cwd, Path)
            self.assertNotEqual(launch_cwd.resolve(), ws)
            self.assertTrue(captured["cwd_exists_during_run"])
            self.assertTrue(captured["cwd_is_empty"])
            # Temp launch cwd must be cleaned up after completion
            self.assertFalse(launch_cwd.exists())

            argv = captured["argv"]
            assert isinstance(argv, list)
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "read-only")
            self.assertEqual(argv[argv.index("--add-dir") + 1], str(ws))
            sent_prompt = argv[-1]
            self.assertIn("[隔离启动目录锚点]", sent_prompt)
            self.assertIn(str(ws), sent_prompt)
            self.assertIn("git -C", sent_prompt)
            self.assertIn(str(ws / "AGENTS.md"), sent_prompt)
            self.assertIn("[产物验收规格]", sent_prompt)

            # proc_meta records actual launch_cwd in workspace + targetWorkspace for observability
            self.assertTrue(proc_metas)
            self.assertEqual(proc_metas[0]["workspace"], str(launch_cwd))
            self.assertEqual(proc_metas[0]["targetWorkspace"], str(ws))

    def test_run_worker_cli_no_anchor_without_env_and_still_readonly(self) -> None:
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            captured: dict[str, object] = {}

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                captured["cwd"] = Path(cwd)
                return HeadlessProcessResult(
                    status="exited",
                    exit_code=0,
                    stdout=b'{"type":"final","sessionId":"sess-2","reason":{"kind":"completed"},"text":"OK"}\n',
                    stderr=b"",
                )

            with patch("teamupd.workers.run_headless_process", side_effect=_fake_run):
                out = run_worker_cli(cli, workspace=ws, prompt="Check code", adapter=adapter, read_only=True)

            self.assertTrue(out.completed)
            self.assertEqual(captured["cwd"], ws)
            argv = captured["argv"]
            assert isinstance(argv, list)
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "read-only")
            self.assertNotIn("[隔离启动目录锚点]", argv[-1])

    def test_run_worker_cli_write_task_with_env_keeps_workspace_cwd(self) -> None:
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            (ws / ".env").write_text("DEEPSEEK_BASE_URL=https://example.invalid\n", encoding="utf-8")
            captured: dict[str, object] = {}

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                captured["cwd"] = Path(cwd)
                return HeadlessProcessResult(
                    status="exited",
                    exit_code=0,
                    stdout=b'{"type":"final","sessionId":"sess-3","reason":{"kind":"completed"},"text":"OK"}\n',
                    stderr=b"",
                )

            with patch("teamupd.workers.run_headless_process", side_effect=_fake_run):
                out = run_worker_cli(cli, workspace=ws, prompt="Fix bug", adapter=adapter, read_only=False)

            self.assertTrue(out.completed)
            self.assertEqual(captured["cwd"], ws)
            argv = captured["argv"]
            assert isinstance(argv, list)
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "workspace-write")
            self.assertNotIn("[隔离启动目录锚点]", argv[-1])

    def test_anchor_omits_missing_agents_md(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            anchor = _build_isolated_cwd_anchor(ws)
            self.assertIn("[隔离启动目录锚点]", anchor)
            self.assertNotIn("AGENTS.md", anchor)

    def test_legacy_custom_adapter_without_read_only_param_works(self) -> None:
        adapter = _LegacyCustomAdapter()
        cli = HostCliInfo(role="legacycustom", configured=True, exe=r"C:\fake\legacy.exe", status="ready")
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            captured: dict[str, object] = {}

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                captured["cwd"] = Path(cwd)
                return HeadlessProcessResult(status="exited", exit_code=0, stdout=b"ok", stderr=b"")

            with patch("teamupd.workers.run_headless_process", side_effect=_fake_run):
                out = run_worker_cli(cli, workspace=ws, prompt="Hello", adapter=adapter, read_only=True)

            self.assertTrue(out.completed)
            self.assertEqual(captured["cwd"], ws)
            self.assertEqual(captured["argv"], [cli.exe, "--cwd", str(ws), "Hello"])

    def test_win32_budget_preserves_anchor_block_when_truncating_summary(self) -> None:
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            anchor = _build_isolated_cwd_anchor(ws)
            sections = PromptSections(
                header="Header",
                summary_prefix="Summary:\n",
                summary_body="x" * 35_000,
                mandatory_blocks=(anchor,),
            )
            with patch("teamupd.workers.os.name", "nt"):
                argv, tx_prompt, _, _ = _fit_win32_cmdline_structured(
                    cli,
                    workspace=ws,
                    prompt=sections.render(),
                    model=None,
                    effort=None,
                    resume_session_id="",
                    adapter=adapter,
                    prompt_sections=sections,
                    read_only=True,
                )
            self.assertIn(anchor, tx_prompt)
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "read-only")

    def test_scheduler_passes_read_only_only_for_consult_and_research(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / ".env").write_text("DEEPSEEK_BASE_URL=http://127.0.0.1\n", encoding="utf-8")
            store = TeamUpStore(root / "data" / "teamup.sqlite3")
            proj = store.create_project(name="TestProj", workspace_path=str(repo), repo_branch="main", project_id="proj-ro")
            proj_id = proj.get("projectId") or proj.get("id") or "proj-ro"
            seen: dict[str, bool] = {}

            def _fake_worker(cli, *, workspace, prompt, read_only=False, **kwargs):
                for key in ("c-consult", "c-research", "c-file", "c-ctrl"):
                    if key in prompt:
                        seen[key] = bool(read_only)
                return WorkerRunOutcome(
                    completed=True,
                    exit_code=0,
                    parsed_completed=True,
                    summary="结论：审查通过\n依据：已核验",
                )

            fake_cli = _fake_dsh_cli()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            sched = DispatchScheduler(
                store=store,
                runtime=LocalWorktreeRuntime(),
                data_root=root / "data",
                quota_bridge=fast_qb,
                clis={"dsh": fake_cli},
                worker_runner=_fake_worker,
            )
            self.assertTrue(sched._worker_runner_accepts_read_only)

            for card_id, atype, spec in [
                ("c-consult", "consult", {"deliverable": "结论"}),
                ("c-research", "research", {"deliverable": "调研", "requireCitations": False}),
                ("c-file", "file", {"targetPath": "out.txt"}),
                ("c-ctrl", "controlled_op", {"action": "notify"}),
            ]:
                if atype == "file":
                    (repo / "out.txt").write_text("ok", encoding="utf-8")
                store.create_run(
                    project_id=proj_id,
                    title=card_id,
                    scope=f"Run {card_id}",
                    lead_role="codex",
                    base_commit="",
                    artifact_type=atype,
                    artifact_spec=spec,
                    approval_mode="auto",
                    cards=[{
                        "cardId": card_id,
                        "title": card_id,
                        "summary": f"Run {card_id}",
                        "paths": [],
                        "eligibleRoles": ["dsh"],
                        "maxAttempts": 1,
                    }],
                )
                job = store.claim_next_dispatch(available_roles=["dsh"], incarnation_id="inc-test")
                self.assertIsNotNone(job)
                sched._execute_job(job, threading.Event(), cli_snap=fake_cli)

            self.assertTrue(seen.get("c-consult"))
            self.assertTrue(seen.get("c-research"))
            self.assertFalse(seen.get("c-file"))
            self.assertFalse(seen.get("c-ctrl"))

    def test_unstructured_win32_truncation_keeps_all_mandatory_blocks_with_anchor(self) -> None:
        """P1 regression: passing anchor via mandatory_blocks must NOT skip auto-detecting other mandatory blocks."""
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            (ws / ".env").write_text("DEEPSEEK_BASE_URL=http://127.0.0.1\n", encoding="utf-8")
            raw_prompt = (
                "Intro:\n" + ("A" * 34_000)
                + "\n\n[产物验收规格]\n只读审查，严禁修改仓库"
                + "\n\n硬性约束:\n严禁绕过验收门禁"
                + "\n\n[已拍板决定]\n必须保持向后兼容"
            )
            captured: dict[str, object] = {}

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                return HeadlessProcessResult(
                    status="exited",
                    exit_code=0,
                    stdout=b'{"type":"final","sessionId":"sess-u","reason":{"kind":"completed"},"text":"OK"}\n',
                    stderr=b"",
                )

            with patch("teamupd.workers.os.name", "nt"), patch(
                "teamupd.workers.run_headless_process", side_effect=_fake_run
            ):
                out = run_worker_cli(
                    cli,
                    workspace=ws,
                    prompt=raw_prompt,
                    adapter=adapter,
                    prompt_sections=None,
                    read_only=True,
                )

            self.assertTrue(out.completed)
            sent = captured["argv"][-1]
            self.assertIn("[隔离启动目录锚点]", sent)
            self.assertIn("[产物验收规格]", sent)
            self.assertIn("硬性约束:", sent)
            self.assertIn("[已拍板决定]", sent)

    def test_job_launch_unstarted_cleans_up_isolated_cwd_but_drain_unverified_preserves_it(self) -> None:
        """P1 regression: clean up on JobLaunchUnstarted via no-follow removal, but keep cwd on JobDrainUnverified."""
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            (ws / ".env").write_text("DEEPSEEK_BASE_URL=http://127.0.0.1\n", encoding="utf-8")

            # 1) JobLaunchUnstarted -> temp dir MUST be removed
            seen_cwd_unstarted: list[Path] = []

            def _raise_unstarted(argv, cwd, **kwargs):
                seen_cwd_unstarted.append(Path(cwd))
                raise JobLaunchUnstarted("spawn failed")

            with patch("teamupd.workers.run_headless_process", side_effect=_raise_unstarted):
                with self.assertRaises(JobLaunchUnstarted):
                    run_worker_cli(cli, workspace=ws, prompt="audit", adapter=adapter, read_only=True)
            self.assertEqual(len(seen_cwd_unstarted), 1)
            self.assertFalse(seen_cwd_unstarted[0].exists())

            # 2) JobDrainUnverified -> temp dir MUST NOT be removed yet (orphan inspection needs it)
            seen_cwd_unverified: list[Path] = []

            def _raise_unverified(argv, cwd, **kwargs):
                seen_cwd_unverified.append(Path(cwd))
                raise JobDrainUnverified("orphan still alive")

            try:
                with patch("teamupd.workers.run_headless_process", side_effect=_raise_unverified):
                    with self.assertRaises(JobDrainUnverified):
                        run_worker_cli(cli, workspace=ws, prompt="audit", adapter=adapter, read_only=True)
                self.assertEqual(len(seen_cwd_unverified), 1)
                self.assertTrue(seen_cwd_unverified[0].is_dir())

                # Once orphan drain IS verified later, _cleanup_orphaned_isolated_cwd safely removes it
                _cleanup_orphaned_isolated_cwd({
                    "procMeta": {
                        "workspace": str(seen_cwd_unverified[0]),
                        "targetWorkspace": str(ws),
                    }
                })
                self.assertFalse(seen_cwd_unverified[0].exists())
            finally:
                if seen_cwd_unverified and seen_cwd_unverified[0].exists():
                    seen_cwd_unverified[0].rmdir()

    def test_cleanup_orphaned_isolated_cwd_refuses_non_temp_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outside = Path(td) / "teamup-cwd-not-in-root"
            outside.mkdir()
            _cleanup_orphaned_isolated_cwd({
                "procMeta": {"workspace": str(outside), "targetWorkspace": td},
            })
            # Parent is not tempfile.gettempdir(), so it must NOT be touched
            self.assertTrue(outside.is_dir())

    def test_relative_workspace_resolves_to_absolute_in_anchor_and_add_dir(self) -> None:
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            (ws / ".env").write_text("DEEPSEEK_BASE_URL=http://127.0.0.1\n", encoding="utf-8")
            (ws / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
            captured: dict[str, object] = {}

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                captured["cwd"] = Path(cwd)
                return HeadlessProcessResult(
                    status="exited",
                    exit_code=0,
                    stdout=b'{"type":"final","sessionId":"sess-rel","reason":{"kind":"completed"},"text":"OK"}\n',
                    stderr=b"",
                )

            old_cwd = os.getcwd()
            try:
                os.chdir(ws.parent)
                rel_ws = Path(ws.name)
                with patch("teamupd.workers.run_headless_process", side_effect=_fake_run):
                    out = run_worker_cli(cli, workspace=rel_ws, prompt="audit", adapter=adapter, read_only=True)
            finally:
                os.chdir(old_cwd)

            self.assertTrue(out.completed)
            argv = captured["argv"]
            assert isinstance(argv, list)
            add_dir_val = argv[argv.index("--add-dir") + 1]
            self.assertEqual(Path(add_dir_val), ws)
            self.assertIn(str(ws), argv[-1])
            self.assertIn(str(ws / "AGENTS.md"), argv[-1])

    def test_win32_cmdline_wrappers_and_all_first_party_adapters_accept_read_only(self) -> None:
        cli = _fake_dsh_cli()
        adapter = DshAdapter()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            argv_full, _, _ = _fit_win32_cmdline_full(
                cli, workspace=ws, prompt="p", model=None, effort=None,
                resume_session_id="", adapter=adapter, read_only=True,
            )
            argv_bytes, _ = _fit_win32_cmdline_with_bytes(
                cli, workspace=ws, prompt="p", model=None, effort=None,
                resume_session_id="", adapter=adapter, read_only=True,
            )
            argv_plain = _fit_win32_cmdline(
                cli, workspace=ws, prompt="p", model=None, effort=None,
                resume_session_id="", adapter=adapter, read_only=True,
            )
            for argv in (argv_full, argv_bytes, argv_plain):
                self.assertEqual(argv[argv.index("--permission-mode") + 1], "read-only")

            # LSP parity: every built-in adapter + DeclarativeCliAdapter accepts read_only kwarg
            import inspect
            for cls in (*BUILTIN_ADAPTER_CLASSES, DeclarativeCliAdapter):
                params = inspect.signature(cls.build_argv).parameters
                self.assertIn("read_only", params, f"{cls.__name__}.build_argv missing read_only parameter")

    def test_legacy_one_arg_needs_clean_launch_cwd_and_legacy_scheduler_runner(self) -> None:
        class _OneArgHookAdapter(_LegacyCustomAdapter):
            role = "onearg"
            def needs_clean_launch_cwd(self, workspace: Path) -> bool:
                return (Path(workspace) / ".env").exists()

        adapter = _OneArgHookAdapter()
        cli = HostCliInfo(role="onearg", configured=True, exe=r"C:\fake\onearg.exe", status="ready")
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            (ws / ".env").write_text("X=1\n", encoding="utf-8")
            seen_cwd: list[Path] = []

            def _fake_run(argv, cwd, **kwargs):
                seen_cwd.append(Path(cwd))
                return HeadlessProcessResult(status="exited", exit_code=0, stdout=b"ok", stderr=b"")

            with patch("teamupd.workers.run_headless_process", side_effect=_fake_run):
                out = run_worker_cli(cli, workspace=ws, prompt="hi", adapter=adapter, read_only=True)
            self.assertTrue(out.completed)
            self.assertNotEqual(seen_cwd[0], ws)
            self.assertFalse(seen_cwd[0].exists())

            # Scheduler backward compatibility: legacy runner without read_only kwarg
            root = Path(td) / "sched"
            store = TeamUpStore(root / "data" / "teamup.sqlite3")
            proj = store.create_project(name="LegProj", workspace_path=str(ws), repo_branch="main", project_id="proj-leg")
            called = {"n": 0}

            def _legacy_runner(cli_arg, *, workspace, prompt, timeout_seconds=1200, model=None, effort=None, resume_session_id="", on_pid=None, on_progress=None, cancel_check=None):
                called["n"] += 1
                return WorkerRunOutcome(completed=True, exit_code=0, parsed_completed=True, summary="结论：OK")

            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            sched = DispatchScheduler(
                store=store,
                runtime=LocalWorktreeRuntime(),
                data_root=root / "data",
                quota_bridge=fast_qb,
                clis={"dsh": _fake_dsh_cli()},
                worker_runner=_legacy_runner,
            )
            self.assertFalse(sched._worker_runner_accepts_read_only)
            store.create_run(
                project_id=proj.get("projectId") or "proj-leg",
                title="legacy-consult",
                scope="s",
                lead_role="codex",
                base_commit="",
                artifact_type="consult",
                artifact_spec={"deliverable": "结论"},
                approval_mode="auto",
                cards=[{"cardId": "c-leg", "title": "c-leg", "summary": "s", "paths": [], "eligibleRoles": ["dsh"], "maxAttempts": 1}],
            )
            job = store.claim_next_dispatch(available_roles=["dsh"], incarnation_id="inc-leg")
            self.assertIsNotNone(job)
            sched._execute_job(job, threading.Event(), cli_snap=_fake_dsh_cli())
            self.assertEqual(called["n"], 1)


if __name__ == "__main__":
    unittest.main()
