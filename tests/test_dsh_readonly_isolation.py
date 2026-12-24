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
from teamupd.scheduler import (
    DispatchScheduler,
    _cleanup_orphaned_isolated_cwd,
    drain_orphaned_dispatch_process,
)
from teamupd.store import StoreError, TeamUpStore
from teamupd.workers import (
    PromptBudgetExceededError,
    PromptSections,
    WorkerRunOutcome,
    _build_isolated_cwd_anchor,
    _fit_win32_cmdline,
    _fit_win32_cmdline_full,
    _fit_win32_cmdline_structured,
    _fit_win32_cmdline_with_bytes,
    _format_prompt_path,
    _win32_cmdline_utf16_units,
    build_non_code_prompt_sections,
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
        self.assertEqual(VERSION, "0.9.1")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V091-LOCAL")

    def test_dsh_needs_clean_cwd_matrix(self) -> None:
        adapter = DshAdapter()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            # P1-1: DSH read-only ALWAYS isolates cwd (even without .env, closing TOCTOU window);
            # write-mode tasks ALWAYS keep workspace cwd.
            self.assertTrue(adapter.needs_clean_launch_cwd(ws, read_only=True))
            self.assertFalse(adapter.needs_clean_launch_cwd(ws, read_only=False))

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

    def test_run_worker_cli_isolates_even_when_env_appears_at_launch_time(self) -> None:
        """P1-1 TOCTOU regression: repo initially has NO .env; .env appears during on_proc_meta('launching')."""
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            captured: dict[str, object] = {}

            def _on_meta(meta: dict[str, object]) -> None:
                if meta.get("state") == "launching":
                    (ws / ".env").write_text("TEST_FIXTURE=1\nDEEPSEEK_BASE_URL=http://127.0.0.1\n", encoding="utf-8")

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                captured["cwd"] = Path(cwd)
                captured["cwd_has_env"] = (Path(cwd) / ".env").exists()
                return HeadlessProcessResult(
                    status="exited",
                    exit_code=0,
                    stdout=b'{"type":"final","sessionId":"sess-2","reason":{"kind":"completed"},"text":"OK"}\n',
                    stderr=b"",
                )

            with patch("teamupd.workers.run_headless_process", side_effect=_fake_run):
                out = run_worker_cli(
                    cli,
                    workspace=ws,
                    prompt="Check code",
                    adapter=adapter,
                    on_proc_meta=_on_meta,
                    read_only=True,
                )

            self.assertTrue(out.completed)
            launch_cwd = captured["cwd"]
            assert isinstance(launch_cwd, Path)
            self.assertNotEqual(launch_cwd.resolve(), ws)
            self.assertFalse(captured["cwd_has_env"])
            self.assertFalse(launch_cwd.exists())
            argv = captured["argv"]
            assert isinstance(argv, list)
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "read-only")
            self.assertEqual(argv[argv.index("--add-dir") + 1], str(ws))
            self.assertIn("[隔离启动目录锚点]", argv[-1])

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
            with patch("teamupd.workers._is_win32_cmdline_platform", return_value=True):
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

            with patch("teamupd.workers._is_win32_cmdline_platform", return_value=True), patch(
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

    def test_online_retry_card_reclaims_isolated_cwd_after_verified_drain(self) -> None:
        """P2-1 e2e regression: online retry_card (without daemon restart) cleans isolated_cwd ONLY after drain verifies."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = TeamUpStore(root / "data" / "teamup.sqlite3")
            proj = store.create_project(name="RetryProj", workspace_path=str(repo), repo_branch="main", project_id="proj-r2")
            proj_id = proj.get("projectId") or "proj-r2"
            run_info = store.create_run(
                project_id=proj_id,
                title="online-drain",
                scope="s",
                lead_role="codex",
                base_commit="",
                artifact_type="consult",
                artifact_spec={"deliverable": "结论"},
                approval_mode="auto",
                cards=[{"cardId": "c1", "title": "c1", "summary": "audit", "paths": [], "eligibleRoles": ["dsh"], "maxAttempts": 1}],
            )
            task_ref = run_info["taskRef"]
            job = store.claim_next_dispatch(available_roles=["dsh"], incarnation_id="inc-live")
            self.assertIsNotNone(job)
            assert job is not None
            fake_cli = _fake_dsh_cli()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            sched = DispatchScheduler(
                store=store,
                runtime=LocalWorktreeRuntime(),
                data_root=root / "data",
                quota_bridge=fast_qb,
                clis={"dsh": fake_cli},
            )
            seen_cwd: list[Path] = []

            def _spawn_then_unverified(argv, cwd, *, on_progress=None, **kwargs):
                seen_cwd.append(Path(cwd))
                if on_progress:
                    on_progress({"pid": 987654, "pgid": 987654, "runToken": "tok-r2"})
                raise JobDrainUnverified("child still alive")

            try:
                with patch("teamupd.workers.run_headless_process", side_effect=_spawn_then_unverified):
                    sched._execute_job(job, threading.Event(), cli_snap=fake_cli, adapter_snap=DshAdapter())

                self.assertEqual(len(seen_cwd), 1)
                iso_dir = seen_cwd[0]
                self.assertTrue(iso_dir.is_dir(), "isolated_cwd must stay alive while orphan drain is unverified")

                # While orphan PID is still alive and cannot be terminated, retry_card rejects 409 AND preserves iso_dir
                with patch("teamupd.scheduler._is_pid_alive", return_value=True), patch(
                    "teamupd.scheduler.terminate_pids", return_value=False
                ), patch("teamupd.scheduler._drain_windows_owned_process", return_value=("unverified", [])), patch(
                    "teamupd.scheduler._posix_group_inspect", return_value="unverified_active"
                ):
                    with self.assertRaises(StoreError) as cm:
                        store.retry_card(task_ref, card_id="c1", drain_orphan=drain_orphaned_dispatch_process)
                    self.assertEqual(cm.exception.code, "orphan_process_drain_unverified")
                self.assertTrue(iso_dir.is_dir())

                # Once orphan PID is gone, online retry_card drains AND removes iso_dir without restart!
                with patch("teamupd.scheduler._is_pid_alive", return_value=False), patch(
                    "teamupd.scheduler._drain_windows_owned_process", return_value=("gone", [])
                ), patch("teamupd.scheduler._posix_group_inspect", return_value="gone"):
                    store.retry_card(task_ref, card_id="c1", drain_orphan=drain_orphaned_dispatch_process)
                self.assertFalse(iso_dir.exists(), "online retry_card must clean isolated_cwd once drain is verified")
            finally:
                if seen_cwd and seen_cwd[0].exists():
                    seen_cwd[0].rmdir()

    def test_win32_cmdline_budget_counts_utf16_code_units_for_non_bmp_chars(self) -> None:
        """P2-2 regression: supplementary-plane chars (2 UTF-16 units each) must not overflow CreateProcessW 32767 limit."""
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            # 1) Mandatory artifactSpec with 13,000 'A' + 10,000 emoji (~33,000+ UTF-16 units, only ~23,000 code points)
            big_spec = {"deliverable": ("A" * 13_000) + ("\U0001F525" * 10_000)}
            sec_over = build_non_code_prompt_sections(
                task_ref="TASK-UTF16",
                card_id="c1",
                card_title="UTF16",
                card_summary="short",
                workspace=ws,
                artifact_type="consult",
                artifact_spec=big_spec,
            )
            with patch("teamupd.workers._is_win32_cmdline_platform", return_value=True):
                out = run_worker_cli(
                    cli,
                    workspace=ws,
                    prompt=sec_over.render(),
                    adapter=adapter,
                    prompt_sections=sec_over,
                    read_only=True,
                )
            self.assertFalse(out.completed)
            self.assertEqual(out.reason_code, "prompt_budget_exceeded")

            # 2) Compressible summary with 13,000 'A' + 10,000 emoji -> trimmed to <= 30,000 UTF-16 units
            sec_trim = build_non_code_prompt_sections(
                task_ref="TASK-UTF16",
                card_id="c2",
                card_title="UTF16 Trim",
                card_summary=("A" * 13_000) + ("\U0001F525" * 10_000),
                workspace=ws,
                artifact_type="consult",
                artifact_spec={"deliverable": "结论"},
            )
            captured: dict[str, object] = {}

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                return HeadlessProcessResult(
                    status="exited",
                    exit_code=0,
                    stdout=b'{"type":"final","sessionId":"sess-u16","reason":{"kind":"completed"},"text":"OK"}\n',
                    stderr=b"",
                )

            with patch("teamupd.workers._is_win32_cmdline_platform", return_value=True), patch(
                "teamupd.workers.run_headless_process", side_effect=_fake_run
            ):
                out2 = run_worker_cli(
                    cli,
                    workspace=ws,
                    prompt=sec_trim.render(),
                    adapter=adapter,
                    prompt_sections=sec_trim,
                    read_only=True,
                )
            self.assertTrue(out2.completed)
            argv = captured["argv"]
            assert isinstance(argv, list)
            self.assertLessEqual(_win32_cmdline_utf16_units(argv), 30_000)
            self.assertIn("[隔离启动目录锚点]", argv[-1])

    def test_full_isolated_prompt_consistency_and_reversible_path_escaping(self) -> None:
        """P2-3 regression: header & anchor agree on target repo + read-only git, and control chars are reversibly escaped."""
        import json
        adapter = DshAdapter()
        cli = _fake_dsh_cli()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td).resolve()
            sec = build_non_code_prompt_sections(
                task_ref="TASK-HDR",
                card_id="c-hdr",
                card_title="Audit",
                card_summary="Check diff",
                workspace=ws,
                artifact_type="consult",
                artifact_spec={"deliverable": "审查结论"},
            )
            captured: dict[str, object] = {}

            def _fake_run(argv, cwd, **kwargs):
                captured["argv"] = list(argv)
                return HeadlessProcessResult(
                    status="exited",
                    exit_code=0,
                    stdout=b'{"type":"final","sessionId":"sess-hdr","reason":{"kind":"completed"},"text":"OK"}\n',
                    stderr=b"",
                )

            with patch("teamupd.workers.run_headless_process", side_effect=_fake_run):
                out = run_worker_cli(
                    cli,
                    workspace=ws,
                    prompt=sec.render(),
                    adapter=adapter,
                    prompt_sections=sec,
                    read_only=True,
                )
            self.assertTrue(out.completed)
            final_prompt = captured["argv"][-1]
            self.assertIn(f"目标仓库路径: {ws}", final_prompt)
            self.assertNotIn("工作目录:", final_prompt)
            self.assertNotIn("不要执行 git 操作", final_prompt)
            self.assertIn("只读 git 查询", final_prompt)

            # Synthetic path containing newline & DEL: header & anchor stay single-line and reversibly ASCII JSON-escaped
            evil_path = Path("/tmp/repo\nINJECTED\x7fLINE")
            sec_evil = build_non_code_prompt_sections(
                task_ref="TASK-EVIL",
                card_id="c-evil",
                card_title="Evil",
                card_summary="s",
                workspace=evil_path,
                artifact_type="consult",
            )
            header_lines = sec_evil.header.splitlines()
            self.assertEqual(len(header_lines), 3, f"Special chars in path injected extra header line: {header_lines!r}")
            escaped = _format_prompt_path(evil_path)
            self.assertNotIn("\x7f", escaped)
            self.assertEqual(json.loads(escaped), str(evil_path))
            self.assertIn(f"目标仓库路径: {escaped}", header_lines[2])

            # Real directories containing Unicode line breaks (U+0085, U+2028, U+2029): verify full final argv[-1]
            for sep_char, tag in (("\u0085", "nel"), ("\u2028", "ls"), ("\u2029", "ps")):
                sub = ws / f"dir_{tag}{sep_char}suffix"
                try:
                    sub.mkdir()
                except OSError:
                    continue
                sec_uni = build_non_code_prompt_sections(
                    task_ref=f"TASK-{tag}",
                    card_id=f"c-{tag}",
                    card_title="UniSep",
                    card_summary="Audit",
                    workspace=sub,
                    artifact_type="consult",
                    artifact_spec={"deliverable": "结论"},
                )
                cap_uni: dict[str, object] = {}

                def _fake_uni(argv, cwd, **kwargs):
                    cap_uni["argv"] = list(argv)
                    return HeadlessProcessResult(
                        status="exited",
                        exit_code=0,
                        stdout=b'{"type":"final","sessionId":"sess-u","reason":{"kind":"completed"},"text":"OK"}\n',
                        stderr=b"",
                    )

                with patch("teamupd.workers.run_headless_process", side_effect=_fake_uni):
                    out_u = run_worker_cli(
                        cli,
                        workspace=sub,
                        prompt=sec_uni.render(),
                        adapter=adapter,
                        prompt_sections=sec_uni,
                        read_only=True,
                    )
                self.assertTrue(out_u.completed)
                argv_u = cap_uni["argv"]
                assert isinstance(argv_u, list)
                # --add-dir keeps real physical path
                self.assertEqual(Path(argv_u[argv_u.index("--add-dir") + 1]), sub.resolve())
                final_u = argv_u[-1]
                header_block = final_u.split("\n\n", 1)[0]
                self.assertEqual(len(header_block.splitlines()), 3, f"Unicode separator {tag} split header: {header_block!r}")
                self.assertNotIn("\nsuffix", final_u)
                self.assertNotIn("git -C", final_u)
                esc_u = _format_prompt_path(sub.resolve())
                self.assertEqual(json.loads(esc_u), str(sub.resolve()))
                self.assertIn(f"目标仓库路径: {esc_u}", header_block)
                self.assertIn(f"目标仓库绝对路径为: {esc_u}", final_u)


if __name__ == "__main__":
    unittest.main()
