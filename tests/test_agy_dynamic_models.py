"""Dynamic `agy models` catalog parsing: Gemini Helium, future families, UI contract, and Murphy edges."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd.adapters.antigravity import AntigravityAdapter
from teamupd.workers import HostCliInfo
from trisession.model_probe import (
    UNKNOWN_DISPLAY_NAME,
    _clean_agy_label,
    _parse_agy_catalog,
    antigravity_variant_effort,
    display_name_for_model,
    selection_efforts,
)

WORKBENCH = REPO / "window" / "kimi_vendor" / "workbench.js"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

HELP = (
    "Usage: agy [options]\n"
    "  --model <id>              Select the model\n"
    "  --effort <level>          Reasoning effort (none|minimal|low|medium|high|xhigh|max)\n"
    "  --print                   Print response\n"
)


def catalog_bytes(lines: list[str], *, sep: str = "\n") -> bytes:
    return sep.join(lines).encode()


# Realistic `agy models` sample (including shuffled high/xhigh/medium/low order like real CLI).
CATALOG_LINES = [
    "Fetching available models...",
    "",
    "gemini-4-neon-high\tGemini Neon (High)",
    "gemini-4-neon-xhigh\tGemini Neon (XHigh)",
    "gemini-4-neon-medium\tGemini Neon (Medium)",
    "gemini-4-neon-low\tGemini Neon (Low)",
    "gemini-4-carbon-medium\tGemini Carbon (Medium)",
    "gemini-4-carbon-high\tGemini Carbon (High)",
    "gemini-4-carbon-low\tGemini Carbon (Low)",
    "gemini-helium-high\tGemini Helium (High)",
    "gemini-helium-xhigh\tGemini Helium (XHigh)",
    "gemini-helium-medium\tGemini Helium (Medium)",
    "gemini-helium-low\tGemini Helium (Low)",
    "gemini-4-hydrogen-high\tGemini Hydrogen (High)",
    "gemini-4-hydrogen-xhigh\tGemini Hydrogen (XHigh)",
    "gemini-4-hydrogen-medium\tGemini Hydrogen (Medium)",
    "gemini-4-hydrogen-low\tGemini Hydrogen (Low)",
    "gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
    "gemini-pro-orchestrator\tOrchestrator (Carbon)",
    "claude-opus-5-5-low\tClaude Opus 5.5 (Low)",
    "claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)",
    "claude-opus-5-5-high\tClaude Opus 5.5 (High)",
    "claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)",
    "claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)",
    "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)",
]


class AgyDynamicCatalogTests(unittest.TestCase):
    def test_real_catalog_gemini_helium_and_known_family_order(self) -> None:
        cat = _parse_agy_catalog(catalog_bytes(CATALOG_LINES, sep="\r\n"), HELP.encode())
        models = cat["availableModels"]
        self.assertFalse(cat["stale"])
        self.assertTrue(cat["supportsCliOverride"])
        self.assertTrue(cat["supportsEffortOverride"])
        self.assertEqual(cat["cliFlag"], "--model")
        self.assertEqual(cat["source"], "antigravity_cli_models")

        expected_ids = [
            "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-xhigh",
            "gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high",
            "gemini-helium-low", "gemini-helium-medium", "gemini-helium-high", "gemini-helium-xhigh",
            "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh",
            "gemini-pro-orchestrator-neon", "gemini-pro-orchestrator",
            "claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high",
            "claude-sonnet-5-5-low", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-high",
        ]
        self.assertEqual([m["id"] for m in models], expected_ids)

        helium = [m for m in models if m["family"] == "Gemini Helium"]
        self.assertEqual(len(helium), 4)
        for level, entry in zip(("low", "medium", "high", "xhigh"), helium, strict=True):
            self.assertEqual(entry["id"], f"gemini-helium-{level}")
            self.assertEqual(entry["displayName"], f"Gemini Helium ({level})")
            self.assertEqual(entry["defaultEffort"], level)
            self.assertEqual(entry["supportedEfforts"], [level])
            self.assertFalse(entry["effortLocked"])
            self.assertEqual(list(entry["effortVariants"].keys()), ["low", "medium", "high", "xhigh"])
            self.assertEqual(entry["effortVariants"][level], entry["id"])

        orch = [m for m in models if m["family"] == "Orchestrator"]
        self.assertEqual({m["variantLabel"] for m in orch}, {"Carbon", "Neon"})
        for entry in orch:
            self.assertTrue(entry["effortLocked"])
            self.assertNotIn("effortVariants", entry)

    def test_future_unknown_families_shuffled_order_and_xhigh_labels(self) -> None:
        # Place standalone BEFORE unknown effort families to verify true first-appearance order,
        # and shuffle effort levels + put (X-High) first to catch regex/sort bugs.
        lines = [
            "gemini-5-flash\tGemini 5 Flash",
            "gemini-5-nova-xhigh\tGemini 5 Nova (X-High)",
            "gemini-5-nova-low\tGemini 5 Nova (Low)",
            "gemini-5-nova-high\tGemini 5 Nova (High)",
            "gemini-5-nova-none\tGemini 5 Nova (None)",
            "gemini-5-nova-minimal\tGemini 5 Nova (Minimal)",
            "gemini-5-comet-xhigh\tGemini 5 Comet (X-High)",
            "gemini-pro-orchestrator-helium\tOrchestrator (Helium)",
            "gemini-pro-orchestrator-max\tOrchestrator (Max)",
            "lab-alpha\tResearch Lab (Alpha)",
            "lab-beta\tResearch Lab (Beta)",
            "solo-preview\tSolo Model (Preview)",
            "vendor-max\tVendor Max",
        ]
        cat = _parse_agy_catalog(catalog_bytes(lines), HELP.encode())
        models = cat["availableModels"]
        by_id = {m["id"]: m for m in models}

        # Non-tautological sort check directly on `models` (shuffled input must sort none->minimal->low->high->xhigh).
        nova_in_models = [m for m in models if m["family"] == "Gemini 5 Nova"]
        self.assertEqual(
            [m["id"] for m in nova_in_models],
            ["gemini-5-nova-none", "gemini-5-nova-minimal", "gemini-5-nova-low",
             "gemini-5-nova-high", "gemini-5-nova-xhigh"],
        )
        for level, entry in zip(("none", "minimal", "low", "high", "xhigh"), nova_in_models, strict=True):
            self.assertEqual(entry["displayName"], f"Gemini 5 Nova ({level})")
            self.assertEqual(entry["defaultEffort"], level)
            self.assertEqual(list(entry["effortVariants"].keys()), ["none", "minimal", "low", "high", "xhigh"])
            self.assertFalse(entry["effortLocked"])

        # Single-variant unknown `-xhigh` with `(X-High)` label is recognized as effort variant,
        # with effortLocked=True because a single variant has no multi-stop slider to toggle.
        comet = by_id["gemini-5-comet-xhigh"]
        self.assertEqual(comet["family"], "Gemini 5 Comet")
        self.assertEqual(comet["displayName"], "Gemini 5 Comet (xhigh)")
        self.assertEqual(comet["defaultEffort"], "xhigh")
        self.assertEqual(comet["effortVariants"], {"xhigh": "gemini-5-comet-xhigh"})
        self.assertTrue(comet["effortLocked"])

        # Both Orchestrator (Helium) and Orchestrator (Max) stay in Orchestrator details group (never hijacked).
        for mid, vlabel in (("gemini-pro-orchestrator-helium", "Helium"), ("gemini-pro-orchestrator-max", "Max")):
            entry = by_id[mid]
            self.assertEqual(entry["family"], "Orchestrator")
            self.assertEqual(entry["variantLabel"], vlabel)
            self.assertEqual(entry["displayName"], f"Orchestrator ({vlabel})")
            self.assertTrue(entry["effortLocked"])
            self.assertNotIn("effortVariants", entry)

        # Non-Orchestrator >=2 variant group folds into `<details>`, while 1-variant `(Preview)` stays standalone.
        self.assertEqual(by_id["lab-alpha"]["family"], "Research Lab")
        self.assertEqual(by_id["lab-alpha"]["variantLabel"], "Alpha")
        self.assertEqual(by_id["lab-beta"]["family"], "Research Lab")
        self.assertEqual(by_id["lab-beta"]["variantLabel"], "Beta")
        self.assertEqual(by_id["solo-preview"]["family"], "Solo Model (Preview)")
        self.assertNotIn("variantLabel", by_id["solo-preview"])

        # Pseudo "-max" id with a plain label stays standalone.
        vendor = by_id["vendor-max"]
        self.assertEqual(vendor["family"], "Vendor Max")
        self.assertNotIn("effortVariants", vendor)
        self.assertNotIn("variantLabel", vendor)
        self.assertTrue(vendor["effortLocked"])

        # Curated "Orchestrator" ranks first; unknown families keep TRUE first-appearance order
        # (Gemini 5 Flash came BEFORE Gemini 5 Nova in input).
        families: list[str] = []
        for m in models:
            if m["family"] not in families:
                families.append(m["family"])
        self.assertEqual(families, [
            "Orchestrator", "Gemini 5 Flash", "Gemini 5 Nova", "Gemini 5 Comet",
            "Research Lab", "Solo Model (Preview)", "Vendor Max",
        ])

    def test_non_effort_parenthetical_not_stripped_and_family_collisions_disambiguated(self) -> None:
        lines = [
            "gemini-4-neon-low\tGemini 4 Neon (Low)",
            "gemini-4-neon-high\tGemini 4 Neon (High)",
            "gemini-4-neon-exp-high\tGemini 4 Neon (High)",
            "gemini-5-pro-low\tGemini 5 Pro (Preview)",
            "gemini-5-pro-high\tGemini 5 Pro (Preview)",
            "gemini-helium\tGemini Helium",
            "gemini-helium-low\tGemini Helium (Low)",
            "gemini-helium-high\tGemini Helium (High)",
            "gemini-helium-HIGH\tGemini Helium (High)",
            "dup-a\tAcme Pro",
            "dup-b\tAcme Pro",
            "dup-nbsp\tAcme Pro\u00a0",
            "dup-ideo\tAcme Pro\u3000",
            "empty-first-low\t",
            "empty-first-high\tEmpty First (High)",
        ]
        cat = _parse_agy_catalog(catalog_bytes(lines), HELP.encode())
        models = cat["availableModels"]
        by_id = {m["id"]: m for m in models}

        # Curated gemini-4-neon-high is NOT overwritten by gemini-4-neon-exp-high; distinct prefixes disambiguate.
        self.assertIn("gemini-4-neon-high", by_id)
        self.assertIn("gemini-4-neon-exp-high", by_id)
        self.assertEqual(by_id["gemini-4-neon-high"]["family"], "Gemini 4 Neon")
        self.assertEqual(by_id["gemini-4-neon-exp-high"]["family"], "Gemini 4 Neon (gemini-4-neon-exp)")

        # Non-effort "(Preview)" is preserved (not stripped by effort regex).
        self.assertEqual(by_id["gemini-5-pro-low"]["family"], "Gemini 5 Pro (Preview)")
        self.assertEqual(by_id["gemini-5-pro-high"]["family"], "Gemini 5 Pro (Preview)")

        # Mixed-case duplicate `gemini-helium-HIGH` is deduplicated; lowercase first occurrence survives.
        self.assertIn("gemini-helium-high", by_id)
        self.assertNotIn("gemini-helium-HIGH", by_id)

        # Standalone `gemini-helium` does NOT collide with effort family `Gemini Helium`.
        self.assertNotEqual(by_id["gemini-helium"]["family"], by_id["gemini-helium-high"]["family"])
        self.assertEqual(by_id["gemini-helium"]["family"], "Gemini Helium (gemini-helium)")

        # Two standalone models with identical labels (including NBSP / U+3000 trailing whitespace)
        # get distinct families so UI .trim() never hides duplicates.
        self.assertEqual(by_id["dup-a"]["family"], "Acme Pro")
        self.assertEqual(by_id["dup-b"]["family"], "Acme Pro (dup-b)")
        self.assertEqual(by_id["dup-nbsp"]["family"], "Acme Pro (dup-nbsp)")
        self.assertEqual(by_id["dup-ideo"]["family"], "Acme Pro (dup-ideo)")

        # Empty label on first variant does not poison dynamic family name.
        self.assertEqual(by_id["empty-first-low"]["family"], "Empty First")
        self.assertEqual(by_id["empty-first-high"]["family"], "Empty First")

    def test_murphy_edges_garbage_lines_dedup_tsv_ansi_and_redaction(self) -> None:
        lines = [
            "Fetching available models...",
            "",
            "no-tab-header with spaces",
            "bad id!\tBad Label",
            "--evil-injection\tEvil",
            " padded\tPad",
            "dup-low\tDup First (Low)",
            "dup-low\tDup Second (Low)",
            "tsv-col-low\tTSV Comet (Low)\tdefault\textra",
            "ansi-model\t\x1b[32mGreen Model\x1b[0m",
            "secret-tab\tModel\ttoken=supersecret123",
            "secret-ctrl\tFoo\x07sk-ant-api03-abcdef1234567890",
            "secret-mid\tsk-proj-\x07abcdefghijkl1234567890",
            "secret-ansi-sk\tFoo\x1b[32msk-proj-abcdefghijkl1234567890\x1b[0m",
            "secret-ansi-tok\tFoo\x1b[31mtoken=demo1234567890\x1b[0m",
            "secret-ansi-mid\tsk-proj-\x1b[32mabcdefghijkl1234567890\x1b[0m",
            "secret-ansi-combo-sk\tFoo\x1b[32msk-proj-\x1b[0mabcdefghijkl1234567890",
            "secret-ansi-combo-tok\tFoo\x1b[32mtok\x1b[0men=demo1234567890",
            "vt-record\tNice\tmeta\x0bphantom-high\tPhantom (High)",
            "ff-record\tPage\tmeta\x0cghost-low\tGhost (Low)",
            "u2028-record\tLine\u2028Break\tmeta\u2028u2028-ghost-high\tGhost (High)",
            "u2028-meta\tClean Name\tmeta\u2028u2028-meta-ghost-low\tGhost (Low)",
            "ctrl-model\ta\x07b\x08c",
            "long-model\t" + "y" * 100,
            "noname\t   ",
        ]
        raw = ("\n".join(lines).encode("utf-8")) + b"\nutf8-bad\tBad \xff\xfe Name\n"
        cat = _parse_agy_catalog(raw, HELP.encode())
        by_id = {m["id"]: m for m in cat["availableModels"]}

        self.assertNotIn("--evil-injection", by_id)
        self.assertNotIn("bad id!", by_id)
        self.assertNotIn(" padded", by_id)
        # VT / FF / U+2028 inside TSV columns must NEVER split into phantom model records.
        self.assertNotIn("phantom-high", by_id)
        self.assertNotIn("ghost-low", by_id)
        self.assertNotIn("u2028-ghost-high", by_id)
        self.assertNotIn("u2028-meta-ghost-low", by_id)
        self.assertEqual(by_id["vt-record"]["displayName"], "Nice")
        self.assertEqual(by_id["ff-record"]["displayName"], "Page")
        # Internal U+2028 in label rejects label -> falls back to verified id; U+2028 in 3rd col leaves col 2 intact.
        self.assertEqual(by_id["u2028-record"]["displayName"], "u2028-record")
        self.assertEqual(by_id["u2028-meta"]["displayName"], "Clean Name")

        self.assertEqual(by_id["dup-low"]["family"], "Dup First")
        self.assertEqual(by_id["tsv-col-low"]["family"], "TSV Comet")
        self.assertEqual(by_id["ansi-model"]["displayName"], "Green Model")
        self.assertEqual(by_id["secret-tab"]["displayName"], "Model")
        self.assertNotIn("supersecret123", by_id["secret-tab"]["displayName"])
        for sid, leaked in (
            ("secret-ctrl", "sk-ant-api03-abcdef1234567890"),
            ("secret-mid", "abcdefghijkl1234567890"),
            ("secret-ansi-sk", "sk-proj-abcdefghijkl1234567890"),
            ("secret-ansi-tok", "demo1234567890"),
            ("secret-ansi-mid", "abcdefghijkl1234567890"),
            ("secret-ansi-combo-sk", "sk-proj-"),
            ("secret-ansi-combo-sk", "abcdefghijkl1234567890"),
            ("secret-ansi-combo-tok", "demo1234567890"),
        ):
            self.assertEqual(by_id[sid]["family"], sid)
            self.assertEqual(by_id[sid]["displayName"], sid)
            self.assertNotIn(leaked, by_id[sid]["displayName"])
        # Internal control chars reject label and fall back to verified model id.
        self.assertEqual(by_id["ctrl-model"]["displayName"], "ctrl-model")
        self.assertEqual(by_id["long-model"]["displayName"], "y" * 80)
        self.assertEqual(by_id["noname"]["displayName"], "noname")
        self.assertIn("utf8-bad", by_id)

        # Direct _clean_agy_label checks for outer ANSI wrapping vs internal ANSI/control smuggling.
        self.assertEqual(_clean_agy_label("\x1b[32mGreen Model\x1b[0m"), "Green Model")
        self.assertEqual(_clean_agy_label("Model\ttoken=supersecret123"), "")
        self.assertEqual(_clean_agy_label("Foo\x1b[32msk-proj-abcdefghijkl1234567890\x1b[0m"), "")
        self.assertEqual(_clean_agy_label("Foo\x1b[31mtoken=demo1234567890\x1b[0m"), "")
        self.assertEqual(_clean_agy_label("sk-proj-\x1b[32mabcdefghijkl1234567890\x1b[0m"), "")
        self.assertEqual(_clean_agy_label("Foo\x1b[32msk-proj-\x1b[0mabcdefghijkl1234567890"), "")
        self.assertEqual(_clean_agy_label("Foo\x1b[32mtok\x1b[0men=demo1234567890"), "")

    def test_murphy_edges_empty_output_and_partial_help_efforts(self) -> None:
        empty = _parse_agy_catalog(b"", b"")
        self.assertTrue(empty["stale"])
        self.assertEqual(empty["availableModels"], [])
        self.assertEqual(empty["source"], "unavailable")
        self.assertFalse(empty["supportsCliOverride"])
        self.assertFalse(empty["supportsEffortOverride"])
        self.assertIsNone(empty["cliFlag"])

        body = catalog_bytes([
            "gemini-helium-low\tGemini Helium (Low)",
            "gemini-helium-medium\tGemini Helium (Medium)",
            "gemini-helium-high\tGemini Helium (High)",
            "gemini-helium-xhigh\tGemini Helium (XHigh)",
        ])
        no_help = _parse_agy_catalog(body, b"Usage: agy\n  --print\n")
        self.assertFalse(no_help["supportsCliOverride"])
        self.assertIsNone(no_help["cliFlag"])
        for entry in no_help["availableModels"]:
            self.assertTrue(entry["effortLocked"])

        help_no_effort = b"Usage: agy\n  --model <id>\n"
        no_effort = _parse_agy_catalog(body, help_no_effort)
        self.assertTrue(no_effort["supportsCliOverride"])
        for entry in no_effort["availableModels"]:
            self.assertEqual(entry["supportedEfforts"], [])
            self.assertEqual(entry["effortVariants"], {})
            self.assertTrue(entry["effortLocked"])
        self.assertFalse(no_effort["supportsEffortOverride"])

        # Partial effort subset in `--help`: low|medium unlocked, high|xhigh locked.
        partial_help = b"Usage: agy\n  --model <id>\n  --effort <level> (low|medium)\n"
        partial = _parse_agy_catalog(body, partial_help)
        p_by_id = {m["id"]: m for m in partial["availableModels"]}
        self.assertTrue(partial["supportsEffortOverride"])
        self.assertFalse(p_by_id["gemini-helium-low"]["effortLocked"])
        self.assertFalse(p_by_id["gemini-helium-medium"]["effortLocked"])
        self.assertTrue(p_by_id["gemini-helium-high"]["effortLocked"])
        self.assertTrue(p_by_id["gemini-helium-xhigh"]["effortLocked"])
        self.assertEqual(list(p_by_id["gemini-helium-low"]["effortVariants"].keys()), ["low", "medium"])


class AgyVariantEffortAndAdapterTests(unittest.TestCase):
    def test_antigravity_variant_effort_suffix_matching(self) -> None:
        self.assertEqual(antigravity_variant_effort("gemini-helium-xhigh"), "xhigh")
        self.assertEqual(antigravity_variant_effort("gemini-helium-high"), "high")
        self.assertEqual(antigravity_variant_effort("Gemini-Helium-High"), "high")
        self.assertEqual(antigravity_variant_effort("gemini-4-neon-max"), "max")
        self.assertEqual(antigravity_variant_effort("gemini-5-nova-none"), "none")
        self.assertEqual(antigravity_variant_effort("gemini-5-nova-minimal"), "minimal")
        self.assertEqual(antigravity_variant_effort("any-future-prefix-medium"), "medium")
        self.assertIsNone(antigravity_variant_effort("gemini-pro-orchestrator-neon"))
        self.assertIsNone(antigravity_variant_effort("gemini-pro-orchestrator-max"))
        self.assertIsNone(antigravity_variant_effort("gemini-pro-orchestrator"))
        self.assertIsNone(antigravity_variant_effort("gemini-5-flash"))
        self.assertIsNone(antigravity_variant_effort("-max"))
        self.assertIsNone(antigravity_variant_effort(" -high"))
        self.assertIsNone(antigravity_variant_effort("max"))
        self.assertIsNone(antigravity_variant_effort(""))
        self.assertIsNone(antigravity_variant_effort(None))

    def test_selection_efforts_respects_locked_and_prefers_variant(self) -> None:
        self.assertEqual(list(selection_efforts("antigravity", "gemini-helium-xhigh", ["low", "medium"])), ["xhigh"])
        self.assertEqual(list(selection_efforts("antigravity", "gemini-helium-xhigh", ["low"], locked=True)), [])
        self.assertEqual(list(selection_efforts("antigravity", "vendor-max", [], locked=True)), [])
        self.assertEqual(list(selection_efforts("antigravity", "gemini-5-flash", ["low", "medium"])), ["low", "medium"])
        self.assertEqual(list(selection_efforts("antigravity", "gemini-5-flash", ["low"], locked=True)), [])
        self.assertEqual(list(selection_efforts("codex", "gemini-helium-xhigh", ["low"])), ["low"])

    def test_display_name_for_model_helium(self) -> None:
        self.assertEqual(display_name_for_model("gemini-helium-xhigh"), "Gemini Helium (XHigh)")
        self.assertEqual(display_name_for_model("gemini-helium-high"), "Gemini Helium (High)")
        self.assertEqual(display_name_for_model("gemini-helium-low"), "Gemini Helium (Low)")
        self.assertEqual(display_name_for_model("totally-unknown-model"), UNKNOWN_DISPLAY_NAME)
        self.assertEqual(display_name_for_model(""), UNKNOWN_DISPLAY_NAME)

    def test_adapter_build_argv_no_duplicate_effort_for_variants(self) -> None:
        cli = HostCliInfo(role="antigravity", configured=True, exe=r"C:\fake\agy.exe", status="ready")
        adapter = AntigravityAdapter()

        for model_id, effort in (
            ("gemini-helium-xhigh", "xhigh"),
            ("gemini-4-neon-xhigh", "xhigh"),
            ("gemini-5-nova-none", "none"),
            ("gemini-5-nova-minimal", "minimal"),
        ):
            argv = adapter.build_argv(cli, workspace=Path(r"D:\tmp\wt"), prompt="hi", model=model_id, effort=effort)
            self.assertEqual(argv.count("--effort"), 0, model_id)
            self.assertEqual(argv[argv.index("--model") + 1], model_id)

        for model_id in ("gemini-5-flash", "gemini-pro-orchestrator-max"):
            argv = adapter.build_argv(cli, workspace=Path(r"D:\tmp\wt"), prompt="hi", model=model_id, effort="high")
            self.assertEqual(argv.count("--effort"), 1, model_id)
            self.assertEqual(argv[argv.index("--effort") + 1], "high")

        argv = adapter.build_argv(cli, workspace=Path(r"D:\tmp\wt"), prompt="hi", effort="medium")
        self.assertEqual(argv.count("--effort"), 1)
        self.assertNotIn("--model", argv)


class AgyWorkbenchContractTests(unittest.TestCase):
    def test_workbench_flyout_renders_dynamic_families_real_slider_and_recovery(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        sample_lines = catalog_bytes([
            "gemini-helium-low\tGemini Helium (Low)",
            "gemini-helium-medium\tGemini Helium (Medium)",
            "gemini-helium-high\tGemini Helium (High)",
            "gemini-5-nova-none\tGemini 5 Nova (None)",
            "gemini-5-nova-low\tGemini 5 Nova (Low)",
            "gemini-pro-orchestrator-max\tOrchestrator (Max)",
            "dup-a\tAcme Pro",
            "dup-b\tAcme Pro",
            "dup-nbsp\tAcme Pro\u00a0",
            "dup-ideo\tAcme Pro\u3000",
        ])
        cat_partial = _parse_agy_catalog(
            sample_lines,
            b"Usage: agy\n  --model <id>\n  --effort <level> (none|low|medium)\n",
        )
        cat_single = _parse_agy_catalog(
            sample_lines,
            b"Usage: agy\n  --model <id>\n  --effort <level> (low)\n",
        )
        cat_no_effort = _parse_agy_catalog(
            sample_lines,
            b"Usage: agy\n  --model <id>\n",
        )
        cat_disjoint = _parse_agy_catalog(
            sample_lines,
            b"Usage: agy\n  --model <id>\n  --effort <level> (max)\n",
        )

        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const workbench = fs.readFileSync(process.argv[1], "utf8");
const catPartial = JSON.parse(process.argv[2]);
const catSingle = JSON.parse(process.argv[3]);
const catNoEffort = JSON.parse(process.argv[4]);
const catDisjoint = JSON.parse(process.argv[5]);

function between(start, end) {
  const from = workbench.indexOf(start);
  assert.ok(from >= 0, `missing start: ${start}`);
  const to = workbench.indexOf(end, from);
  assert.ok(to > from, `missing end: ${end}`);
  return workbench.slice(from, to);
}

const labelsSrc = between("  const effortLabels = {", "  async function applyRoleDefaultModel(");
const sliderSrc = between("  function buildEffortSlider(", "  function renderComposerModelPopover() {");

const code = `
function makeClassList(initial = "") {
  const set = new Set(String(initial || "").split(" ").filter(Boolean));
  return {
    toggle(name, flag) { if (flag) set.add(name); else set.delete(name); },
    contains(name) { return set.has(name); },
  };
}
function makeEl(tag, text = "", cls = "") {
  const el = {
    tag, textContent: text, className: cls, classList: makeClassList(cls),
    dataset: {}, children: [], attrs: {}, listeners: {}, disabled: false, value: "",
    isConnected: true,
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = [...items]; },
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener(ev, fn) { this.listeners[ev] = fn; },
    focus() {},
    querySelector() { return null; },
  };
  return el;
}
const document = { activeElement: null };
const node = makeEl;
const svgIcon = (name) => makeEl("svg", name);
const humanRoleName = (r) => r === "antigravity" ? "Antigravity" : r;
const hostModeFor = () => "cli";
const latestOpsCard = {};
const modelCatalogReadFailed = false;
const composerModelFlyoutEl = makeEl("div");
const composerModelPopover = { hidden: false };
const activeModelHoverRole = "antigravity";
const calls = [];
async function applyRoleDefaultModel(role, mid, effort = null) {
  calls.push([role, mid, effort]);
  return true;
}
let modelsCatalog = { antigravity: Object.assign({}, catPartial, { selectedModel: "gemini-helium-low", workbenchOverride: "gemini-helium-low", selectedEffort: "low" }) };
${labelsSrc}
${sliderSrc}

async function run() {
  assert.strictEqual(effortLabel("none"), "无");

  // 1) Dynamic families, Orchestrator details, and disambiguated standalone models render.
  renderComposerModelFlyout("antigravity");
  const list = composerModelFlyoutEl.children[1];
  const labels = list.children.map((c) => c.tag === "details" ? "DETAILS:" + c.children[0].textContent : c.children[0].textContent);
  assert.ok(labels.includes("Gemini Helium"), "missing Gemini Helium: " + labels.join(", "));
  assert.ok(labels.includes("Gemini 5 Nova"), "missing Gemini 5 Nova: " + labels.join(", "));
  assert.ok(labels.includes("DETAILS:Orchestrator"), "missing Orchestrator details: " + labels.join(", "));
  assert.ok(labels.includes("Acme Pro"), "missing dup-a: " + labels.join(", "));
  assert.ok(labels.includes("Acme Pro (dup-b)"), "missing disambiguated dup-b: " + labels.join(", "));
  assert.ok(labels.includes("Acme Pro (dup-nbsp)"), "missing disambiguated dup-nbsp: " + labels.join(", "));
  assert.ok(labels.includes("Acme Pro (dup-ideo)"), "missing disambiguated dup-ideo: " + labels.join(", "));

  // 2) Previously saved 'gemini-helium-high' under partial 'low|medium' help:
  //    preserves saved preference, button click recovers to 'gemini-helium-low',
  //    AND real buildEffortSlider enables both low and medium ticks.
  calls.length = 0;
  modelsCatalog = {
    antigravity: Object.assign({}, catPartial, {
      selectedModel: "gemini-helium-high",
      workbenchOverride: "gemini-helium-high",
      workbenchEffortOverride: "high",
      selectedEffort: "high",
    }),
  };
  composerModelFlyoutEl.dataset.signature = "";
  renderComposerModelFlyout("antigravity");
  const listSaved = composerModelFlyoutEl.children[1];
  const heliumSavedBtn = listSaved.children.find((c) => c.children[0]?.textContent === "Gemini Helium");
  assert.ok(heliumSavedBtn, "missing Helium button when high saved");
  assert.strictEqual(heliumSavedBtn.title, "gemini-helium-high");
  assert.ok(heliumSavedBtn.classList.contains("is-selected"));
  heliumSavedBtn.listeners.click();
  assert.deepStrictEqual(calls[0], ["antigravity", "gemini-helium-low", "low"], "clicking locked saved Helium should switch to valid peer");

  const footerSaved = composerModelFlyoutEl.children[2];
  const sliderSaved = footerSaved.children[1];
  const ticksSaved = footerSaved.children[2];
  assert.strictEqual(sliderSaved.disabled, false, "slider must allow recovering from locked high to low/medium");
  const lowTick = ticksSaved.children.find((t) => t.textContent === "低");
  const medTick = ticksSaved.children.find((t) => t.textContent === "中");
  assert.strictEqual(lowTick.tag, "button");
  assert.strictEqual(medTick.tag, "button");
  calls.length = 0;
  lowTick.listeners.click();
  await Promise.resolve();
  assert.deepStrictEqual(calls[0], ["antigravity", "gemini-helium-low", "low"]);
  calls.length = 0;
  medTick.listeners.click();
  await Promise.resolve();
  assert.deepStrictEqual(calls[0], ["antigravity", "gemini-helium-medium", "medium"]);

  // 3) Single-enabled effort ('low' only): switching from another family to Helium
  //    must submit 'gemini-helium-low' (sole supported peer), NOT 'gemini-helium-high'.
  calls.length = 0;
  modelsCatalog = {
    antigravity: Object.assign({}, catSingle, {
      selectedModel: "gemini-5-nova-low",
      workbenchOverride: "gemini-5-nova-low",
      selectedEffort: "low",
    }),
  };
  composerModelFlyoutEl.dataset.signature = "";
  renderComposerModelFlyout("antigravity");
  const listSingle = composerModelFlyoutEl.children[1];
  const heliumSingleBtn = listSingle.children.find((c) => c.children[0]?.textContent === "Gemini Helium");
  assert.ok(heliumSingleBtn, "missing Helium button in single-effort catalog");
  heliumSingleBtn.listeners.click();
  assert.deepStrictEqual(calls[0], ["antigravity", "gemini-helium-low", null], "single-effort switch must pick supported low peer");

  // Once on 'gemini-helium-low' under 'low'-only help, slider stays cleanly locked (no no-op 2-tick slider).
  modelsCatalog.antigravity.selectedModel = "gemini-helium-low";
  modelsCatalog.antigravity.workbenchOverride = "gemini-helium-low";
  composerModelFlyoutEl.dataset.signature = "";
  renderComposerModelFlyout("antigravity");
  const footerLocked = composerModelFlyoutEl.children[2];
  assert.strictEqual(footerLocked.children[1].disabled, true, "single-effort selected peer must keep slider locked");

  // Saved 'gemini-helium-high' under 'low'-only help can also recover via button or slider tick.
  calls.length = 0;
  modelsCatalog.antigravity.selectedModel = "gemini-helium-high";
  modelsCatalog.antigravity.workbenchOverride = "gemini-helium-high";
  modelsCatalog.antigravity.selectedEffort = "high";
  composerModelFlyoutEl.dataset.signature = "";
  renderComposerModelFlyout("antigravity");
  const heliumRecoverSingle = composerModelFlyoutEl.children[1].children.find((c) => c.children[0]?.textContent === "Gemini Helium");
  heliumRecoverSingle.listeners.click();
  assert.deepStrictEqual(calls[0], ["antigravity", "gemini-helium-low", "low"]);
  const sliderRecoverSingle = composerModelFlyoutEl.children[2].children[1];
  assert.strictEqual(sliderRecoverSingle.disabled, false);

  // 4) Zero-supported-peer cases (missing --effort OR disjoint --effort (max)):
  //    clicking already-selected 'gemini-helium-low' must keep saved value and emit ZERO POSTs.
  for (const [label, cat] of [["no_effort", catNoEffort], ["disjoint_max", catDisjoint]]) {
    calls.length = 0;
    modelsCatalog = {
      antigravity: Object.assign({}, cat, {
        selectedModel: "gemini-helium-low",
        workbenchOverride: "gemini-helium-low",
        selectedEffort: "low",
      }),
    };
    composerModelFlyoutEl.dataset.signature = "";
    renderComposerModelFlyout("antigravity");
    const btn = composerModelFlyoutEl.children[1].children.find((c) => c.children[0]?.textContent === "Gemini Helium");
    assert.ok(btn, "missing Helium button in " + label);
    assert.strictEqual(btn.title, "gemini-helium-low");
    btn.listeners.click();
    assert.strictEqual(calls.length, 0, "zero-supported-peer click must NOT POST in " + label + ": " + JSON.stringify(calls));
    const sliderZero = composerModelFlyoutEl.children[2].children[1];
    assert.strictEqual(sliderZero.disabled, true, "slider must stay disabled in " + label);
  }

  console.log("AGY_WORKBENCH_CONTRACT_OK");
}
run().catch((err) => { console.error(err); process.exit(1); });
`;
vm.runInNewContext(code, { catPartial, catSingle, catNoEffort, catDisjoint, assert, console, process, Promise });
"""
        proc = subprocess.run(
            [node, "-e", script, str(WORKBENCH), json.dumps(cat_partial), json.dumps(cat_single),
             json.dumps(cat_no_effort), json.dumps(cat_disjoint)],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("AGY_WORKBENCH_CONTRACT_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
