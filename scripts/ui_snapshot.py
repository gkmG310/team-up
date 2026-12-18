"""Standardized headless Chrome UI snapshot tool for Team Up acceptance.

Captures light/dark themes across desktop and narrow viewports, records
``pageerror`` and console error diagnostics, writes ``manifest.json``, and can
build a dependency-free before/after comparison HTML collage.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import quote

DEFAULT_THEMES = "light,dark"
DEFAULT_VIEWPORTS = "1440x900,900x760"
DEFAULT_WAIT_UNTIL = "networkidle"
DEFAULT_TIMEOUT_MS = 30000
DEFAULT_SETTLE_MS = 400


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_themes(raw: str | None) -> list[str]:
    text = str(raw or "").strip() or DEFAULT_THEMES
    themes: list[str] = []
    for part in text.split(","):
        item = part.strip().casefold()
        if not item:
            continue
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", item):
            raise ValueError(f"invalid theme: {part!r}")
        if item not in themes:
            themes.append(item)
    if not themes:
        raise ValueError("at least one theme is required")
    return themes


def parse_viewports(raw: str | None) -> list[tuple[int, int]]:
    text = str(raw or "").strip() or DEFAULT_VIEWPORTS
    viewports: list[tuple[int, int]] = []
    for part in text.split(","):
        item = part.strip().casefold()
        if not item:
            continue
        separator = "x" if "x" in item else "×"
        if separator not in item:
            raise ValueError(f"invalid viewport: {part!r}")
        width_text, height_text = item.split(separator, 1)
        try:
            width = int(width_text.strip())
            height = int(height_text.strip())
        except ValueError as exc:
            raise ValueError(f"invalid viewport: {part!r}") from exc
        if width <= 0 or height <= 0:
            raise ValueError(f"invalid viewport: {part!r}")
        pair = (width, height)
        if pair not in viewports:
            viewports.append(pair)
    if not viewports:
        raise ValueError("at least one viewport is required")
    return viewports


def _viewport_label(shot: Mapping[str, Any]) -> str:
    raw = shot.get("viewport")
    if isinstance(raw, Mapping):
        width = raw.get("width", shot.get("width", ""))
        height = raw.get("height", shot.get("height", ""))
        if width != "" and height != "":
            return f"{width}x{height}"
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return f"{raw[0]}x{raw[1]}"
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    width = shot.get("width")
    height = shot.get("height")
    if width is not None and height is not None:
        return f"{width}x{height}"
    return ""


def _shot_file(shot: Mapping[str, Any]) -> str:
    for key in ("file", "filename", "relativePath", "path", "src", "image", "screenshot", "imagePath", "image_path"):
        value = shot.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _manifest_shots(manifest: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(manifest, Mapping):
        return []
    raw = None
    for key in ("shots", "screenshots", "images", "items"):
        value = manifest.get(key)
        if isinstance(value, (list, tuple)):
            raw = value
            break
    if raw is None:
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _manifest_base_dir(manifest: Mapping[str, Any] | None) -> Path | None:
    if not isinstance(manifest, Mapping):
        return None
    for key in ("outDir", "out_dir", "baseDir", "base_dir", "dir"):
        value = manifest.get(key)
        if value is not None and str(value).strip():
            return Path(str(value))
    return None


def _image_ref(
    manifest: Mapping[str, Any] | None,
    shot: Mapping[str, Any] | None,
    out_html: Path,
) -> str:
    if not isinstance(shot, Mapping):
        return ""
    raw = _shot_file(shot)
    if not raw:
        return ""
    base_dir = _manifest_base_dir(manifest)
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", raw) and not re.match(r"^[A-Za-z]:[\\/]", raw):
        return ""
    raw_path = Path(raw)
    if raw_path.is_absolute():
        candidate = raw_path
    elif base_dir is not None:
        candidate = base_dir / raw_path
    else:
        candidate = out_html.parent / raw_path
    if candidate.exists():
        try:
            relative = os.path.relpath(str(candidate), str(out_html.parent))
            return quote(relative.replace("\\", "/"), safe="/")
        except ValueError:
            return candidate.resolve().as_uri()
    if base_dir is not None and not raw_path.is_absolute():
        try:
            relative = os.path.relpath(str(candidate), str(out_html.parent))
            return quote(relative.replace("\\", "/"), safe="/")
        except ValueError:
            return candidate.resolve().as_uri()
    return raw if raw_path.is_absolute() else quote(raw.replace("\\", "/"), safe="/")


def _esc(value: Any) -> str:
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _shot_errors(shot: Mapping[str, Any] | None) -> tuple[list[str], list[str]]:
    if not isinstance(shot, Mapping):
        return [], []
    page_errors: list[str] = []
    console_errors: list[str] = []
    for key in ("pageErrors", "page_errors", "errors"):
        value = shot.get(key)
        if isinstance(value, (list, tuple)):
            page_errors.extend(str(item) for item in value)
        elif value:
            page_errors.append(str(value))
    for key in ("consoleErrors", "console_errors"):
        value = shot.get(key)
        if isinstance(value, (list, tuple)):
            console_errors.extend(str(item) for item in value)
        elif value:
            console_errors.append(str(value))
    return page_errors, console_errors


def _row_key(shot: Mapping[str, Any], index: int) -> tuple[str, str]:
    theme = str(shot.get("theme") or "").strip()
    viewport = _viewport_label(shot).strip()
    if theme or viewport:
        return theme, viewport
    file_name = _shot_file(shot)
    if file_name:
        return "", file_name
    return "", f"#{index}"


def _render_errors_html(page_errors: list[str], console_errors: list[str]) -> str:
    if not page_errors and not console_errors:
        return '<p class="ok">No page or console errors</p>'
    chunks: list[str] = []
    if page_errors:
        items = "".join(f"<li>{_esc(message)}</li>" for message in page_errors)
        chunks.append(f'<div class="errors"><strong>Page errors</strong><ul>{items}</ul></div>')
    if console_errors:
        items = "".join(f"<li>{_esc(message)}</li>" for message in console_errors)
        chunks.append(f'<div class="errors"><strong>Console errors</strong><ul>{items}</ul></div>')
    return "".join(chunks)


def _render_shot_panel(
    label: str,
    manifest: Mapping[str, Any] | None,
    shot: Mapping[str, Any] | None,
    out_html: Path,
) -> str:
    if not isinstance(shot, Mapping):
        return (
            f'<figure class="panel {label}" data-side="{_esc(label)}"><figcaption>'
            f'<span class="badge">{_esc(label.capitalize())}</span>'
            '<span class="muted">missing</span></figcaption><div class="missing">No snapshot</div></figure>'
        )
    raw_file = _shot_file(shot)
    src = _image_ref(manifest, shot, out_html)
    page_errors, console_errors = _shot_errors(shot)
    title = shot.get("title")
    error = shot.get("error")
    caption_parts = [f'<span class="badge">{_esc(label.capitalize())}</span>']
    if title:
        caption_parts.append(f'<span class="title">{_esc(title)}</span>')
    if raw_file:
        caption_parts.append(f'<span class="file">{_esc(raw_file)}</span>')
    image_html = (
        f'<img src="{_esc(src)}" alt="{_esc(label)} snapshot {_esc(raw_file)}" loading="lazy">'
        if src
        else '<div class="missing">No image reference</div>'
    )
    extra = f'<div class="errors"><strong>Capture failure</strong><pre>{_esc(error)}</pre></div>' if error else ""
    return (
        f'<figure class="panel {label}" data-side="{_esc(label)}">'
        f'<figcaption>{"".join(caption_parts)}</figcaption>'
        f'<div class="shot">{image_html}</div>'
        f"{extra}{_render_errors_html(page_errors, console_errors)}"
        "</figure>"
    )


def build_comparison_html(
    after_manifest: Mapping[str, Any],
    before_manifest: Mapping[str, Any] | None,
    out_html: Path,
) -> Path:
    """Write a self-contained before/after comparison collage HTML page.

    Every manifest-derived field is HTML-escaped. No extra image library is
    required: screenshots are arranged with plain HTML/CSS side-by-side rows.
    """
    output_path = Path(out_html)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    after_shots = _manifest_shots(after_manifest)
    before_shots = _manifest_shots(before_manifest)
    before_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    before_by_file: dict[str, dict[str, Any]] = {}
    for index, shot in enumerate(before_shots):
        before_by_key.setdefault(_row_key(shot, index), shot)
        file_name = _shot_file(shot)
        if file_name:
            before_by_file.setdefault(file_name, shot)
    used_before: set[int] = set()
    rows: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None, str]] = []
    after_keys: set[tuple[str, str]] = set()
    for index, shot in enumerate(after_shots):
        key = _row_key(shot, index)
        after_keys.add(key)
        before_shot = before_by_key.get(key)
        if before_shot is None:
            file_name = _shot_file(shot)
            if file_name:
                before_shot = before_by_file.get(file_name)
        if before_shot is not None:
            used_before.add(id(before_shot))
        theme = str(shot.get("theme") or "").strip()
        viewport = _viewport_label(shot).strip()
        rows.append((theme, viewport, before_shot, shot, key[1]))
    for index, shot in enumerate(before_shots):
        if id(shot) in used_before:
            continue
        theme = str(shot.get("theme") or "").strip()
        viewport = _viewport_label(shot).strip()
        rows.append((theme, viewport, shot, None, _row_key(shot, index)[1]))

    after_url = ""
    before_url = ""
    after_generated = ""
    before_generated = ""
    if isinstance(after_manifest, Mapping):
        after_url = str(after_manifest.get("url") or "")
        after_generated = str(after_manifest.get("generatedAt") or after_manifest.get("generated_at") or "")
    if isinstance(before_manifest, Mapping):
        before_url = str(before_manifest.get("url") or "")
        before_generated = str(
            before_manifest.get("generatedAt") or before_manifest.get("generated_at") or ""
        )

    sections: list[str] = []
    for theme, viewport, before_shot, after_shot, fallback_label in rows:
        heading = " · ".join(part for part in (theme, viewport or fallback_label) if part) or "snapshot"
        page_errors, console_errors = _shot_errors(after_shot)
        status_bits = []
        if page_errors:
            status_bits.append(f"{len(page_errors)} page error(s)")
        if console_errors:
            status_bits.append(f"{len(console_errors)} console error(s)")
        status = ", ".join(status_bits) if status_bits else "clean"
        sections.append(
            f'<section class="row" data-theme="{_esc(theme)}" data-viewport="{_esc(viewport)}">'
            f'<div class="row-head"><h2>{_esc(heading)}</h2><span class="status">{_esc(status)}</span></div>'
            '<div class="grid">'
            f"{_render_shot_panel('before', before_manifest, before_shot, output_path)}"
            f"{_render_shot_panel('after', after_manifest, after_shot, output_path)}"
            "</div></section>"
        )
    if not sections:
        sections.append('<p class="empty">No snapshots captured.</p>')

    meta_parts = []
    if after_url:
        meta_parts.append(f"<span><strong>After URL:</strong> {_esc(after_url)}</span>")
    if after_generated:
        meta_parts.append(f"<span><strong>After generated:</strong> {_esc(after_generated)}</span>")
    if before_url:
        meta_parts.append(f"<span><strong>Before URL:</strong> {_esc(before_url)}</span>")
    if before_generated:
        meta_parts.append(f"<span><strong>Before generated:</strong> {_esc(before_generated)}</span>")
    document = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Team Up UI Snapshot Comparison</title>
<style>
:root {{ color-scheme: light dark; font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }}
body {{ margin: 0; padding: 24px; background: #0f1117; color: #e6e8ef; }}
header {{ margin-bottom: 24px; }}
h1 {{ margin: 0 0 8px; font-size: 22px; }}
h2 {{ margin: 0; font-size: 15px; }}
.meta {{ display: flex; flex-wrap: wrap; gap: 8px 20px; margin: 4px 0; color: #aeb4c4; font-size: 12px; overflow-wrap: anywhere; }}
.row {{ margin: 0 0 28px; border: 1px solid #2a2e3a; border-radius: 12px; padding: 16px; background: #151821; }}
.row-head {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 12px; }}
.status {{ color: #aeb4c4; font-size: 12px; }}
.grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }}
@media (max-width: 900px) {{ .grid {{ grid-template-columns: 1fr; }} }}
.panel {{ margin: 0; border: 1px solid #2a2e3a; border-radius: 10px; overflow: hidden; background: #0e1016; }}
figcaption {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 10px; font-size: 12px; border-bottom: 1px solid #2a2e3a; }}
.badge {{ text-transform: uppercase; letter-spacing: .04em; font-weight: 700; color: #9fb0ff; }}
.title {{ color: #e6e8ef; }}
.file, .muted {{ color: #8890a3; overflow-wrap: anywhere; }}
.shot {{ padding: 10px; background: #1a1d27; }}
.shot img {{ display: block; max-width: 100%; height: auto; border: 1px solid #2a2e3a; border-radius: 6px; }}
.missing {{ padding: 28px; text-align: center; color: #8890a3; font-size: 13px; }}
.ok {{ margin: 0; padding: 8px 10px; color: #7dd3a8; font-size: 12px; }}
.errors {{ padding: 8px 10px; color: #ff9aa8; font-size: 12px; overflow-wrap: anywhere; }}
.errors ul {{ margin: 4px 0 0 18px; padding: 0; }}
.errors pre {{ margin: 4px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; }}
.empty {{ color: #aeb4c4; }}
</style>
</head>
<body>
<header>
<h1>Team Up UI Snapshot Comparison</h1>
<div class="meta">{"".join(meta_parts)}</div>
</header>
<main>
{"".join(sections)}
</main>
</body>
</html>
"""
    output_path.write_text(document, encoding="utf-8")
    return output_path


