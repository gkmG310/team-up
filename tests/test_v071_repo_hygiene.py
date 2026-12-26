from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("repo_hygiene_check", ROOT / "scripts" / "repo_hygiene_check.py")
assert SPEC is not None and SPEC.loader is not None
hygiene = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hygiene)


def write(root: Path, relative: str, content: str = "") -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class RepoHygieneTests(unittest.TestCase):
    def test_real_repository_gate_is_green_end_to_end(self) -> None:
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "repo_hygiene_check.py")],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("6 checks passed", result.stdout)

    def test_document_dead_link_is_rejected_and_fenced_example_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "README.md", "[简体中文](README.zh-CN.md)\n")
            write(root, "README.zh-CN.md", "[English](README.md)\n")
            write(
                root,
                "docs/guide.md",
                "[ok](../README.md)\n```md\n[example](missing-example.md)\n```\n[bad](missing.md)\n",
            )
            violations = hygiene.check_document_links(root)
            self.assertEqual(len(violations), 1)
            self.assertIn("docs/guide.md:5: document-links: missing target: missing.md", violations[0])
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(hygiene.main(["--root", str(root)]), 1)
            self.assertIn("docs/guide.md:5", output.getvalue())

    def test_readme_badge_and_baseline_must_match_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "1.2.3"\n')
            badge = "[![Version](https://img.shields.io/badge/version-v1.2.3-6366f1)](docs/ROADMAP.md)\n"
            write(root, "README.md", badge + "baseline `v1.2.3`\n")
            write(root, "README.zh-CN.md", badge + "当前基线 `v1.2.2`\n")
            violations = hygiene.check_readme_versions(root)
            self.assertEqual(len(violations), 1)
            self.assertIn("README.zh-CN.md:2: readme-version: expected 1.2.3, found 1.2.2", violations[0])

    def test_badge_wrapped_link_target_is_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "README.md", "[简体中文](README.zh-CN.md)\n")
            write(root, "README.zh-CN.md", "[English](README.md)\n")
            write(
                root,
                "docs/guide.md",
                "[![Version](https://img.shields.io/badge/version-v1.2.3-6366f1)](../README.md)\n"
                "[![Version](https://img.shields.io/badge/version-v1.2.3-6366f1)](missing.md)\n",
            )
            violations = hygiene.check_document_links(root)
            self.assertEqual(len(violations), 1, violations)
            self.assertIn("docs/guide.md:2: document-links: missing target: missing.md", violations[0])

    def test_readme_versions_handles_empty_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", "")
            violations = hygiene.check_readme_versions(root)
            self.assertEqual(len(violations), 1, violations)
            self.assertIn(
                "src/teamupd/__init__.py:1: readme-version: VERSION must be a string constant",
                violations[0],
            )

    def test_unowned_process_documents_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "tmp_notes.md")
            write(root, "docs/scratch_plan.md")
            write(root, "docs/design_DRAFT.md")
            write(root, "docs/HANDOFF-worker.md")
            write(root, "docs/DESIGN.md")
            violations = hygiene.check_process_documents(root)
            self.assertEqual(len(violations), 4)
            self.assertNotIn("DESIGN.md:1", "\n".join(violations))

    def test_ai_wave_comments_are_rejected_without_matching_normal_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(
                root,
                "src/example.py",
                "# Wave 1: temporary construction\n"
                "# Step 2.1: temporary construction\n"
                "# Batch 3: temporary construction\n"
                "# Step 1: validate the actual algorithm first\n"
                "# v1.2.3, P0, P1, P2 and historical R9 are meaningful\n",
            )
            violations = hygiene.check_ai_wave_comments(root)
            self.assertEqual([item.split(":", 2)[:2] for item in violations], [
                ["src/example.py", "1"],
                ["src/example.py", "2"],
                ["src/example.py", "3"],
            ])

    def test_subprocess_without_no_window_options_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(
                root,
                "src/example.py",
                "import os\n"
                "import subprocess\n"
                "subprocess.run(['bad'], check=False)\n"
                "subprocess.run(['bad-zero'], check=False, creationflags=0)\n"
                "subprocess.run(['bad-none'], check=False, creationflags=None)\n"
                "subprocess.run(['bad-expr'], check=False, creationflags=1 | 2)\n"
                "subprocess.run(['good'], check=False, creationflags=subprocess.CREATE_NO_WINDOW)\n"
                "subprocess.run(['good'], check=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))\n"
                "subprocess.run(['good'], check=False, **windows_no_window_kwargs())\n"
                "if os.name == 'nt':\n"
                "    subprocess.run(['windows'], check=False, creationflags=1)\n"
                "else:\n"
                "    subprocess.run(['posix'], check=False)\n",
            )
            violations = hygiene.check_windows_subprocess(root)
            self.assertEqual(len(violations), 5, violations)
            for line in (3, 4, 5, 6, 11):
                self.assertTrue(
                    any(f"src/example.py:{line}: windows-subprocess" in item for item in violations),
                    (line, violations),
                )

    def test_creationflags_must_contain_explicit_no_window_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(
                root,
                "src/example.py",
                "import subprocess\n"
                "def bad_zero():\n"
                "    return subprocess.run(['x'], creationflags=0)\n"
                "def bad_none():\n"
                "    return subprocess.run(['x'], creationflags=None)\n"
                "def bad_variable():\n"
                "    flags = 0\n"
                "    return subprocess.run(['x'], creationflags=flags)\n"
                "def bad_update():\n"
                "    options = {}\n"
                "    options.update(creationflags=0)\n"
                "    return subprocess.run(['x'], **options)\n"
                "def good_name():\n"
                "    return subprocess.run(['x'], creationflags=subprocess.CREATE_NO_WINDOW)\n"
                "def good_variable():\n"
                "    flags = subprocess.CREATE_NO_WINDOW | getattr(subprocess, '_CREATE_NO_WINDOW', 0)\n"
                "    return subprocess.run(['x'], creationflags=flags)\n"
                "def good_helper_variable():\n"
                "    options = windows_no_window_kwargs()\n"
                "    return subprocess.run(['x'], **options)\n"
                "def good_update():\n"
                "    options = {}\n"
                "    options.update(creationflags=subprocess.CREATE_NO_WINDOW)\n"
                "    return subprocess.run(['x'], **options)\n",
            )
            violations = hygiene.check_windows_subprocess(root)
            self.assertEqual(len(violations), 4, violations)
            for line in (3, 5, 8, 12):
                self.assertTrue(
                    any(f"src/example.py:{line}: windows-subprocess" in item for item in violations),
                    (line, violations),
                )

    def test_subprocess_aliases_and_unverified_options_unpack_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(
                root,
                "src/example.py",
                "import subprocess as sp\n"
                "from subprocess import Popen as P, run as launch, call, check_call, check_output\n"
                "sp.run(['bad-alias'], check=False)\n"
                "sp.Popen(['bad-popen'])\n"
                "sp.call(['bad-call'])\n"
                "sp.check_call(['bad-alias-check-call'])\n"
                "sp.check_output(['bad-alias-check-output'])\n"
                "P(['bad-from-popen'])\n"
                "launch(['bad-from-run'])\n"
                "call(['bad-direct-call'])\n"
                "check_call(['bad-check-call'])\n"
                "check_output(['bad-check-output'])\n"
                "def good():\n"
                "    options = {'creationflags': getattr(sp, 'CREATE_NO_WINDOW', 0)}\n"
                "    return sp.run(['ok'], **options)\n"
                "def kw_options():\n"
                "    options = windows_no_window_kwargs()\n"
                "    return launch(['ok'], **options)\n"
                "def updated():\n"
                "    options = {}\n"
                "    options['creationflags'] = getattr(sp, 'CREATE_NO_WINDOW', 0)\n"
                "    return sp.run(['ok'], **options)\n"
                "def bad_zero_options():\n"
                "    options = {'creationflags': 0}\n"
                "    return sp.run(['bad-zero-options'], **options)\n"
                "def bad_updated():\n"
                "    options = {}\n"
                "    options['creationflags'] = 0\n"
                "    return sp.run(['bad-updated'], **options)\n"
                "def bad_options():\n"
                "    options = {'close_fds': True}\n"
                "    return sp.run(['bad-options'], **options)\n",
            )
            violations = hygiene.check_windows_subprocess(root)
            self.assertEqual(len(violations), 13, violations)
            for line in (*range(3, 13), 25, 29, 32):
                self.assertTrue(
                    any(f"src/example.py:{line}: windows-subprocess" in item for item in violations),
                    (line, violations),
                )

    def test_missing_transitive_snapshot_declaration_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py")
            write(root, "src/teamupd/__main__.py", "from . import daemon\n")
            write(root, "src/teamupd/daemon.py")
            write(root, "window/kimi_vendor/index.html", "<html></html>\n")
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                "    Path('src/teamupd/__init__.py'),\n"
                "    Path('src/teamupd/__main__.py'),\n"
                "    Path('src/teamupd/reloader.py'),\n"
                "    Path('window/kimi_vendor/index.html'),\n"
                ")\n",
            )
            violations = hygiene.check_snapshot_dependencies(root)
            self.assertEqual(len(violations), 1, violations)
            self.assertIn(
                "src/teamupd/daemon.py:1: snapshot-dependencies: missing REQUIRED_SNAPSHOT_FILES declaration",
                violations[0],
            )

    def test_unresolved_local_import_is_rejected_in_snapshot_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "1.2.3"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "from teamupd import VERSION, nonexistent_mod\n"
                "from . import daemon\n",
            )
            write(root, "src/teamupd/daemon.py", "from teamupd import missing_transitive\n")
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                "    Path('src/teamupd/__init__.py'),\n"
                "    Path('src/teamupd/__main__.py'),\n"
                "    Path('src/teamupd/daemon.py'),\n"
                "    Path('src/teamupd/reloader.py'),\n"
                "    Path('window/kimi_vendor/index.html'),\n"
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            self.assertTrue(
                any(
                    "src/teamupd/__main__.py:1: snapshot-dependencies: unresolved local import: teamupd.nonexistent_mod"
                    in item
                    for item in violations
                ),
                violations,
            )
            self.assertTrue(
                any(
                    "src/teamupd/daemon.py:1: snapshot-dependencies: unresolved local import: teamupd.missing_transitive"
                    in item
                    for item in violations
                ),
                violations,
            )
            self.assertFalse(any("VERSION" in item for item in violations), violations)

    def test_snapshot_assets_handle_query_window_status_and_root_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "window/kimi_vendor/workbench.js", "window.__workbench = true;\n")
            write(root, "window/kimi_vendor/styles.css", "")
            write(
                root,
                "window/kimi_vendor/index.html",
                '<link rel="stylesheet" href="/styles.css?v=2">\n'
                '<script defer src="window-status.js?v=1"></script>\n'
                '<script defer src="/snapshot.js?refresh=1"></script>\n'
                '<script src="/api/events?stream=1"></script>\n'
                '<script src="/foo.js"></script>\n',
            )
            assets, violations = hygiene._workbench_assets(root)
            self.assertIn("window/kimi_vendor/workbench.js", assets)
            self.assertIn("window/kimi_vendor/styles.css", assets)
            self.assertNotIn("window/kimi_vendor/window-status.js?v=1", assets)
            self.assertEqual(len(violations), 1, violations)
            self.assertIn(
                "window/kimi_vendor/index.html:5: snapshot-dependencies: missing Workbench asset: window/kimi_vendor/foo.js",
                violations[0],
            )

            (root / "window/kimi_vendor/workbench.js").unlink()
            assets_after, violations_after = hygiene._workbench_assets(root)
            self.assertIn("window/kimi_vendor/workbench.js", assets_after)
            self.assertFalse(any("window-status.js" in item for item in violations_after), violations_after)
            self.assertTrue(
                any("missing Workbench asset: window/kimi_vendor/workbench.js" in item for item in violations_after),
                violations_after,
            )

    def test_windows_no_window_rejects_inverted_ifexp_and_zero_boolop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(
                root,
                "src/teamupd/tricky.py",
                "import os\n"
                "import subprocess\n\n"
                "def bad_ifexp():\n"
                "    return subprocess.run(['cmd'], creationflags=subprocess.CREATE_NO_WINDOW if os.name != 'nt' else 0)\n\n"
                "def bad_boolop():\n"
                "    return subprocess.run(['cmd'], creationflags=0 and subprocess.CREATE_NO_WINDOW)\n\n"
                "def bad_helper_suffix():\n"
                "    return subprocess.run(['cmd'], **unrelated_windows_no_window_kwargs())\n\n"
                "def good_ifexp():\n"
                "    return subprocess.run(['cmd'], creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)\n",
            )
            violations = hygiene.check_windows_subprocess(root)
            self.assertEqual(len(violations), 3, violations)
            joined = "\n".join(violations)
            self.assertIn(":5:", joined)
            self.assertIn(":8:", joined)
            self.assertIn(":11:", joined)
            self.assertNotIn(":14:", joined)

    def test_snapshot_dependencies_reports_unresolved_deferred_relative_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "def lazy():\n    from .missing_r2 import foo\n    return foo\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            self.assertTrue(
                any("unresolved local import: teamupd.missing_r2" in item for item in violations),
                violations,
            )

    def test_windows_truthiness_rejects_mismatched_platform_apis_and_long_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(
                root,
                "src/teamupd/platform_tricky.py",
                "import os\n"
                "import subprocess\n"
                "import sys\n\n"
                "def bad1():\n"
                "    return subprocess.run(['cmd'], creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'nt' else 0)\n\n"
                "def bad2():\n"
                "    return subprocess.run(['cmd'], creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'win32' else 0)\n\n"
                "def bad3():\n"
                "    return subprocess.run(['cmd'], creationflags=subprocess.CREATE_NO_WINDOW if sys.platform.startswith('windows') else 0)\n\n"
                "def good1():\n"
                "    return subprocess.run(['cmd'], creationflags=subprocess.CREATE_NO_WINDOW if sys.platform.startswith('win') else 0)\n",
            )
            violations = hygiene.check_windows_subprocess(root)
            self.assertEqual(len(violations), 3, violations)
            joined = "\n".join(violations)
            self.assertIn(":6:", joined)
            self.assertIn(":9:", joined)
            self.assertIn(":12:", joined)
            self.assertNotIn(":15:", joined)

    def test_snapshot_dependencies_rejects_deferred_def_in_try_and_reraising_handler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    def f():\n"
                "        from .missing_r3_def import foo\n"
                "        return foo\n"
                "except ImportError:\n"
                "    pass\n\n"
                "try:\n"
                "    from .missing_r3_reraise import bar\n"
                "except Exception:\n"
                "    raise\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertIn("unresolved local import: teamupd.missing_r3_def", joined)
            self.assertIn("unresolved local import: teamupd.missing_r3_reraise", joined)

    def test_posix_branch_reuses_strict_windows_truthiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(
                root,
                "src/teamupd/branch_tricky.py",
                "import os\n"
                "import subprocess\n"
                "import sys\n\n"
                "if sys.platform != 'nt':\n"
                "    subprocess.run(['cmd'])\n\n"
                "if os.name == 'win32':\n"
                "    pass\n"
                "else:\n"
                "    subprocess.run(['cmd'])\n\n"
                "if os.name != 'nt':\n"
                "    subprocess.run(['posix-only'])\n",
            )
            violations = hygiene.check_windows_subprocess(root)
            self.assertEqual(len(violations), 2, violations)
            joined = "\n".join(violations)
            self.assertIn(":6:", joined)
            self.assertIn(":11:", joined)
            self.assertNotIn(":14:", joined)

    def test_snapshot_dependencies_respects_first_matching_reraising_handler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    from .r4_missing import x\n"
                "except ImportError:\n"
                "    raise\n"
                "except Exception:\n"
                "    pass\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            self.assertTrue(
                any("unresolved local import: teamupd.r4_missing" in item for item in violations),
                violations,
            )

    def test_snapshot_dependencies_distinguishes_module_not_found_and_import_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    from . import r5_missing_pkg_attr\n"
                "except ModuleNotFoundError:\n"
                "    pass\n"
                "except ImportError:\n"
                "    raise\n\n"
                "try:\n"
                "    from .r5_missing_submod import x\n"
                "except ModuleNotFoundError:\n"
                "    pass\n"
                "except ImportError:\n"
                "    raise\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertIn("unresolved local import: teamupd.r5_missing_pkg_attr", joined)
            self.assertNotIn("teamupd.r5_missing_submod", joined)

    def test_snapshot_dependencies_handles_locally_caught_vs_escaping_raises_in_handler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    from . import r6_locally_caught\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise ValueError('invalid fallback')\n"
                "    except ValueError:\n"
                "        r6_locally_caught = None\n\n"
                "try:\n"
                "    from . import r6_conditional_escape\n"
                "except ImportError:\n"
                "    if True:\n"
                "        raise\n\n"
                "try:\n"
                "    from . import r6_uncaught_inner_raise\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise ValueError('boom')\n"
                "    except KeyError:\n"
                "        pass\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertNotIn("r6_locally_caught", joined)
            self.assertIn("unresolved local import: teamupd.r6_conditional_escape", joined)
            self.assertIn("unresolved local import: teamupd.r6_uncaught_inner_raise", joined)

    def test_snapshot_dependencies_handles_implicit_handler_reraise_and_builtin_subclasses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    import teamupd.r7_implicit_escape\n"
                "except ImportError:\n"
                "    try:\n"
                "        int('x')\n"
                "    except ValueError:\n"
                "        raise\n\n"
                "try:\n"
                "    import teamupd.r7_subclass_caught\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise FileNotFoundError()\n"
                "    except OSError:\n"
                "        pass\n\n"
                "try:\n"
                "    import teamupd.r7_bare_reraise_caught\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise\n"
                "    except ImportError:\n"
                "        pass\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertIn("unresolved local import: teamupd.r7_implicit_escape", joined)
            self.assertNotIn("r7_subclass_caught", joined)
            self.assertNotIn("r7_bare_reraise_caught", joined)

    def test_snapshot_dependencies_preserves_inner_active_exc_and_skips_unreachable_pass_handler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    import teamupd.r8_inner_bare_reraise\n"
                "except ImportError:\n"
                "    try:\n"
                "        try:\n"
                "            raise ValueError()\n"
                "        except:\n"
                "            raise\n"
                "    except ImportError:\n"
                "        pass\n\n"
                "try:\n"
                "    import teamupd.r8_unreachable_handler\n"
                "except ImportError:\n"
                "    try:\n"
                "        pass\n"
                "    except ValueError:\n"
                "        raise\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertIn("unresolved local import: teamupd.r8_inner_bare_reraise", joined)
            self.assertNotIn("r8_unreachable_handler", joined)

    def test_snapshot_dependencies_catches_definition_time_implicit_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    import teamupd.r9_def_default\n"
                "except ImportError:\n"
                "    try:\n"
                "        def f(x=int('x')):\n"
                "            pass\n"
                "    except ValueError:\n"
                "        raise\n\n"
                "try:\n"
                "    import teamupd.r9_class_body\n"
                "except ImportError:\n"
                "    try:\n"
                "        class C:\n"
                "            int('x')\n"
                "    except ValueError:\n"
                "        raise\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertIn("unresolved local import: teamupd.r9_def_default", joined)
            self.assertIn("unresolved local import: teamupd.r9_class_body", joined)

    def test_snapshot_dependencies_handles_inert_def_and_invalid_exc_kwargs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    import teamupd.r10_inert_def\n"
                "except ImportError:\n"
                "    try:\n"
                "        def f():\n"
                "            raise ValueError\n"
                "    except ValueError:\n"
                "        raise\n\n"
                "try:\n"
                "    import teamupd.r10_bad_exc_kwarg\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise ValueError(bad=True)\n"
                "    except ValueError:\n"
                "        pass\n"
                "    except TypeError:\n"
                "        raise\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertNotIn("r10_inert_def", joined)
            self.assertIn("unresolved local import: teamupd.r10_bad_exc_kwarg", joined)

    def test_snapshot_dependencies_rejects_invalid_implicit_and_exception_group_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    import teamupd.r11_unicode_name\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise UnicodeDecodeError\n"
                "    except UnicodeDecodeError:\n"
                "        pass\n"
                "    except TypeError:\n"
                "        raise\n\n"
                "try:\n"
                "    import teamupd.r11_exc_group_one_arg\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise ExceptionGroup('x')\n"
                "    except ExceptionGroup:\n"
                "        pass\n"
                "    except TypeError:\n"
                "        raise\n\n"
                "try:\n"
                "    import teamupd.r11_base_exc_group_zero_arg\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise BaseExceptionGroup()\n"
                "    except BaseExceptionGroup:\n"
                "        pass\n"
                "    except TypeError:\n"
                "        raise\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertIn("unresolved local import: teamupd.r11_unicode_name", joined)
            self.assertIn("unresolved local import: teamupd.r11_exc_group_one_arg", joined)
            self.assertIn("unresolved local import: teamupd.r11_base_exc_group_zero_arg", joined)

    def test_snapshot_dependencies_rejects_subclass_returning_oserror_constructor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "src/teamupd/__init__.py", 'VERSION = "0.7.1"\n')
            write(
                root,
                "src/teamupd/__main__.py",
                "try:\n"
                "    import teamupd.r12_oserror_subclass\n"
                "except ImportError:\n"
                "    try:\n"
                "        raise OSError(2, 'x')\n"
                "    except FileNotFoundError:\n"
                "        raise\n"
                "    except OSError:\n"
                "        pass\n",
            )
            write(
                root,
                "src/teamupd/reloader.py",
                "from pathlib import Path\n"
                "REQUIRED_SNAPSHOT_FILES = (\n"
                '    Path("src/teamupd/__init__.py"),\n'
                '    Path("src/teamupd/__main__.py"),\n'
                '    Path("src/teamupd/reloader.py"),\n'
                '    Path("window/kimi_vendor/index.html"),\n'
                ")\n",
            )
            write(root, "window/kimi_vendor/index.html", "<!doctype html><html></html>\n")
            violations = hygiene.check_snapshot_dependencies(root)
            joined = "\n".join(violations)
            self.assertIn("unresolved local import: teamupd.r12_oserror_subclass", joined)


if __name__ == "__main__":
    unittest.main()
