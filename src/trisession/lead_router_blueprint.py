"""Blueprint planning, path extraction, model override validation, and revision for lead_router."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import copy
import hashlib
import inspect
import json
from pathlib import Path
import re
import sys
from typing import Any
import uuid

from .lead_router_stream import sanitize_draft_text, sanitize_transcript_text


def _lr():
    mod = sys.modules.get("trisession.lead_router")
    if mod is not None:
        return mod
    from . import lead_router as _mod
    return _mod


def _infer_complexity_tier(prompt: str) -> str:
    lower = prompt.casefold()
    has_fe = any(tok in lower for tok in _lr()._FRONTEND_HINTS)
    has_be = any(tok in lower for tok in _lr()._BACKEND_HINTS)
    has_complex = any(tok in lower for tok in _lr()._COMPLEX_ARCH_HINTS)
    if has_complex or (has_fe and has_be) or len(prompt.strip()) > 160:
        return "L2"
    if len(prompt.strip()) <= 36 and not has_complex and not (has_fe and has_be):
        return "L0"
    return "L1"


def _extract_host_model_ids(models_catalog: Any, role: str) -> list[str] | None:
    if not isinstance(models_catalog, Mapping):
        return None
    roles_map = models_catalog.get("roles") if isinstance(models_catalog.get("roles"), Mapping) else None
    hosts_map = models_catalog.get("hosts") if isinstance(models_catalog.get("hosts"), Mapping) else None
    models_map = models_catalog.get("models") if isinstance(models_catalog.get("models"), Mapping) else None
    raw_entry = None
    has_catalog = False
    if roles_map is not None:
        has_catalog = True
        raw_entry = roles_map.get(role)
    elif hosts_map is not None:
        has_catalog = True
        raw_entry = hosts_map.get(role)
    elif models_map is not None:
        has_catalog = True
        raw_entry = models_map.get(role)
    elif role in models_catalog:
        has_catalog = True
        raw_entry = models_catalog[role]
    if raw_entry is None:
        return [] if has_catalog else None
    if isinstance(raw_entry, Mapping) and raw_entry.get("supportsCliOverride") is False:
        if role == "zcode" and raw_entry.get("supportsEffortOverride") is True and not raw_entry.get("stale"):
            default = raw_entry.get("defaultModel")
            return [default] if isinstance(default, str) else []
        return []
    raw_list: list[Any] = []
    if isinstance(raw_entry, Mapping):
        if isinstance(raw_entry.get("availableModels"), list):
            raw_list = raw_entry["availableModels"]
        elif isinstance(raw_entry.get("models"), list):
            raw_list = raw_entry["models"]
        elif isinstance(raw_entry.get("available"), list):
            raw_list = raw_entry["available"]
    elif isinstance(raw_entry, list):
        raw_list = raw_entry
    else:
        return None
    ids: list[str] = []
    for item in raw_list:
        if isinstance(item, str) and item.strip():
            ids.append(item.strip())
        elif isinstance(item, Mapping):
            mid = item.get("id") or item.get("modelId")
            if isinstance(mid, str) and mid.strip():
                ids.append(mid.strip())
    return ids


def _validate_model_override_value(
    role: str,
    model_id: object,
    *,
    models_catalog: Any = None,
) -> str:
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("bad_model_override")
    cleaned = model_id.strip()
    if cleaned.startswith("-") or not _lr()._MODEL_OVERRIDE_ID_RE.fullmatch(cleaned):
        raise ValueError("bad_model_override")

    probe_mod = _lr()._get_model_probe()
    catalog = models_catalog
    if catalog is None and probe_mod is not None and callable(getattr(probe_mod, "probe_host_models", None)):
        try:
            catalog = probe_mod.probe_host_models()
        except Exception:
            catalog = None

    validate_fn = getattr(probe_mod, "validate_model_override", None) if probe_mod is not None else None
    if callable(validate_fn):
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(validate_fn)
            params = sig.parameters
            if "catalog" in params:
                kwargs["catalog"] = catalog
            elif "models" in params:
                kwargs["models"] = catalog
            elif "allowed_models" in params:
                kwargs["allowed_models"] = _extract_host_model_ids(catalog, role)
            elif "available_models" in params:
                kwargs["available_models"] = _extract_host_model_ids(catalog, role)
            pos_count = sum(
                1
                for p in params.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            if pos_count >= 2:
                res = validate_fn(role, cleaned, **kwargs)
            elif "role" in params and "model_id" in params:
                res = validate_fn(role=role, model_id=cleaned, **kwargs)
            else:
                res = validate_fn(cleaned, **kwargs)
        except ValueError:
            raise ValueError("bad_model_override") from None
        except Exception:
            raise ValueError("bad_model_override") from None
        if res is False or (isinstance(res, Mapping) and res.get("ok") is False):
            raise ValueError("bad_model_override")
        # Always enforce local catalog match; fail closed if catalog unavailable.
        host_ids = _extract_host_model_ids(catalog, role)
        if host_ids is None or cleaned not in host_ids:
            raise ValueError("bad_model_override")
        return cleaned

    host_ids = _extract_host_model_ids(catalog, role)
    if host_ids is None or cleaned not in host_ids:
        raise ValueError("bad_model_override")
    return cleaned


def _blueprint_worker_mentions(prompt: str) -> tuple[set[str], set[str]]:
    role_prompt = re.sub(r"(?<![A-Za-z0-9_])open[\s_-]?code[\s_-]+go(?![A-Za-z0-9_])",
                         "", prompt, flags=re.IGNORECASE)
    included: set[str] = set()
    excluded: set[str] = set()
    for clause in re.split(r"[；;。！？!?，,\n]", role_prompt):
        if clause.strip().startswith(("上次", "此前", "之前", "上一单", "上一轮", "历史")):
            continue
        pieces = re.split(r"(?:不要|无需|禁止|排除|跳过|不(?:调用|安排|派给|用|启用|使用))"
                          r"|\b(?:do not|don't|exclude|without)\b", clause, maxsplit=1, flags=re.I)
        for part, roles in zip(pieces, (included, excluded)):
            roles.update(_lr()._detect_mentioned_roles(part))
            if re.search(r"(?<![A-Za-z0-9_])z[ -]?code(?![A-Za-z0-9_])", part, re.I):
                roles.add("zcode")
    return included - excluded, excluded


_BLUEPRINT_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".teamup-pydeps", ".pytest_cache", ".mypy_cache",
})
_BLUEPRINT_FRONTEND_EXTS = frozenset({
    ".html", ".htm", ".css", ".scss", ".less", ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
})
_BLUEPRINT_FRONTEND_DIRS = ("window", "frontend", "web", "client", "ui", "pages", "views", "public")
_BLUEPRINT_BACKEND_DIRS = ("src", "backend", "server", "api", "app", "lib", "core", "scripts", "tests", "docs")
_BLUEPRINT_RUNTIME_NAMES = frozenset({"node.js", "next.js", "vue.js", "react.js", "nuxt.js", "express.js", "three.js"})
_KNOWN_FILE_EXTS = r"(?:md|txt|py|js|ts|tsx|jsx|css|html|json|toml|yaml|yml|sql|ps1|sh|cmd|bat|rs|go|java|cpp|c|h|hpp|xml|ini|cfg)"
_QUOTED_PATH_RE = re.compile(r"""["'`「『]([^"'`「『\r\n]{1,128})["'`」』]""")
_SPACED_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_:/\\.-])([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+(?:\s+[A-Za-z0-9._-]+){{1,3}})\.{_KNOWN_FILE_EXTS})(?![A-Za-z0-9_.-])",
    re.I,
)
_SLASH_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:/\\.-])([A-Za-z0-9._-]+(?:[/\\][A-Za-z0-9._*-]+)+)(?![A-Za-z0-9_.-])")
_FILE_EXT_RE = re.compile(
    rf"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_-]+\.{_KNOWN_FILE_EXTS})(?![A-Za-z0-9_.-])",
    re.I,
)
_BP_REF_OR_NEG_MARKER_RE = re.compile(
    r"(?:仅作参考|只作参考|作为参考|当作参考|供参考|参考|参照着?|对照|依据|根据|基于|模仿|仿照|借鉴|查看|阅读|读一下|"
    r"(?:不要|别|勿|禁止|切勿|严禁|不得|无需|不用|不(?:去|要|能|允许)?)(?:直接)?(?:修改|改动|改写|改|写|编辑|动|更新|删除|替换)|"
    r"保留原样|保持不变|不要动|别动)"
)
_BP_SUFFIX_REF_GAP_RE = re.compile(r"^[\s\"'`」』]*(?:文件|内容|目录|部分|内容)?[\s]*(?:也|都|均|只|仅|作|为|当|供|可|可以|是|请)?[\s]*$")
_BP_WRITE_MARKER_RE = re.compile(
    r"(?:(?:只|仅)(?:修改|改动|改写|改|编辑|更新|替换)|"
    r"修改|改动|改写|改一下|改成|改为|修复|修一下|更新|编辑|重写|替换|新增|添加|新建|创建|删除|移除|调整|重构|实现|编写|补齐|加上|升级|优化)"
)
_BP_CREATE_MARKER_RE = re.compile(r"(?:新增|新建|创建|添加|生成|补齐)")
_BP_CLAUSE_MARKER_RE = re.compile(
    f"(?P<ref>{_BP_REF_OR_NEG_MARKER_RE.pattern})|(?P<write>{_BP_WRITE_MARKER_RE.pattern})"
)