def _write_manifest(out_dir: Path, manifest: Mapping[str, Any]) -> Path:
    manifest_path = Path(out_dir) / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest_path


def capture_snapshots(
    url: str,
    out_dir: Path,
    *,
    themes: list[str] | None = None,
    viewports: list[tuple[int, int]] | None = None,
    wait_until: str = DEFAULT_WAIT_UNTIL,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    settle_ms: int = DEFAULT_SETTLE_MS,
) -> dict[str, Any]:
    """Capture screenshots with headless system Chrome and write manifest.json."""
    theme_list = list(themes) if themes else parse_themes(DEFAULT_THEMES)
    viewport_list = list(viewports) if viewports else parse_viewports(DEFAULT_VIEWPORTS)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
    except Exception as exc:  # pragma: no cover - environment dependent
        raise RuntimeError("playwright is required for ui_snapshot capture") from exc

    shots: list[dict[str, Any]] = []
    top_page_errors: list[str] = []
    top_console_errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            for theme in theme_list:
                first_width, first_height = viewport_list[0]
                context = browser.new_context(
                    viewport={"width": first_width, "height": first_height}
                )
                try:
                    context.add_init_script(
                        "try { window.localStorage.setItem('teamup_v4_theme', "
                        + json.dumps(theme)
                        + "); } catch (e) {}"
                    )
                    for width, height in viewport_list:
                        page_errors: list[str] = []
                        console_errors: list[str] = []
                        page = context.new_page()
                        page.set_viewport_size({"width": width, "height": height})
                        page.on("pageerror", lambda exc, bucket=page_errors: bucket.append(str(exc)))
                        page.on(
                            "console",
                            lambda msg, bucket=console_errors: bucket.append(msg.text)
                            if getattr(msg, "type", None) == "error"
                            else None,
                        )
                        viewport_label = f"{width}x{height}"
                        filename = f"{theme}-{viewport_label}.png"
                        screenshot_path = out_path / filename
                        shot: dict[str, Any] = {
                            "theme": theme,
                            "viewport": viewport_label,
                            "width": width,
                            "height": height,
                            "file": "",
                            "title": "",
                            "pageErrors": [],
                            "consoleErrors": [],
                        }
                        try:
                            try:
                                page.goto(url, wait_until=wait_until, timeout=timeout_ms)
                            except PlaywrightTimeoutError:
                                if wait_until != "networkidle":
                                    raise
                                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                            try:
                                page.wait_for_timeout(settle_ms)
                            except Exception:
                                pass
                            try:
                                shot["title"] = str(page.title())
                            except Exception:
                                shot["title"] = ""
                            page.screenshot(path=str(screenshot_path), full_page=False)
                            shot["file"] = filename
                        except Exception as exc:
                            shot["error"] = str(exc)
                            page_errors.append(f"capture failed: {exc}")
                        finally:
                            shot["pageErrors"] = list(page_errors)
                            shot["consoleErrors"] = list(console_errors)
                            try:
                                page.close()
                            except Exception:
                                pass
                        top_page_errors.extend(shot["pageErrors"])
                        top_console_errors.extend(shot["consoleErrors"])
                        shots.append(shot)
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    manifest: dict[str, Any] = {
        "url": url,
        "generatedAt": _utcnow(),
        "outDir": str(out_path.resolve()),
        "waitUntil": wait_until,
        "themes": theme_list,
        "viewports": [f"{width}x{height}" for width, height in viewport_list],
        "shots": shots,
        "shotCount": len(shots),
        "pageErrors": _dedupe_strings(top_page_errors),
        "consoleErrors": _dedupe_strings(top_console_errors),
    }
    _write_manifest(out_path, manifest)
    return manifest


