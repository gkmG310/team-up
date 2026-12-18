"""Canonical path and size rules shared by the workbench and protected task start."""

import re
from collections.abc import Mapping
from pathlib import PureWindowsPath


MAX_DISPATCH_TEXT = 8000
MAX_EXCLUSIVE_PATH = 128
_SEGMENT = re.compile(r"[a-zA-Z0-9_.-](?:[a-zA-Z0-9_. -]*[a-zA-Z0-9_.-])?")
_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", re.I)
CARD_ID = re.compile(r"[a-z0-9][a-z0-9._-]{1,47}")
POOL_FIELDS = frozenset(("cards", "rescueByLead", "allowPartialAcceptance"))
CARD_TIMEOUT_MIN = 300
CARD_TIMEOUT_MAX = 2700
MAX_CARD_SUMMARY = 3000
POOL_ROLES = frozenset(("codex", "antigravity", "dsh", "kimicode", "opencode", "zcode"))


def _allowed_pool_roles() -> frozenset[str]:
    roles = set(POOL_ROLES)
    try:
        from teamupd.mcp_bridge import pull_worker_roles
        roles.update(pull_worker_roles())
    except Exception:
        roles.add("kimiwork")
    return frozenset(roles)


def normalize_exclusive_path(value: object) -> str:
    """Accept a file or directory prefix, including a single trailing / or /**."""
    if not isinstance(value, str):
        raise ValueError("invalid_exclusive_path")
    path = value.removesuffix("/**") if value.endswith("/**") else value.removesuffix("/")
    if len(path) > MAX_EXCLUSIVE_PATH:
        raise ValueError("exclusive_path_too_long_max_128")
    if any(not _SEGMENT.fullmatch(part) or part.endswith(".") or part.lower() == ".git"
           or _WINDOWS_DEVICE.fullmatch(part) for part in path.split("/")):
        raise ValueError("invalid_exclusive_path")
    return path


def paths_overlap(first: str, second: str) -> bool:
    left, right = first.casefold(), second.casefold()
    return left == "*" or right == "*" or left == right or left.startswith(right + "/") or right.startswith(left + "/")


class DispatchSpecError(ValueError):
    """Validation error with fixed machine code and safe structured diagnostic details."""

    def __init__(self, code: str, **details):
        super().__init__(code)
        self.code = code
        self.details = {k: v for k, v in details.items() if v is not None}