def _normalize_blueprint_exclusive_path(raw: object) -> str:
    from .dispatch_spec import normalize_exclusive_path

    if not isinstance(raw, str):
        raise ValueError("invalid_exclusive_paths")
    s = raw.strip().replace("\\", "/")
    if s in ("*", ".", "./", "/**"):
        return "*"
    while s.startswith("./"):
        s = s[2:]
    try:
        return normalize_exclusive_path(s)
    except ValueError as exc:
        raise ValueError("invalid_exclusive_paths") from exc


def _discover_repo_top_dirs(repo_root: Path | None) -> list[str]:
    if repo_root is None or not repo_root.is_dir():
        return []
    dirs: list[str] = []
    try:
        for child in sorted(repo_root.iterdir(), key=lambda p: p.name.casefold()):
            name = child.name
            if not child.is_dir() or name.startswith(".") or name.casefold() in _BLUEPRINT_SKIP_DIRS:
                continue
            dirs.append(name)
    except OSError:
        return []
    return dirs


def _discover_repo_spaced_paths(repo_root: Path | None, *, max_files: int = 1500) -> list[str]:
    if repo_root is None or not repo_root.is_dir():
        return []
    found: list[str] = []
    seen = 0
    stack: list[Path] = [repo_root]
    while stack and seen < max_files:
        cur = stack.pop()
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            if entry.is_dir():
                if name.casefold() in _BLUEPRINT_SKIP_DIRS:
                    continue
                stack.append(entry)
                continue
            seen += 1
            if seen > max_files:
                break
            try:
                rel = entry.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if " " in rel:
                found.append(rel)
    found.sort(key=len, reverse=True)
    return found