def _dedupe_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def load_manifest(path: Path) -> dict[str, Any]:
    target = Path(path)
    if target.is_dir():
        target = target / "manifest.json"
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"invalid manifest: {target}")
    if not data.get("outDir"):
        data["outDir"] = str(target.parent.resolve())
    return data


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ui_snapshot",
        description="Capture standardized headless Chrome screenshots for Team Up UI acceptance.",
    )
    parser.add_argument("--url", required=True, help="Workbench URL to capture")
    parser.add_argument("--out-dir", required=True, type=Path, help="Directory for screenshots and manifest.json")
    parser.add_argument("--themes", default=DEFAULT_THEMES, help="Comma-separated themes (default: light,dark)")
    parser.add_argument(
        "--viewports",
        default=DEFAULT_VIEWPORTS,
        help="Comma-separated WIDTHxHEIGHT viewports (default: 1440x900,900x760)",
    )
    parser.add_argument(
        "--compare-before",
        type=Path,
        default=None,
        help="Directory (or manifest.json) from an earlier run to compare against",
    )
    parser.add_argument(
        "--wait-until",
        default=DEFAULT_WAIT_UNTIL,
        choices=("commit", "domcontentloaded", "load", "networkidle"),
        help="Playwright navigation wait condition (default: networkidle)",
    )
    parser.add_argument(
        "--settle-ms",
        type=int,
        default=DEFAULT_SETTLE_MS,
        help="Additional page settle time before capture (default: 400)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        themes = parse_themes(args.themes)
        viewports = parse_viewports(args.viewports)
        out_dir = Path(args.out_dir)
        manifest = capture_snapshots(
            str(args.url),
            out_dir,
            themes=themes,
            viewports=viewports,
            wait_until=args.wait_until,
            settle_ms=args.settle_ms,
        )
        comparison_path: Path | None = None
        if args.compare_before is not None:
            before_path = Path(args.compare_before)
            before_manifest = load_manifest(before_path)
            before_dir = before_path if before_path.is_dir() else before_path.parent
            before_manifest["outDir"] = str(before_dir.resolve())
            comparison_path = build_comparison_html(
                manifest,
                before_manifest,
                out_dir / "comparison.html",
            )
        capture_failed = any(shot.get("error") for shot in _manifest_shots(manifest))
        summary = {
            "ok": not capture_failed,
            "manifest": str(out_dir / "manifest.json"),
            "shotCount": manifest.get("shotCount", 0),
            "pageErrors": manifest.get("pageErrors", []),
            "consoleErrors": manifest.get("consoleErrors", []),
            "comparisonHtml": str(comparison_path) if comparison_path is not None else "",
        }
        sys.stdout.buffer.write((json.dumps(summary, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
        return 1 if capture_failed else 0
    except Exception as exc:
        payload = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n"
        sys.stderr.buffer.write(payload.encode("utf-8"))
        sys.stderr.buffer.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