def normalize_dispatch_pool(spec: Mapping) -> dict:
    """Normalize every field that contributes to the approved pool digest."""
    if not POOL_FIELDS.intersection(spec):
        return {}
    cards = spec.get("cards")
    if "participants" in spec or not isinstance(cards, list) or not 1 <= len(cards) <= 16:
        raise DispatchSpecError("invalid_cli_cards", field="cards")
    options = {key: spec.get(key, True) for key in sorted(POOL_FIELDS - {"cards"})}
    if any(type(value) is not bool for value in options.values()):
        raise DispatchSpecError("invalid_cli_card_policy", field="cards")
    seen_ids, all_paths, normalized = set(), [], []
    required = {"cardId", "title", "eligibleRoles", "paths", "summary"}
    optional = {"maxAttempts", "verifyCommands", "timeoutSeconds", "handoffMode", "verifyPythonPath", "dependsOn"}
    for idx, card in enumerate(cards):
        if not isinstance(card, dict) or not required <= card.keys() <= required | optional:
            bad_keys = sorted(set(card.keys()) - (required | optional))[:16] if isinstance(card, dict) else []
            raise DispatchSpecError("invalid_cli_card", cardIndex=idx, unexpectedFields=bad_keys or None)
        cid, title, roles, paths, summary = (card[name] for name in ("cardId", "title", "eligibleRoles", "paths", "summary"))
        limit = card.get("maxAttempts", 3)
        if not isinstance(cid, str) or not CARD_ID.fullmatch(cid) or cid in seen_ids:
            raise DispatchSpecError("invalid_cli_card_id", cardIndex=idx, field="cardId")
        allowed_roles = _allowed_pool_roles()
        if not isinstance(roles, list) or not 1 <= len(roles) <= len(allowed_roles) or any(
                not isinstance(role, str) or role not in allowed_roles for role in roles) or len(set(roles)) != len(roles):
            raise DispatchSpecError("invalid_cli_card_roles", cardId=cid, field="eligibleRoles", allowed=sorted(allowed_roles))
        if type(limit) is not int or not 1 <= limit <= 3:
            raise DispatchSpecError("invalid_cli_card_max_attempts", cardId=cid, field="maxAttempts")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 160 or any(ord(c) < 32 for c in title):
            raise DispatchSpecError(
                "invalid_cli_card_text",
                cardId=cid,
                field="title",
                length=len(title.strip()) if isinstance(title, str) else 0,
                maxLength=160,
            )
        if (not isinstance(summary, str) or not 1 <= len(summary.strip()) <= MAX_CARD_SUMMARY
                or any(ord(c) < 32 and c not in "\t\n\r" for c in summary)):
            raise DispatchSpecError(
                "invalid_cli_card_text",
                cardId=cid,
                field="summary",
                length=len(summary.strip()) if isinstance(summary, str) else 0,
                maxLength=MAX_CARD_SUMMARY,
            )
        if not isinstance(paths, list) or not 1 <= len(paths) <= 8:
            raise DispatchSpecError("invalid_cli_write_paths", cardId=cid, field="paths")
        try:
            clean = [normalize_exclusive_path(path) for path in paths]
        except ValueError as exc:
            raise DispatchSpecError(str(exc) or "invalid_cli_write_paths", cardId=cid, field="paths") from None
        if len({path.casefold() for path in clean}) != len(clean):
            raise DispatchSpecError("invalid_cli_write_paths", cardId=cid, field="paths")
        claims = [(path, cid) for path in clean]
        conflicts = overlap_details(claims, all_paths, kind="same_draft")
        if conflicts:
            raise DispatchSpecError("cli_write_paths_overlap", cardId=cid, field="paths", details={
                "conflicts": conflicts, "conflictingPaths": list(dict.fromkeys(item["path"] for item in conflicts)),
            })
        verify_cmds = None
        if "verifyCommands" in card and card["verifyCommands"] is not None:
            from .verify_hooks import ALLOWED_EXECUTABLES, normalize_card_verify_commands
            try:
                verify_cmds = normalize_card_verify_commands(card["verifyCommands"])
            except ValueError:
                raise DispatchSpecError(
                    "invalid_cli_card_verify_commands",
                    cardId=cid,
                    field="verifyCommands",
                    allowedExecutables=sorted(ALLOWED_EXECUTABLES),
                ) from None
        seen_ids.add(cid)
        all_paths.extend(claims)
        entry = {"cardId": cid, "title": title.strip(), "eligibleRoles": roles.copy(),
                 "paths": clean, "summary": summary.strip(), "maxAttempts": limit}
        if "timeoutSeconds" in card:
            timeout = card["timeoutSeconds"]
            if type(timeout) is not int or not CARD_TIMEOUT_MIN <= timeout <= CARD_TIMEOUT_MAX:
                raise DispatchSpecError("bad_card_timeout", cardId=cid, field="timeoutSeconds",
                                        minimum=CARD_TIMEOUT_MIN, maximum=CARD_TIMEOUT_MAX)
            entry["timeoutSeconds"] = timeout
        if verify_cmds:
            entry["verifyCommands"] = verify_cmds
        if "handoffMode" in card:
            if card["handoffMode"] not in ("warm", "cold"):
                raise DispatchSpecError("bad_card_handoff_mode", cardId=cid, field="handoffMode")
            entry["handoffMode"] = card["handoffMode"]
        if "verifyPythonPath" in card:
            raw_paths = card["verifyPythonPath"]
            try:
                if not isinstance(raw_paths, list) or len(raw_paths) > 4:
                    raise ValueError
                python_paths = [normalize_exclusive_path(path) for path in raw_paths]
                if python_paths != raw_paths or len({path.casefold() for path in python_paths}) != len(python_paths):
                    raise ValueError
            except ValueError:
                raise DispatchSpecError("bad_verify_python_path", cardId=cid, field="verifyPythonPath") from None
            entry["verifyPythonPath"] = python_paths
        if "dependsOn" in card and card["dependsOn"] is not None:
            raw_deps = card["dependsOn"]
            if (not isinstance(raw_deps, list) or len(raw_deps) > 8
                    or any(not isinstance(dep, str) or not CARD_ID.fullmatch(dep) or dep == cid for dep in raw_deps)
                    or len(set(raw_deps)) != len(raw_deps)):
                raise DispatchSpecError("invalid_cli_card_depends_on", cardId=cid, field="dependsOn")
            if raw_deps:
                entry["dependsOn"] = list(raw_deps)
        normalized.append(entry)
    # Validate all dependsOn references exist and form an acyclic DAG (Kahn's algorithm, 0s reject on cycles).
    id_set = {item["cardId"] for item in normalized}
    indegree = {item["cardId"]: 0 for item in normalized}
    dependents: dict[str, list[str]] = {item["cardId"]: [] for item in normalized}
    for item in normalized:
        cid = item["cardId"]
        for dep in item.get("dependsOn") or ():
            if dep not in id_set:
                raise DispatchSpecError("invalid_cli_card_depends_on", cardId=cid, field="dependsOn")
            dependents[dep].append(cid)
            indegree[cid] += 1
    ready = [cid for cid, deg in indegree.items() if deg == 0]
    visited = 0
    while ready:
        cur = ready.pop()
        visited += 1
        for nxt in dependents[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
    if visited != len(normalized):
        raise DispatchSpecError("invalid_cli_card_depends_on_cycle", field="dependsOn")
    return {"cards": normalized, **options}


def normalize_readonly_mounts(value, *, frozen=False):
    if not isinstance(value, list) or len(value) > 4:
        raise ValueError("invalid_readonly_mounts")
    result = []
    expected = {"target", "source", "fingerprint", "contentSha256"} if frozen else {"target", "source"}
    for mount in value:
        if not isinstance(mount, dict) or set(mount) != expected:
            raise ValueError("invalid_readonly_mounts")
        target = normalize_exclusive_path(mount["target"])
        source = mount["source"]
        if isinstance(source, str) and re.match(r"^[a-zA-Z]:[\\/]", source):
            path = PureWindowsPath(source)
            if (not path.is_absolute() or len(path.parts) < 2 or len(source) > 260
                    or any(part in (".", "..") or not part.strip() or part.endswith((" ", "."))
                           or re.search(r'[<>:"|?*\x00-\x1f]', part)
                           or _WINDOWS_DEVICE.fullmatch(part) for part in path.parts[1:])):
                raise ValueError("invalid_readonly_mounts")
            source = str(path)
        else:
            clean_source = normalize_exclusive_path(source)
            if clean_source != source:
                raise ValueError("invalid_readonly_mounts")
        item = {"target": target, "source": source}
        if (mount["target"] != target or (frozen and item["source"] != mount["source"])
                or any(paths_overlap(target, prior["target"]) for prior in result)):
            raise ValueError("invalid_readonly_mounts")
        if frozen:
            for key in ("fingerprint", "contentSha256"):
                value = mount[key]
                if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                    raise ValueError("invalid_readonly_mounts")
                item[key] = value
        result.append(item)
    return result


def overlap_details(current, previous, *, kind, ref="", left_prefix="", right_prefix=""):
    """Compare repository-relative declarations and report only those declarations."""
    def absolute(prefix, path):
        return prefix if path == "*" else "/".join(part for part in (prefix, path) if part)

    conflicts = []
    for path, card_id in current:
        left = absolute(left_prefix, path)
        for other, other_id in previous:
            right = absolute(right_prefix, other)
            if left and right and not paths_overlap(left, right):
                continue
            item = {"path": path, "conflictKind": kind, "conflictPath": other}
            if ref:
                item["conflictRef"] = ref
            if card_id:
                item["cardId"] = card_id
            if other_id:
                item["conflictCardId"] = other_id
            conflicts.append(item)
            if len(conflicts) == 16:
                return conflicts
    return conflicts