def _extract_paths_from_segment(
    segment: str,
    *,
    repo_root: Path | None,
    repo_top_files: dict[str, str],
    spaced_repo_paths: list[str],
) -> tuple[list[str], bool]:
    from .dispatch_spec import normalize_exclusive_path, paths_overlap

    work = re.sub(r"https?://\S+", " ", segment)
    work = re.sub(r"(?<![A-Za-z0-9_])opencode-go/[A-Za-z0-9._-]+", " ", work, flags=re.I)
    raw_candidates: list[str] = []
    had_invalid_or_ambiguous = False

    def _consume_quoted(m: re.Match[str]) -> str:
        inner = m.group(1).strip().replace("\\", "/")
        if "/" in inner or _FILE_EXT_RE.fullmatch(inner):
            raw_candidates.append(inner)
            return " "
        return m.group(0)

    work = _QUOTED_PATH_RE.sub(_consume_quoted, work)

    for rel_spaced in spaced_repo_paths:
        pat = re.compile(rf"(?<![A-Za-z0-9_./\\-]){re.escape(rel_spaced)}(?![A-Za-z0-9_.-])", re.I)
        if pat.search(work):
            raw_candidates.append(rel_spaced)
            work = pat.sub(" ", work)

    def _consume_spaced(m: re.Match[str]) -> str:
        raw_candidates.append(m.group(1))
        return " "

    work = _SPACED_PATH_RE.sub(_consume_spaced, work)

    for m in _SLASH_PATH_RE.finditer(work):
        raw_candidates.append(m.group(1))
    work = _SLASH_PATH_RE.sub(" ", work)
    for m in _FILE_EXT_RE.finditer(work):
        raw_candidates.append(m.group(1))

    if repo_top_files:
        for stem_key, real_name in repo_top_files.items():
            if "." not in stem_key and re.search(rf"(?<![A-Za-z0-9_]){re.escape(stem_key)}(?![A-Za-z0-9_])", work, re.I):
                raw_candidates.append(real_name)

    resolved: list[str] = []
    for cand in raw_candidates:
        s = cand.strip().replace("\\", "/")
        while s.startswith("./"):
            s = s[2:]
        if not s or re.match(r"^\d+\.\d+", s):
            continue
        if "/" not in s and s.casefold() in _BLUEPRINT_RUNTIME_NAMES:
            if not (repo_root is not None and (repo_root / s).exists()):
                continue
        try:
            norm = normalize_exclusive_path(s)
        except ValueError:
            had_invalid_or_ambiguous = True
            continue
        if repo_root is not None and repo_root.is_dir():
            exact = repo_top_files.get(norm.casefold())
            if exact and "/" not in norm:
                norm = exact
        if any(norm.casefold() == prev.casefold() for prev in resolved):
            continue
        if any(paths_overlap(prev, norm) and len(prev) <= len(norm) for prev in resolved):
            continue
        resolved = [prev for prev in resolved if not (paths_overlap(prev, norm) and len(norm) < len(prev))]
        resolved.append(norm)
    return resolved, had_invalid_or_ambiguous


def _extract_prompt_target_paths(prompt: str, repo_root: Path | None = None) -> tuple[list[str], bool]:
    from .dispatch_spec import paths_overlap

    repo_top_files: dict[str, str] = {}
    if repo_root is not None and repo_root.is_dir():
        try:
            for child in sorted(repo_root.iterdir(), key=lambda p: p.name.casefold()):
                if child.is_file() and not child.name.startswith("."):
                    repo_top_files[child.name.casefold()] = child.name
                    stem = child.stem.casefold()
                    if len(stem) >= 4 and stem not in repo_top_files:
                        repo_top_files[stem] = child.name
        except OSError:
            pass
    spaced_repo_paths = _discover_repo_spaced_paths(repo_root)

    write_candidates: list[str] = []
    excluded_paths: list[str] = []
    ambiguous_candidates: list[str] = []
    had_ambiguity = False

    clauses = [c.strip() for c in re.split(r"[。！？!?\n；;，,]+", prompt) if c.strip()]
    for clause in clauses:
        matches = list(_BP_CLAUSE_MARKER_RE.finditer(clause))
        if not matches:
            segs, bad = _extract_paths_from_segment(
                clause, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            ambiguous_candidates.extend(segs)
            continue
        kinds = ["ref" if m.lastgroup == "ref" else "write" for m in matches]
        if all(k == "ref" for k in kinds):
            segs, bad = _extract_paths_from_segment(
                clause, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            excluded_paths.extend(segs)
            continue
        if all(k == "write" for k in kinds):
            segs, bad = _extract_paths_from_segment(
                clause, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            write_candidates.extend(segs)
            continue
        # Mixed clause: split by marker spans; leading prefix before first marker belongs to that first marker
        prefix = clause[:matches[0].start()].strip()
        if prefix:
            segs, bad = _extract_paths_from_segment(
                prefix, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            if matches[0].lastgroup == "ref":
                excluded_paths.extend(segs)
            elif re.search(r"(?:把|将|对)", prefix):
                write_candidates.extend(segs)
            elif segs:
                had_ambiguity = True
                write_candidates.extend(segs)
        for idx, m in enumerate(matches):
            next_m = matches[idx + 1] if idx + 1 < len(matches) else None
            end = next_m.start() if next_m is not None else len(clause)
            span_txt = clause[m.end():end]
            segs, bad = _extract_paths_from_segment(
                span_txt, repo_root=repo_root, repo_top_files=repo_top_files, spaced_repo_paths=spaced_repo_paths,
            )
            had_ambiguity = had_ambiguity or bad
            if m.lastgroup == "ref":
                excluded_paths.extend(segs)
            elif next_m is not None and next_m.lastgroup == "ref" and segs:
                # Bridge between a write marker and a trailing ref/neg modifier (e.g. "修改 A 时 B 仅作参考"):
                # any path directly preceding the trailing ref modifier belongs to excluded_paths,
                # and mixed-bridge clauses stay in human review.
                had_ambiguity = True
                span_low = span_txt.casefold()
                for seg in segs:
                    pos = span_low.rfind(seg.casefold())
                    tail_after = span_txt[pos + len(seg):] if pos >= 0 else ""
                    if pos >= 0 and _BP_SUFFIX_REF_GAP_RE.fullmatch(tail_after):
                        excluded_paths.append(seg)
                    else:
                        write_candidates.append(seg)
            else:
                write_candidates.extend(segs)

    # Deduplicate and subtract excluded reference/forbidden paths (excluded ALWAYS wins;
    # if a write dir encloses an excluded subpath, set-subtraction cannot be represented -> force human review)
    if not write_candidates and ambiguous_candidates and _BP_WRITE_MARKER_RE.search(prompt):
        write_candidates = list(ambiguous_candidates)
        had_ambiguity = True

    final_paths: list[str] = []
    for p in write_candidates:
        p_cf = p.casefold()
        is_excluded = False
        for ex in excluded_paths:
            ex_cf = ex.casefold()
            if p_cf == ex_cf or p_cf.startswith(ex_cf + "/"):
                is_excluded = True
                break
            if ex_cf.startswith(p_cf + "/") or paths_overlap(p, ex):
                # Directory-minus-subpath exclusion cannot be expressed in exclusivePaths -> must pause for review
                had_ambiguity = True
        if is_excluded:
            continue
        if any(p_cf == prev.casefold() for prev in final_paths):
            continue
        if any(paths_overlap(prev, p) and len(prev) <= len(p) for prev in final_paths):
            continue
        final_paths = [prev for prev in final_paths if not (paths_overlap(prev, p) and len(p) < len(prev))]
        final_paths.append(p)

    if not final_paths:
        return [], False

    # Verify extracted targets against real repo when available; non-existent non-creation paths stay unresolved (human review)
    is_creation = bool(_BP_CREATE_MARKER_RE.search(prompt))
    all_verified = not had_ambiguity
    if repo_root is not None and repo_root.is_dir():
        for p in final_paths:
            target_disk = repo_root / p
            if target_disk.exists():
                continue
            if is_creation and target_disk.parent.is_dir():
                continue
            all_verified = False
            break
    return final_paths, all_verified


def _is_frontend_path(path: str) -> bool:
    low = path.casefold()
    first = low.split("/", 1)[0]
    if first in _BLUEPRINT_FRONTEND_DIRS:
        return True
    dot = low.rfind(".")
    return dot != -1 and low[dot:] in _BLUEPRINT_FRONTEND_EXTS


def _assign_blueprint_paths(
    workers: list[str],
    *,
    explicit_paths: list[str],
    repo_dirs: list[str],
    single_worker: bool,
) -> tuple[dict[str, list[str]], bool]:
    if not workers:
        return {}, False
    if explicit_paths:
        if single_worker or len(workers) == 1:
            return {workers[0]: list(explicit_paths)}, True
        buckets: dict[str, list[str]] = {w: [] for w in workers}
        fe_workers = [w for w in workers if w == "kimicode"]
        other_workers = [w for w in workers if w != "kimicode"] or list(workers)
        rr = 0
        for p in explicit_paths:
            if fe_workers and _is_frontend_path(p):
                buckets[fe_workers[0]].append(p)
            else:
                target = other_workers[rr % len(other_workers)]
                buckets[target].append(p)
                rr += 1
        assigned = {w: ps for w, ps in buckets.items() if ps}
        return assigned, True

    if single_worker or len(workers) == 1:
        return {workers[0]: ["*"]}, False

    if len(repo_dirs) < 2:
        return {}, False

    used: set[str] = set()
    dir_by_cf = {d.casefold(): d for d in repo_dirs}
    assigned_dirs: dict[str, list[str]] = {}
    for w in workers:
        prefs = _BLUEPRINT_FRONTEND_DIRS if w == "kimicode" else _BLUEPRINT_BACKEND_DIRS
        picked = next((dir_by_cf[p] for p in prefs if p in dir_by_cf and dir_by_cf[p] not in used), None)
        if picked is None:
            picked = next((d for d in repo_dirs if d not in used), None)
        if picked is not None:
            used.add(picked)
            assigned_dirs[w] = [picked]
    if len(assigned_dirs) < 2:
        return {}, False
    return assigned_dirs, False


def _build_blueprint_strategies(
    prompt: str,
    *,
    lead_role: str,
    complexity_tier: str,
    quotas: Mapping[str, Any] | None = None,
    ops_state: Mapping[str, Any] | None = None,
    allow_zcode: bool = False,
    excluded_workers: Iterable[str] = (),
    allowed_roles: Iterable[str] | None = None,
    repo_root: Path | str | None = None,
) -> list[dict[str, Any]]:
    del ops_state
    title = _lr()._derive_title(prompt)
    scope = _lr()._infer_scope(prompt)
    projected = _lr()._project_quotas(quotas)
    allowed_set = {str(r).strip().lower() for r in allowed_roles} if allowed_roles is not None else None
    mentioned, excluded = _blueprint_worker_mentions(prompt)
    excluded.update(excluded_workers)
    if not allow_zcode:
        excluded.add("zcode")
    if allowed_set is not None:
        mentioned = {r for r in mentioned if r in allowed_set}
    mentioned.difference_update(excluded)
    mentioned.discard(lead_role)
    requested_zcode = allow_zcode and "zcode" in mentioned
    explicit_workers = [r for r in _lr().ROLES if r in mentioned and r != "zcode"]
    if requested_zcode:
        explicit_workers.insert(0, "zcode")
    worker_candidates = list(explicit_workers)
    if not worker_candidates:
        rule_res = _lr()._rule_plan(prompt, {})
        worker_candidates = [
            sub["role"] for sub in rule_res["subtasks"]
            if sub["role"] not in excluded | {lead_role}
            and (allowed_set is None or sub["role"] in allowed_set)
        ]

    other_ctrl = "antigravity" if lead_role == "codex" else "codex"
    fallback_pool = list(
        ("dsh", "opencode", "kimicode", other_ctrl)
        if lead_role == "antigravity"
        else ("dsh", "opencode", "kimicode", "antigravity")
    )
    if allowed_roles is not None:
        for extra_r in allowed_roles:
            er = str(extra_r).strip().lower() if isinstance(extra_r, str) else ""
            if er and er != lead_role and er not in fallback_pool:
                fallback_pool.append(er)
    if not explicit_workers:
        for cand in fallback_pool:
            if (
                cand not in worker_candidates
                and cand not in excluded
                and cand != lead_role
                and (allowed_set is None or cand in allowed_set)
            ):
                healthy, _ = _lr()._assess_role_quota(cand, projected)
                if healthy or len(worker_candidates) < 2:
                    worker_candidates.append(cand)
            if len(worker_candidates) >= 3:
                break

    multi_workers = worker_candidates if explicit_workers else worker_candidates[:4]
    if not multi_workers:
        raise ValueError("blueprint_no_workers")
    dual_worker = other_ctrl if not explicit_workers and other_ctrl in multi_workers else multi_workers[0]

    repo_path = Path(repo_root) if repo_root else None
    explicit_paths, explicit_verified = _extract_prompt_target_paths(prompt, repo_path)
    repo_dirs = _discover_repo_top_dirs(repo_path)

    def _strategy_entry(
        sid: str, label: str, desc: str, ep_map: dict[str, list[str]], paths_resolved: bool,
    ) -> dict[str, Any]:
        plan_map: dict[str, str] = {
            lead_role: sanitize_draft_text(
                f"担任 {lead_role} 主控：统筹方案边界、派工与只读汇总（任务：{title}）",
                max_chars=1200,
            )
        }
        for wr in ep_map:
            plan_map[wr] = sanitize_draft_text(_lr()._default_deliverable_for(wr, prompt, title), max_chars=1200)
        return {
            "id": sid,
            "label": label,
            "description": desc,
            "leadRole": lead_role,
            "scope": scope,
            "complexityTier": complexity_tier,
            "plan": plan_map,
            "exclusivePaths": ep_map,
            "pathsResolved": bool(paths_resolved),
        }

    strategies: list[dict[str, Any]] = []
    multi_ep, multi_resolved = _assign_blueprint_paths(
        multi_workers, explicit_paths=explicit_paths, repo_dirs=repo_dirs, single_worker=False,
    )
    if len(multi_ep) >= 2:
        strategies.append(_strategy_entry(
            "multi", "多端并行", "多执行端按隔离写域并行推进并由主控收口",
            multi_ep, bool(multi_resolved and explicit_verified),
        ))
    dual_ep, dual_resolved = _assign_blueprint_paths(
        [dual_worker], explicit_paths=explicit_paths, repo_dirs=repo_dirs, single_worker=True,
    )
    strategies.append(_strategy_entry(
        "dual", "双核精简", "主控与单核心执行端精简协作，减少协调开销",
        dual_ep, bool(dual_resolved and explicit_verified),
    ))
    return strategies


def compute_blueprint_digest(blueprint: Mapping[str, Any]) -> str:
    """Bind a blueprint and any worker effort overrides to the signed approval."""
    from .dispatch_spec import normalize_dispatch_pool

    gates_raw = blueprint.get("gates") if isinstance(blueprint.get("gates"), Mapping) else {}
    ep_raw = blueprint.get("exclusivePaths") if isinstance(blueprint.get("exclusivePaths"), Mapping) else {}
    ep_norm = {
        str(k): [str(p) for p in v]
        for k, v in sorted(ep_raw.items())
        if isinstance(v, Iterable) and not isinstance(v, (str, bytes))
    }
    plan_raw = blueprint.get("plan") if isinstance(blueprint.get("plan"), Mapping) else {}
    mo_raw = blueprint.get("modelOverrides") if isinstance(blueprint.get("modelOverrides"), Mapping) else {}
    payload = {
        "projectId": str(blueprint.get("projectId") or "proj-default"),
        "baseCommit": str(blueprint.get("baseCommit") or ""),
        "blueprintId": str(blueprint.get("blueprintId") or ""),
        "revision": int(blueprint.get("revision") or 1),
        "leadRole": str(blueprint.get("leadRole") or "codex"),
        "strategyId": str(blueprint.get("strategyId") or "multi"),
        "complexityTier": str(blueprint.get("complexityTier") or "L1"),
        "plan": {str(k): str(v) for k, v in sorted(plan_raw.items())},
        "exclusivePaths": ep_norm,
        "modelOverrides": {str(k): str(v) for k, v in sorted(mo_raw.items())},
        "gates": {
            "gate1": True,
            "gate2": bool(gates_raw.get("gate2", False)),
            "gate3": bool(gates_raw.get("gate3", False)),
            "gate4": True,
        },
        "maxReviewRounds": int(blueprint.get("maxReviewRounds") or 2),
    }
    for key in ("projectWorkspace", "goal", "readonlyMounts"):
        if key in blueprint:
            payload[key] = blueprint[key]
    if blueprint.get("effortOverrides"):
        payload["effortOverrides"] = blueprint["effortOverrides"]
    if blueprint.get("executionModes"):
        payload["executionModes"] = blueprint["executionModes"]
    pool = normalize_dispatch_pool(blueprint)
    if pool:
        payload.update(pool)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_blueprint(
    prompt: str,
    *,
    lead_role: str | None = None,
    strategy_id: str | None = None,
    base_commit: str = "",
    project_id: str = "",
    quotas: Mapping[str, Any] | None = None,
    models: Mapping[str, Any] | None = None,
    ops_state: Mapping[str, Any] | None = None,
    blueprint_id: str | None = None,
    allow_zcode: bool = False,
    allowed_roles: Iterable[str] | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Build a read-only Team up 2.0 lead blueprint with canonical blueprintDigest."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    from .dispatch_spec import MAX_DISPATCH_TEXT

    if len(prompt) > MAX_DISPATCH_TEXT:
        raise ValueError("prompt_too_long_max_8000")
    clean_prompt = sanitize_transcript_text(prompt, max_chars=MAX_DISPATCH_TEXT)
    if not clean_prompt:
        raise ValueError("prompt must be a non-empty string")

    effective_lead = _lr()._resolve_lead_role(lead_role) or "codex"
    proj_id = str(project_id or "").strip() or "proj-default"
    if not _lr()._PROJECT_ID_RE.fullmatch(proj_id):
        raise ValueError("invalid_project_id")
    if not isinstance(base_commit, str):
        raise ValueError("invalid_base_commit")
    clean_base = base_commit.strip()

    tier = _infer_complexity_tier(clean_prompt)
    allowed_set = {str(r).strip().lower() for r in allowed_roles} if allowed_roles is not None else None
    if strategy_id is not None:
        if not isinstance(strategy_id, str) or strategy_id.strip().lower() not in _lr()._STRATEGY_IDS:
            raise ValueError("invalid_strategy_id")
        active_sid = strategy_id.strip().lower()
    else:
        named, _excluded = _blueprint_worker_mentions(clean_prompt)
        if not allow_zcode:
            named.discard("zcode")
        if allowed_set is not None:
            named = {r for r in named if r in allowed_set}
        active_sid = "dual" if tier == "L0" and len(named - {effective_lead}) < 2 else "multi"

    bp_id = str(blueprint_id or "").strip() or f"bp-{uuid.uuid4().hex[:16]}"
    strategies = _build_blueprint_strategies(
        clean_prompt,
        lead_role=effective_lead,
        complexity_tier=tier,
        quotas=quotas,
        ops_state=ops_state,
        allow_zcode=allow_zcode,
        allowed_roles=allowed_set,
        repo_root=repo_root,
    )
    active_strategy = next((s for s in strategies if s["id"] == active_sid), strategies[0])
    active_sid = str(active_strategy["id"])

    scope_guess = _lr()._infer_scope(clean_prompt)
    gates = {
        "gate1": True,
        "gate2": bool(tier == "L2" or scope_guess in ("frontend", "fullstack")),
        "gate3": bool(tier in ("L1", "L2")),
        "gate4": True,
    }

    bp: dict[str, Any] = {
        "blueprintId": bp_id,
        "revision": 1,
        "projectId": proj_id,
        "baseCommit": clean_base,
        "title": _lr()._derive_title(clean_prompt),
        "scope": scope_guess,
        "prompt": clean_prompt,
        "leadRole": effective_lead,
        "strategyId": active_sid,
        "complexityTier": tier,
        "strategies": strategies,
        "plan": copy.deepcopy(active_strategy["plan"]),
        "exclusivePaths": copy.deepcopy(active_strategy["exclusivePaths"]),
        "pathsResolved": bool(active_strategy.get("pathsResolved", False)),
        "modelOverrides": {},
        "gates": gates,
        "maxReviewRounds": 2,
        "inlineComments": [],
    }
    if isinstance(models, Mapping):
        bp["availableModels"] = copy.deepcopy(dict(models))
    bp["blueprintDigest"] = compute_blueprint_digest(bp)
    return bp


def revise_blueprint(
    blueprint: Mapping[str, Any],
    *,
    expected_revision: int,
    strategy_id: str | None = None,
    lead_role: str | None = None,
    inline_comments: Iterable[Any] | None = None,
    mutations: Mapping[str, Any] | None = None,
    models: Mapping[str, Any] | None = None,
    allowed_roles: Iterable[str] | None = None,
    allow_zcode: bool | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Revise a blueprint with optimistic revision concurrency check and digest recomputation."""
    if not isinstance(blueprint, Mapping) or type(blueprint.get("revision")) is not int:
        raise ValueError("invalid_blueprint")
    current_rev = int(blueprint["revision"])
    if type(expected_revision) is not int or expected_revision != current_rev:
        raise ValueError("blueprint_revision_conflict")

    mut = dict(mutations) if isinstance(mutations, Mapping) else {}
    if mutations is not None and not isinstance(mutations, Mapping):
        raise ValueError("invalid_blueprint_mutations")

    allowed_mut_keys = {
        "strategyId", "strategy_id",
        "leadRole", "lead_role",
        "gates",
        "inlineComments", "inline_comments",
        "modelOverrides", "model_overrides", "effortOverrides",
        "workerRoles",
        "exclusivePaths", "exclusive_paths",
    }
    unknown_keys = set(mut) - allowed_mut_keys
    if unknown_keys:
        raise ValueError("disallowed_blueprint_mutation")

    updated = copy.deepcopy(dict(blueprint))
    changed_fields: list[str] = []
    allowed_set = {str(r).strip().lower() for r in allowed_roles} if allowed_roles is not None else None

    new_lead_raw = lead_role if lead_role is not None else mut.get("leadRole", mut.get("lead_role"))
    if new_lead_raw is not None:
        new_lead = _lr()._resolve_lead_role(new_lead_raw)
        if new_lead != updated.get("leadRole"):
            updated["leadRole"] = new_lead
            eff_allow_zcode = (
                bool(allow_zcode)
                if allow_zcode is not None
                else any("zcode" in (strategy.get("plan") or {}) for strategy in updated.get("strategies") or [])
            )
            updated["strategies"] = _build_blueprint_strategies(
                str(updated.get("prompt") or updated.get("title") or "任务蓝图"),
                lead_role=new_lead,
                complexity_tier=str(updated.get("complexityTier") or "L1"),
                allow_zcode=eff_allow_zcode,
                excluded_workers=updated.get("excludedWorkers") or (),
                allowed_roles=allowed_set,
                repo_root=repo_root,
            )
            cur_sid = str(updated.get("strategyId") or "multi")
            active_s = next(
                (s for s in updated["strategies"] if s["id"] == cur_sid),
                updated["strategies"][0],
            )
            updated["strategyId"] = str(active_s["id"])
            updated["plan"] = copy.deepcopy(active_s["plan"])
            updated["exclusivePaths"] = copy.deepcopy(active_s["exclusivePaths"])
            updated["pathsResolved"] = bool(active_s.get("pathsResolved", False))
            changed_fields.append("leadRole")

    new_sid_raw = strategy_id if strategy_id is not None else mut.get("strategyId", mut.get("strategy_id"))
    if new_sid_raw is not None:
        if not isinstance(new_sid_raw, str) or new_sid_raw.strip().lower() not in _lr()._STRATEGY_IDS:
            raise ValueError("invalid_strategy_id")
        new_sid = new_sid_raw.strip().lower()
        if new_sid != updated.get("strategyId"):
            updated["strategyId"] = new_sid
            active_s = next(
                (s for s in (updated.get("strategies") or []) if s.get("id") == new_sid),
                None,
            )
            if active_s is None:
                raise ValueError("invalid_strategy_id")
            updated["plan"] = copy.deepcopy(active_s["plan"])
            updated["exclusivePaths"] = copy.deepcopy(active_s["exclusivePaths"])
            updated["pathsResolved"] = bool(active_s.get("pathsResolved", False))
            changed_fields.append("strategyId")

    if "workerRoles" in mut:
        requested = mut["workerRoles"]
        plan = updated.get("plan") or {}
        writers = updated.get("exclusivePaths") or {}
        if (not isinstance(requested, list) or not requested
                or any(not isinstance(role, str) or role == updated["leadRole"] or role not in writers
                       or role not in plan for role in requested)
                or len(set(requested)) != len(requested)):
            raise ValueError("invalid_blueprint_workers")
        keep = set(requested)
        if keep != set(writers):
            lead = updated["leadRole"]
            updated["plan"] = {role: desc for role, desc in plan.items() if role == lead or role in keep}
            updated["exclusivePaths"] = {role: paths for role, paths in writers.items() if role in keep}
            removed = set(writers) - keep
            updated["excludedWorkers"] = sorted(set(updated.get("excludedWorkers") or ()) | removed)
            strategies = []
            for variant in updated.get("strategies") or ():
                paths = {role: paths for role, paths in variant["exclusivePaths"].items() if role not in removed}
                if paths:
                    strategies.append({
                        **variant, "exclusivePaths": paths,
                        "plan": {role: desc for role, desc in variant["plan"].items() if role == lead or role in paths},
                    })
            updated["strategies"] = strategies
            changed_fields.extend(("plan", "exclusivePaths"))

    raw_ep_mut = mut.get("exclusivePaths", mut.get("exclusive_paths"))
    if raw_ep_mut is not None:
        from .dispatch_spec import paths_overlap

        if not isinstance(raw_ep_mut, Mapping) or not raw_ep_mut:
            raise ValueError("invalid_exclusive_paths")
        cur_ep = dict(updated.get("exclusivePaths") or {})
        new_ep = {k: list(v) for k, v in cur_ep.items()}
        for raw_role, raw_paths in raw_ep_mut.items():
            if not isinstance(raw_role, str):
                raise ValueError("invalid_exclusive_paths")
            r_norm = raw_role.strip().lower()
            if r_norm not in cur_ep:
                raise ValueError("invalid_exclusive_paths")
            if isinstance(raw_paths, str):
                plist = [raw_paths]
            elif isinstance(raw_paths, list):
                plist = list(raw_paths)
            else:
                raise ValueError("invalid_exclusive_paths")
            norm_list: list[str] = []
            for p_item in plist:
                np = _normalize_blueprint_exclusive_path(p_item)
                if np not in norm_list:
                    norm_list.append(np)
            if not norm_list or len(norm_list) > 16:
                raise ValueError("invalid_exclusive_paths")
            new_ep[r_norm] = norm_list
        role_items = list(new_ep.items())
        for idx_a in range(len(role_items)):
            for idx_b in range(idx_a + 1, len(role_items)):
                if any(paths_overlap(pa, pb) for pa in role_items[idx_a][1] for pb in role_items[idx_b][1]):
                    raise ValueError("cli_write_paths_overlap")
        updated["exclusivePaths"] = new_ep
        updated["pathsResolved"] = True
        for variant in updated.get("strategies") or ():
            if variant.get("id") == updated.get("strategyId"):
                variant["exclusivePaths"] = copy.deepcopy(new_ep)
                variant["pathsResolved"] = True
        if "exclusivePaths" not in changed_fields:
            changed_fields.append("exclusivePaths")

    if "gates" in mut:
        gates_mut = mut["gates"]
        if not isinstance(gates_mut, Mapping):
            raise ValueError("invalid_gate_value")
        cur_gates = dict(updated.get("gates") or {"gate1": True, "gate2": False, "gate3": False, "gate4": True})
        for gk, gv in gates_mut.items():
            if gk not in ("gate1", "gate2", "gate3", "gate4"):
                raise ValueError("invalid_gate_id")
            if gk in ("gate1", "gate4"):
                if gv is not True:
                    raise ValueError("hard_gate_cannot_be_disabled")
                continue
            if not isinstance(gv, bool):
                raise ValueError("invalid_gate_value")
            if cur_gates.get(gk) != gv:
                cur_gates[gk] = gv
                if "gates" not in changed_fields:
                    changed_fields.append("gates")
        cur_gates["gate1"] = True
        cur_gates["gate4"] = True
        updated["gates"] = cur_gates

    raw_mo = mut.get("modelOverrides", mut.get("model_overrides"))
    if raw_mo is not None:
        if not isinstance(raw_mo, Mapping):
            raise ValueError("bad_model_override")
        catalog = models if models is not None else updated.get("availableModels")
        new_mo = dict(updated.get("modelOverrides") or {})
        active_worker_roles = set((updated.get("exclusivePaths") or {}).keys())
        for raw_role, raw_model in raw_mo.items():
            if not isinstance(raw_role, str):
                raise ValueError("bad_model_override")
            role_name = raw_role.strip().lower()
            if (
                (role_name not in _lr().ROLES and role_name != "zcode")
                or (allowed_set is not None and role_name not in allowed_set)
                or (role_name not in active_worker_roles)
            ):
                raise ValueError("bad_model_override")
            if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
                if role_name in new_mo:
                    new_mo.pop(role_name, None)
                    if "modelOverrides" not in changed_fields:
                        changed_fields.append("modelOverrides")
                continue
            validated_mid = _validate_model_override_value(role_name, raw_model, models_catalog=catalog)
            if new_mo.get(role_name) != validated_mid:
                new_mo[role_name] = validated_mid
                if "modelOverrides" not in changed_fields:
                    changed_fields.append("modelOverrides")
        updated["modelOverrides"] = new_mo

    # Prune modelOverrides for roles no longer in active worker exclusivePaths (excludes read-only lead)
    active_roles = set((updated.get("exclusivePaths") or {}).keys())
    pruned_mo = {k: v for k, v in (updated.get("modelOverrides") or {}).items() if k in active_roles}
    if pruned_mo != (updated.get("modelOverrides") or {}):
        updated["modelOverrides"] = pruned_mo
        if "modelOverrides" not in changed_fields:
            changed_fields.append("modelOverrides")

    previous_efforts = dict(updated.get("effortOverrides") or {})
    enabled_models = updated.get("modelOverrides") or {}
    old_models = blueprint.get("modelOverrides") or {}
    new_efforts = {
        role: value for role, value in previous_efforts.items()
        if role in active_roles and role in enabled_models and enabled_models[role] == old_models.get(role)
    }
    if "effortOverrides" in mut:
        from .model_probe import _model_entry, validate_effort_override
        raw_efforts = mut["effortOverrides"]
        if not isinstance(raw_efforts, Mapping):
            raise ValueError("bad_effort_override")
        catalog_for_effort = models if models is not None else updated.get("availableModels")
        role_catalog = ((catalog_for_effort or {}).get("roles") or {}) if isinstance(catalog_for_effort, Mapping) else {}
        for raw_role, effort in raw_efforts.items():
            if not isinstance(raw_role, str):
                raise ValueError("bad_effort_override")
            role = raw_role.strip().lower()
            if role not in active_roles:
                raise ValueError("bad_effort_override")
            if effort is None or effort == "":
                new_efforts.pop(role, None)
                continue
            if role not in enabled_models:
                raise ValueError("bad_effort_override")
            model = _model_entry(role_catalog.get(role, {}).get("availableModels") or (), enabled_models[role])
            if model.get("effortLocked"):
                raise ValueError("bad_effort_override")
            new_efforts[role] = validate_effort_override(effort, supported_efforts=model.get("supportedEfforts", ()))
    if "zcode" in enabled_models and "zcode" not in new_efforts:
        raise ValueError("bad_model_override")
    if new_efforts != previous_efforts:
        changed_fields.append("effortOverrides")
    if new_efforts:
        updated["effortOverrides"] = new_efforts
    else:
        updated.pop("effortOverrides", None)

    raw_comments = inline_comments if inline_comments is not None else mut.get("inlineComments", mut.get("inline_comments"))
    if raw_comments is not None:
        if isinstance(raw_comments, (str, Mapping)) or not isinstance(raw_comments, Iterable):
            raise ValueError("invalid_inline_comments")
        cleaned_comments: list[Any] = list(updated.get("inlineComments") or [])
        for item in raw_comments:
            if isinstance(item, str):
                txt = sanitize_draft_text(item, max_chars=400)
                if txt:
                    cleaned_comments.append({"text": txt, "revision": current_rev + 1})
            elif isinstance(item, Mapping):
                txt = sanitize_draft_text(item.get("text") or item.get("comment") or "", max_chars=400)
                if not txt:
                    continue
                entry: dict[str, Any] = {"text": txt, "revision": current_rev + 1}
                valid_comment_roles = allowed_set if allowed_set is not None else _lr().ROLES
                if isinstance(item.get("role"), str) and item["role"].strip().lower() in valid_comment_roles:
                    entry["role"] = item["role"].strip().lower()
                if isinstance(item.get("target"), str) and item["target"].strip():
                    entry["target"] = sanitize_draft_text(item["target"], max_chars=80)
                cleaned_comments.append(entry)
            else:
                raise ValueError("invalid_inline_comments")
        updated["inlineComments"] = cleaned_comments[-32:]
        changed_fields.append("inlineComments")

    updated["gates"] = {
        "gate1": True,
        "gate2": bool((updated.get("gates") or {}).get("gate2", False)),
        "gate3": bool((updated.get("gates") or {}).get("gate3", False)),
        "gate4": True,
    }
    updated["maxReviewRounds"] = 2
    updated["revision"] = current_rev + 1
    updated["blueprintDigest"] = compute_blueprint_digest(updated)
    requires_reapproval = bool(
        set(changed_fields) & {"leadRole", "strategyId", "plan", "exclusivePaths", "modelOverrides", "effortOverrides"}
    )
    updated["diffSummary"] = {
        "fromRevision": current_rev,
        "toRevision": updated["revision"],
        "changedFields": changed_fields,
        "requiresHighIlReapproval": requires_reapproval,
        "summary": (
            f"修订 v{current_rev} -> v{updated['revision']}（变更：{', '.join(changed_fields)}）"
            if changed_fields
            else f"修订 v{current_rev} -> v{updated['revision']}（无字段变更）"
        ),
    }
    return updated
