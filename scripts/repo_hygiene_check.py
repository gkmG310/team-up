from __future__ import annotations

import argparse
import ast
import builtins
from html.parser import HTMLParser
import io
from pathlib import Path
import re
import tokenize
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
_MARKDOWN_LINK_RE = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(([^)]+)\)")
_REFERENCE_LINK_RE = re.compile(r"^\s*\[[^\]]+\]:\s*(\S+)")
_HTML_LINK_RE = re.compile(r"\b(?:href|src)\s*=\s*([\"'])(.*?)\1", re.IGNORECASE)
_VERSION_RE = r"(\d+\.\d+\.\d+)"
_BADGE_RE = re.compile(r"img\.shields\.io/badge/version-v" + _VERSION_RE + r"(?:-|\b)", re.IGNORECASE)
_BASELINE_RE = re.compile(r"(?:baseline|基线)[^\n]*?\bv" + _VERSION_RE + r"\b", re.IGNORECASE)
_WAVE_COMMENT_RE = re.compile(
    r"^#\s*(?:(?:wave|batch)\s+\d+(?:\.\d+)?|step\s+\d+\.\d+)\s*:",
    re.IGNORECASE,
)
_POSIX_ONLY_FUNCTIONS = frozenset({
    ("src/teamupd/keep_awake.py", "_macos_on_ac_power"),
    ("src/teamupd/scheduler.py", "_posix_group_inspect"),
    ("src/trisession/headless_job.py", "_run_headless_process_posix"),
})


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return path.as_posix()


def _issue(root: Path, path: Path, line: int, check: str, detail: str) -> str:
    return f"{_relative(root, path)}:{max(1, line)}: {check}: {detail}"


def _outside_fences(text: str) -> list[str]:
    visible: list[str] = []
    fence: tuple[str, int] | None = None
    for line in text.splitlines():
        match = re.match(r"^\s*(`{3,}|~{3,})", line)
        if match:
            marker = match.group(1)
            if fence is None:
                fence = (marker[0], len(marker))
            elif marker[0] == fence[0] and len(marker) >= fence[1]:
                fence = None
            visible.append("")
            continue
        visible.append(line if fence is None else "")
    return visible


def _markdown_destination(raw: str) -> str:
    value = raw.strip()
    if value.startswith("<"):
        end = value.find(">")
        return value[1:end].strip() if end >= 0 else ""
    match = re.match(r"([^\s]+)(?:\s+|$)", value)
    return match.group(1) if match else ""


def check_document_links(root: Path) -> list[str]:
    violations: list[str] = []
    documents = [root / "README.md", root / "README.zh-CN.md"]
    documents.extend(sorted(p for p in root.glob("README.*.md") if p.name != "README.zh-CN.md"))
    documents.extend(sorted((root / "docs").glob("*.md")))
    for document in documents:
        if not document.is_file():
            violations.append(_issue(root, document, 1, "document-links", "document is missing"))
            continue
        try:
            lines = _outside_fences(_read_text(document))
        except (OSError, UnicodeError) as exc:
            violations.append(_issue(root, document, 1, "document-links", f"unreadable document: {exc}"))
            continue
        for line_number, line in enumerate(lines, 1):
            raw_targets = [match.group(1) for match in _MARKDOWN_LINK_RE.finditer(line)]
            raw_targets.extend(match.group(2) for match in _HTML_LINK_RE.finditer(line))
            reference = _REFERENCE_LINK_RE.match(line)
            if reference:
                raw_targets.append(reference.group(1))
            for raw_target in raw_targets:
                target = _markdown_destination(raw_target)
                if not target or target.startswith("#"):
                    continue
                parsed = urlsplit(target)
                if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith("/"):
                    continue
                local_path = unquote(parsed.path)
                destination = document.parent / local_path
                if not destination.is_file():
                    violations.append(
                        _issue(root, document, line_number, "document-links", f"missing target: {local_path}")
                    )
    return violations


def _version_from_init(root: Path) -> tuple[str, list[str]]:
    path = root / "src" / "teamupd" / "__init__.py"
    try:
        tree = ast.parse(_read_text(path), filename=str(path))
    except (OSError, UnicodeError, SyntaxError) as exc:
        return "", [_issue(root, path, getattr(exc, "lineno", 1), "readme-version", f"cannot read VERSION: {exc}")]
    version_line = 1
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets):
            version_line = getattr(node, "lineno", 1)
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return node.value.value, []
            break
    return "", [_issue(root, path, version_line, "readme-version", "VERSION must be a string constant")]


def check_readme_versions(root: Path) -> list[str]:
    version, violations = _version_from_init(root)
    if not version:
        return violations
    for name in ("README.md", "README.zh-CN.md"):
        path = root / name
        try:
            text = _read_text(path)
        except (OSError, UnicodeError) as exc:
            violations.append(_issue(root, path, 1, "readme-version", f"unreadable README: {exc}"))
            continue
        lines = text.splitlines()
        badges = [(number, match.group(1)) for number, line in enumerate(lines, 1) for match in _BADGE_RE.finditer(line)]
        baselines = [(number, match.group(1)) for number, line in enumerate(lines, 1) for match in _BASELINE_RE.finditer(line)]
        if not badges:
            violations.append(_issue(root, path, 1, "readme-version", "version badge is missing"))
        if not baselines:
            violations.append(_issue(root, path, 1, "readme-version", "baseline version is missing"))
        for line_number, actual in (*badges, *baselines):
            if actual != version:
                violations.append(
                    _issue(root, path, line_number, "readme-version", f"expected {version}, found {actual}")
                )
    return violations


def check_process_documents(root: Path) -> list[str]:
    violations: list[str] = []
    for directory in (root, root / "docs"):
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file():
                continue
            name = path.name
            lower = name.lower()
            upper = name.upper()
            rejected = (
                lower.startswith(("tmp_", "scratch_"))
                or upper.endswith("_DRAFT.MD")
                or (upper.startswith("HANDOFF-") and upper.endswith(".MD"))
            )
            if rejected:
                violations.append(_issue(root, path, 1, "process-document", "unowned temporary or draft document"))
    return violations


def _python_files(root: Path) -> list[Path]:
    files = list((root / "src").rglob("*.py")) if (root / "src").is_dir() else []
    scripts = root / "scripts"
    if scripts.is_dir():
        files.extend(path for path in scripts.rglob("*") if path.is_file() and path.suffix in {".py", ".pyw"})
    return sorted(set(files))


def check_ai_wave_comments(root: Path) -> list[str]:
    violations: list[str] = []
    for path in _python_files(root):
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                tokens = tokenize.generate_tokens(handle.readline)
                for token in tokens:
                    if token.type == tokenize.COMMENT and _WAVE_COMMENT_RE.match(token.string):
                        violations.append(
                            _issue(root, path, token.start[0], "ai-wave-comment", "remove construction-wave numbering")
                        )
        except (OSError, UnicodeError, SyntaxError, tokenize.TokenError) as exc:
            violations.append(_issue(root, path, 1, "ai-wave-comment", f"cannot tokenize Python source: {exc}"))
    return violations


def _expression_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _expression_name(node.value)
        return f"{parent}.{node.attr}" if parent else ""
    if isinstance(node, ast.Call):
        return _expression_name(node.func)
    return ""


def _platform_comparison(test: ast.AST) -> tuple[str, str, str] | None:
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return None
    if not isinstance(test.ops[0], (ast.Eq, ast.NotEq)):
        return None
    left = _expression_name(test.left)
    right_node = test.comparators[0]
    if not isinstance(right_node, ast.Constant) or not isinstance(right_node.value, str):
        return None
    if left not in {"os.name", "sys.platform", "platform", "platform.system"}:
        return None
    operator = "==" if isinstance(test.ops[0], ast.Eq) else "!="
    return left, operator, right_node.value


def _windows_truthiness(test: ast.AST) -> bool | None:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _windows_truthiness(test.operand)
        return None if inner is None else (not inner)
    comparison = _platform_comparison(test)
    if comparison is not None:
        name, operator, value = comparison
        exact_windows = {
            "os.name": "nt",
            "sys.platform": "win32",
            "platform.system": "Windows",
        }
        expected_win = exact_windows.get(name)
        if expected_win is not None:
            is_win_value = value == expected_win
            return is_win_value if operator == "==" else (not is_win_value)
    if (
        isinstance(test, ast.Call)
        and isinstance(test.func, ast.Attribute)
        and test.func.attr == "startswith"
        and _expression_name(test.func.value) == "sys.platform"
        and len(test.args) == 1
        and isinstance(test.args[0], ast.Constant)
        and isinstance(test.args[0].value, str)
    ):
        prefix = test.args[0].value
        return "win32".startswith(prefix)
    return None


def _posix_branch(parents: list[ast.AST]) -> bool:
    for child, parent in zip(parents, parents[1:]):
        if not isinstance(parent, ast.If):
            continue
        truthiness = _windows_truthiness(parent.test)
        if truthiness is None:
            continue
        in_body = any(child is item for item in parent.body)
        in_else = any(child is item for item in parent.orelse)
        if (truthiness is False and in_body) or (truthiness is True and in_else):
            return True
    return False


_NO_WINDOW_MARKERS = frozenset({"CREATE_NO_WINDOW", "_CREATE_NO_WINDOW"})


def _is_no_window_helper_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = _expression_name(node.func)
    return name == "windows_no_window_kwargs" or name.endswith(".windows_no_window_kwargs")


def _contains_no_window_marker(
    node: ast.AST | None,
    scope: ast.AST | None = None,
    scopes: dict[ast.AST, ast.AST] | None = None,
    seen: frozenset[str] = frozenset(),
    depth: int = 0,
) -> bool:
    if node is None or depth > 16:
        return False
    if isinstance(node, ast.Name):
        if node.id in _NO_WINDOW_MARKERS:
            return True
        if scope is not None and scopes is not None and node.id not in seen:
            return _scope_assigns_no_window(scope, node.id, scopes, seen | {node.id}, depth + 1)
        return False
    if isinstance(node, ast.Attribute):
        if node.attr in _NO_WINDOW_MARKERS:
            return True
        return False
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.BitOr):
            return (
                _contains_no_window_marker(node.left, scope, scopes, seen, depth + 1)
                or _contains_no_window_marker(node.right, scope, scopes, seen, depth + 1)
            )
        return False
    if isinstance(node, ast.IfExp):
        truthiness = _windows_truthiness(node.test)
        if truthiness is True:
            return _contains_no_window_marker(node.body, scope, scopes, seen, depth + 1)
        if truthiness is False:
            return _contains_no_window_marker(node.orelse, scope, scopes, seen, depth + 1)
        return (
            _contains_no_window_marker(node.body, scope, scopes, seen, depth + 1)
            and _contains_no_window_marker(node.orelse, scope, scopes, seen, depth + 1)
        )
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And) and len(node.values) >= 2:
            if all(_windows_truthiness(v) is True for v in node.values[:-1]):
                return _contains_no_window_marker(node.values[-1], scope, scopes, seen, depth + 1)
            return False
        if isinstance(node.op, ast.Or) and node.values:
            return all(_contains_no_window_marker(v, scope, scopes, seen, depth + 1) for v in node.values)
        return False
    if isinstance(node, ast.Call):
        if _is_no_window_helper_call(node):
            return True
        callee = _expression_name(node.func)
        if callee == "getattr" and len(node.args) >= 2:
            attr_arg = node.args[1]
            return isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str) and attr_arg.value in _NO_WINDOW_MARKERS
        if callee in {"int", "dict"}:
            return any(_contains_no_window_marker(child, scope, scopes, seen, depth + 1) for child in node.args) or any(
                (kw.arg in (None, "creationflags")) and _contains_no_window_marker(kw.value, scope, scopes, seen, depth + 1)
                for kw in node.keywords
            )
        return False
    if isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values):
            if key is None:
                if _contains_no_window_marker(value, scope, scopes, seen, depth + 1):
                    return True
                continue
            if isinstance(key, ast.Constant) and key.value == "creationflags":
                if _contains_no_window_marker(value, scope, scopes, seen, depth + 1):
                    return True
        return False
    return False


def _has_no_window_options(
    call: ast.Call,
    scope: ast.AST | None = None,
    scopes: dict[ast.AST, ast.AST] | None = None,
) -> bool:
    for keyword in call.keywords:
        if keyword.arg == "creationflags":
            if _contains_no_window_marker(keyword.value, scope, scopes):
                return True
            continue
        if keyword.arg is not None:
            continue
        if _contains_no_window_marker(keyword.value, scope, scopes):
            return True
    return False


_SUBPROCESS_NO_WINDOW_CALLS = frozenset({"Popen", "run", "call", "check_call", "check_output"})


def _target_sets_no_window(
    target: ast.AST,
    variable: str,
    value: ast.AST,
    scope: ast.AST | None = None,
    scopes: dict[ast.AST, ast.AST] | None = None,
    seen: frozenset[str] = frozenset(),
    depth: int = 0,
) -> bool:
    if isinstance(target, ast.Name):
        if target.id != variable:
            return False
        return _contains_no_window_marker(value, scope, scopes, seen, depth)
    if isinstance(target, ast.Subscript):
        if _expression_name(target.value) != variable:
            return False
        index = target.slice
        if not (isinstance(index, ast.Constant) and index.value == "creationflags"):
            return False
        return _contains_no_window_marker(value, scope, scopes, seen, depth)
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(
            _target_sets_no_window(item, variable, value, scope, scopes, seen, depth)
            for item in target.elts
        )
    return False


def _scope_assigns_no_window(
    scope: ast.AST,
    variable: str,
    scopes: dict[ast.AST, ast.AST],
    seen: frozenset[str] = frozenset(),
    depth: int = 0,
) -> bool:
    for node in ast.walk(scope):
        if scopes.get(node) is not scope:
            continue
        if isinstance(node, ast.Assign):
            if any(
                _target_sets_no_window(target, variable, node.value, scope, scopes, seen, depth)
                for target in node.targets
            ):
                return True
            continue
        if isinstance(node, ast.AnnAssign):
            if node.value is not None and _target_sets_no_window(
                node.target, variable, node.value, scope, scopes, seen, depth
            ):
                return True
            continue
        if isinstance(node, ast.AugAssign):
            if _target_sets_no_window(node.target, variable, node.value, scope, scopes, seen, depth):
                return True
            continue
        if isinstance(node, ast.Call):
            function = node.func
            if (
                isinstance(function, ast.Attribute)
                and isinstance(function.value, ast.Name)
                and function.value.id == variable
                and function.attr in {"update", "setdefault"}
            ):
                if any(
                    keyword.arg == "creationflags"
                    and _contains_no_window_marker(keyword.value, scope, scopes, seen, depth)
                    for keyword in node.keywords
                ):
                    return True
                if any(
                    keyword.arg is None
                    and _contains_no_window_marker(keyword.value, scope, scopes, seen, depth)
                    for keyword in node.keywords
                ):
                    return True
                if node.args:
                    first = node.args[0]
                    if function.attr == "setdefault" and len(node.args) >= 2:
                        if (
                            isinstance(first, ast.Constant)
                            and first.value == "creationflags"
                            and _contains_no_window_marker(node.args[1], scope, scopes, seen, depth)
                        ):
                            return True
                    elif _contains_no_window_marker(first, scope, scopes, seen, depth):
                        return True
    return False


def _subprocess_aliases(tree: ast.AST) -> tuple[dict[str, str], dict[str, str]]:
    modules: dict[str, str] = {}
    functions: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    modules[alias.asname or alias.name] = "subprocess"
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "subprocess":
            for alias in node.names:
                if alias.name in _SUBPROCESS_NO_WINDOW_CALLS:
                    functions[alias.asname or alias.name] = alias.name
    return modules, functions


def _subprocess_callee(call: ast.Call, modules: dict[str, str], functions: dict[str, str]) -> str:
    function = call.func
    if isinstance(function, ast.Name):
        return functions.get(function.id, "")
    if isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
        if modules.get(function.value.id) == "subprocess" and function.attr in _SUBPROCESS_NO_WINDOW_CALLS:
            return function.attr
    name = _expression_name(function)
    if name.startswith("subprocess."):
        candidate = name[len("subprocess."):]
        if candidate in _SUBPROCESS_NO_WINDOW_CALLS:
            return candidate
    return ""


def check_windows_subprocess(root: Path) -> list[str]:
    violations: list[str] = []
    for path in _python_files(root):
        try:
            tree = ast.parse(_read_text(path), filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as exc:
            violations.append(
                _issue(root, path, getattr(exc, "lineno", 1), "windows-subprocess", f"cannot parse Python source: {exc}")
            )
            continue
        parents: dict[ast.AST, ast.AST] = {}
        functions: dict[ast.AST, str] = {}
        scopes: dict[ast.AST, ast.AST] = {}

        def index(node: ast.AST, function: str = "", scope: ast.AST | None = None) -> None:
            current_scope = scope if scope is not None else node
            current = function
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                current = node.name
                current_scope = node
            elif isinstance(node, ast.Lambda):
                current_scope = node
            functions[node] = current
            scopes[node] = current_scope
            for child in ast.iter_child_nodes(node):
                parents[child] = node
                index(child, current, current_scope)

        index(tree)
        modules, function_aliases = _subprocess_aliases(tree)
        relative = _relative(root, path)
        for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
            if not _subprocess_callee(call, modules, function_aliases):
                continue
            scope = scopes.get(call, tree)
            if _has_no_window_options(call, scope, scopes):
                continue
            lineage: list[ast.AST] = []
            current: ast.AST = call
            while current in parents:
                lineage.append(current)
                current = parents[current]
            if _posix_branch(lineage) or (relative, functions.get(call, "")) in _POSIX_ONLY_FUNCTIONS:
                continue
            violations.append(
                _issue(root, path, call.lineno, "windows-subprocess", "pass creationflags or no-window options")
            )
    return violations


def _module_path(root: Path, module: str) -> Path | None:
    if not module or not module.startswith(("teamupd", "trisession")):
        return None
    base = root / "src" / Path(*module.split("."))
    if base.is_dir():
        return base / "__init__.py"
    return base.with_suffix(".py")


def _module_name(root: Path, path: Path) -> str:
    relative = path.relative_to(root / "src").with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package_defined_names(root: Path, package: str) -> set[str]:
    package_dir = root / "src" / Path(*package.split("."))
    init_path = package_dir / "__init__.py"
    if not init_path.is_file():
        return set()
    try:
        tree = ast.parse(_read_text(init_path), filename=str(init_path))
    except (OSError, UnicodeError, SyntaxError):
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
    return names


_NON_EXCEPTION_BASES = frozenset({"BaseException", "SystemExit", "KeyboardInterrupt", "GeneratorExit"})


def _builtin_exc_type(name: str) -> type[BaseException] | None:
    if not name:
        return None
    obj = getattr(builtins, name, None)
    if isinstance(obj, type) and issubclass(obj, BaseException):
        return obj
    return None


def _raise_type_name(node: ast.Raise, active_exc: str = "") -> str:
    if node.exc is None:
        return active_exc
    target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    name = _expression_name(target)
    return name.rpartition(".")[-1] if name else ""


def _handler_matches_exc_name(handler: ast.ExceptHandler, exc_name: str) -> bool:
    if handler.type is None:
        return True
    names = (
        [_expression_name(elt).rpartition(".")[-1] for elt in handler.type.elts]
        if isinstance(handler.type, ast.Tuple)
        else [_expression_name(handler.type).rpartition(".")[-1]]
    )
    exc_cls = _builtin_exc_type(exc_name)
    for h_name in names:
        if h_name == "BaseException":
            return True
        if h_name == exc_name and exc_name:
            return True
        h_cls = _builtin_exc_type(h_name)
        if exc_cls is not None and h_cls is not None:
            if issubclass(exc_cls, h_cls):
                return True
        elif h_name == "Exception" and exc_name not in _NON_EXCEPTION_BASES:
            return True
    return False


def _is_pure_raise(stmt: ast.Raise) -> bool:
    if stmt.cause is not None:
        return False
    if stmt.exc is None:
        return True
    if isinstance(stmt.exc, ast.Name):
        exc_cls = _builtin_exc_type(stmt.exc.id)
        if exc_cls is None:
            return False
        const_args: tuple[object, ...] = ()
    elif isinstance(stmt.exc, ast.Call) and isinstance(stmt.exc.func, ast.Name):
        exc_cls = _builtin_exc_type(stmt.exc.func.id)
        if exc_cls is None or stmt.exc.keywords:
            return False
        if not all(isinstance(a, ast.Constant) for a in stmt.exc.args):
            return False
        const_args = tuple(a.value for a in stmt.exc.args)
    else:
        return False
    try:
        inst = exc_cls(*const_args)
    except BaseException:
        return False
    return type(inst) is exc_cls


def _def_header_may_raise(stmt: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if stmt.decorator_list or getattr(stmt, "type_params", ()):
        return True
    exprs: list[ast.expr | None] = [
        stmt.returns,
        *stmt.args.defaults,
        *stmt.args.kw_defaults,
    ]
    for arg in (
        *stmt.args.posonlyargs,
        *stmt.args.args,
        *stmt.args.kwonlyargs,
        *(a for a in (stmt.args.vararg, stmt.args.kwarg) if a is not None),
    ):
        exprs.append(arg.annotation)
    return any(expr is not None and not isinstance(expr, ast.Constant) for expr in exprs)


def _stmts_may_raise_implicitly(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _def_header_may_raise(stmt):
                return True
            continue
        if isinstance(stmt, ast.ClassDef):
            if stmt.decorator_list or stmt.bases or stmt.keywords or getattr(stmt, "type_params", ()):
                return True
            if _stmts_may_raise_implicitly(stmt.body):
                return True
            continue
        if isinstance(stmt, ast.Raise) and _is_pure_raise(stmt):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant) and all(
            isinstance(t, ast.Name) for t in stmt.targets
        ):
            continue
        return True
    return False


def _escaping_raises(stmts: list[ast.stmt], active_exc: str = "") -> list[tuple[ast.Raise, str]]:
    escaping: list[tuple[ast.Raise, str]] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(stmt, ast.Raise):
            escaping.append((stmt, _raise_type_name(stmt, active_exc)))
            continue
        if isinstance(stmt, ast.Try):
            body_raises = _escaping_raises(stmt.body, active_exc)
            for raised, exc_name in body_raises:
                handled = False
                for handler in stmt.handlers:
                    if _handler_matches_exc_name(handler, exc_name):
                        handled = True
                        escaping.extend(_escaping_raises(handler.body, exc_name))
                        break
                if not handled:
                    escaping.append((raised, exc_name))
            # Only inspect handlers for implicit exceptions when stmt.body can raise implicitly,
            # and never inherit an unrelated enclosing exception type.
            if _stmts_may_raise_implicitly(stmt.body):
                for handler in stmt.handlers:
                    h_exc = ""
                    if handler.type is not None and not isinstance(handler.type, ast.Tuple):
                        h_exc = _expression_name(handler.type).rpartition(".")[-1]
                    escaping.extend(_escaping_raises(handler.body, h_exc))
            escaping.extend(_escaping_raises(stmt.orelse, active_exc))
            escaping.extend(_escaping_raises(stmt.finalbody, active_exc))
            continue
        for field in ("body", "orelse", "finalbody"):
            sub = getattr(stmt, field, None)
            if isinstance(sub, list) and sub and isinstance(sub[0], ast.stmt):
                escaping.extend(_escaping_raises(sub, active_exc))
        if hasattr(stmt, "cases"):
            for case in getattr(stmt, "cases", ()):
                escaping.extend(_escaping_raises(getattr(case, "body", []), active_exc))
    return escaping


def _handler_can_raise(body: list[ast.stmt], active_exc: str = "") -> bool:
    return bool(_escaping_raises(body, active_exc))


def _handler_suppresses(handlers: list[ast.ExceptHandler], exc_types: frozenset[str], active_exc: str = "") -> bool:
    for handler in handlers:
        if handler.type is None:
            matches = True
        else:
            names = (
                [_expression_name(elt) for elt in handler.type.elts]
                if isinstance(handler.type, ast.Tuple)
                else [_expression_name(handler.type)]
            )
            matches = any(n in exc_types for n in names)
        if matches:
            return not _handler_can_raise(handler.body, active_exc)
    return False


def _suppressed_import_exceptions(handlers: list[ast.ExceptHandler]) -> tuple[bool, bool]:
    suppresses_mnf = _handler_suppresses(
        handlers, frozenset({"ModuleNotFoundError", "ImportError", "Exception", "BaseException"}), "ModuleNotFoundError"
    )
    suppresses_imp = _handler_suppresses(
        handlers, frozenset({"ImportError", "Exception", "BaseException"}), "ImportError"
    )
    return suppresses_mnf, suppresses_imp


def _import_refs(root: Path, path: Path, tree: ast.AST) -> list[tuple[str, int, bool]]:
    current = _module_name(root, path)
    package = current if path.name == "__init__.py" else current.rpartition(".")[0]
    refs: list[tuple[str, int, bool]] = []

    def walk(node: ast.AST, suppressed_mnf: bool, suppressed_imp: bool):
        yield node, suppressed_mnf, suppressed_imp
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for child in ast.iter_child_nodes(node):
                yield from walk(child, False, False)
            return
        if isinstance(node, ast.Try):
            h_mnf, h_imp = _suppressed_import_exceptions(node.handlers)
            for child in node.body:
                yield from walk(child, suppressed_mnf or h_mnf, suppressed_imp or h_imp)
            for handler in node.handlers:
                yield from walk(handler, suppressed_mnf, suppressed_imp)
            for child in node.orelse:
                yield from walk(child, suppressed_mnf, suppressed_imp)
            for child in node.finalbody:
                yield from walk(child, suppressed_mnf, suppressed_imp)
            return
        for child in ast.iter_child_nodes(node):
            yield from walk(child, suppressed_mnf, suppressed_imp)

    for node, suppressed_mnf, suppressed_imp in walk(tree, False, False):
        if isinstance(node, ast.Import):
            refs.extend((alias.name, node.lineno, not suppressed_mnf) for alias in node.names)
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        relative = bool(node.level)
        if relative:
            parts = package.split(".") if package else []
            keep = max(0, len(parts) - node.level + 1)
            base_parts = parts[:keep]
            if node.module:
                base_parts.extend(node.module.split("."))
            base = ".".join(base_parts)
        else:
            base = node.module or ""
        if base:
            refs.append((base, node.lineno, not suppressed_mnf))
        base_path = _module_path(root, base) if base else None
        base_is_package = bool(base_path and base_path.name == "__init__.py" and base_path.is_file())
        package_names = (
            _package_defined_names(root, base) if base_is_package and base.startswith(("teamupd", "trisession")) else set()
        )
        for alias in node.names:
            if alias.name == "*":
                continue
            candidate = f"{base}.{alias.name}" if base else alias.name
            candidate_path = _module_path(root, candidate)
            if candidate_path is not None and candidate_path.is_file():
                refs.append((candidate, node.lineno, True))
            elif base_is_package and base.startswith(("teamupd", "trisession")) and alias.name not in package_names:
                # `from pkg import missing` raises ImportError (not ModuleNotFoundError).
                refs.append((candidate, node.lineno, not suppressed_imp))
    return refs


def _imported_modules(root: Path, path: Path, tree: ast.AST) -> list[tuple[str, int]]:
    return [(module, line) for module, line, _ in _import_refs(root, path, tree)]


def _required_snapshot_files(root: Path) -> tuple[dict[str, int], list[str]]:
    path = root / "src" / "teamupd" / "reloader.py"
    try:
        tree = ast.parse(_read_text(path), filename=str(path))
    except (OSError, UnicodeError, SyntaxError) as exc:
        return {}, [_issue(root, path, getattr(exc, "lineno", 1), "snapshot-dependencies", f"cannot read reloader: {exc}")]
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not any(
            isinstance(target, ast.Name) and target.id == "REQUIRED_SNAPSHOT_FILES" for target in node.targets
        ):
            continue
        if not isinstance(node.value, (ast.Tuple, ast.List, ast.Set)):
            break
        required: dict[str, int] = {}
        violations: list[str] = []
        for item in node.value.elts:
            if (
                isinstance(item, ast.Call)
                and isinstance(item.func, ast.Name)
                and item.func.id == "Path"
                and len(item.args) == 1
                and isinstance(item.args[0], ast.Constant)
                and isinstance(item.args[0].value, str)
            ):
                required[Path(item.args[0].value).as_posix()] = item.lineno
            else:
                violations.append(
                    _issue(root, path, item.lineno, "snapshot-dependencies", "required paths must be literal Path values")
                )
        return required, violations
    return {}, [_issue(root, path, 1, "snapshot-dependencies", "REQUIRED_SNAPSHOT_FILES is missing")]


class _AssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.assets: list[tuple[str, int]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if key.lower() in {"src", "href"} and value:
                self.assets.append((value, self.getpos()[0]))


def _workbench_assets(root: Path) -> tuple[set[str], list[str]]:
    index = root / "window" / "kimi_vendor" / "index.html"
    assets = {"window/kimi_vendor/index.html"}
    violations: list[str] = []
    try:
        parser = _AssetParser()
        parser.feed(_read_text(index))
    except (OSError, UnicodeError) as exc:
        return assets, [_issue(root, index, 1, "snapshot-dependencies", f"cannot parse Workbench HTML: {exc}")]
    for raw, line in parser.assets:
        parsed = urlsplit(raw)
        if parsed.scheme or parsed.netloc or not parsed.path:
            continue
        path = parsed.path
        if path.startswith("#"):
            continue
        if path in {"snapshot.js", "/snapshot.js"} or path.startswith("/api/"):
            continue
        if path == "window-status.js":
            path = "workbench.js"
        elif path == "/window-status.js":
            path = "/workbench.js"
        if path.startswith("/"):
            relative = (Path("window/kimi_vendor") / unquote(path).lstrip("/")).as_posix()
        else:
            relative = (Path("window/kimi_vendor") / unquote(path)).as_posix()
        assets.add(relative)
        if not (root / relative).is_file():
            violations.append(_issue(root, index, line, "snapshot-dependencies", f"missing Workbench asset: {relative}"))
    return assets, violations


_LEGACY_OPTIONAL_TRISESSION_IMPORTS = frozenset({
    "trisession.admin_auth",
    "trisession.antigravity_bridge",
    "trisession.cli_trust",
    "trisession.readonly_mounts",
    "trisession.verifier_sandbox",
})


def check_snapshot_dependencies(root: Path) -> list[str]:
    required, violations = _required_snapshot_files(root)
    needed: set[str] = set()
    pending = [root / "src" / "teamupd" / "__main__.py", root / "src" / "teamupd" / "reloader.py"]
    visited: set[Path] = set()
    while pending:
        path = pending.pop()
        if path in visited:
            continue
        visited.add(path)
        relative = _relative(root, path)
        needed.add(relative)
        try:
            tree = ast.parse(_read_text(path), filename=str(path))
        except (OSError, UnicodeError, SyntaxError) as exc:
            violations.append(
                _issue(root, path, getattr(exc, "lineno", 1), "snapshot-dependencies", f"missing or invalid dependency: {exc}")
            )
            continue
        for module, line, report_unresolved in _import_refs(root, path, tree):
            if not module.startswith(("teamupd", "trisession")):
                continue
            parts = module.split(".")
            for length in range(1, len(parts) + 1):
                dependency_name = ".".join(parts[:length])
                dependency = _module_path(root, dependency_name)
                if dependency is None:
                    continue
                if not dependency.is_file():
                    if report_unresolved and dependency_name not in _LEGACY_OPTIONAL_TRISESSION_IMPORTS:
                        violations.append(
                            _issue(
                                root,
                                path,
                                line,
                                "snapshot-dependencies",
                                f"unresolved local import: {dependency_name}",
                            )
                        )
                    break
                needed.add(_relative(root, dependency))
                if dependency not in visited:
                    pending.append(dependency)
    assets, asset_violations = _workbench_assets(root)
    needed.update(assets)
    violations.extend(asset_violations)
    for relative in sorted(needed):
        if relative not in required:
            violations.append(
                _issue(root, root / relative, 1, "snapshot-dependencies", "missing REQUIRED_SNAPSHOT_FILES declaration")
            )
    for relative, line in sorted(required.items()):
        if relative == "manifest.json":
            continue
        if not (root / relative).is_file():
            violations.append(
                _issue(root, root / "src" / "teamupd" / "reloader.py", line, "snapshot-dependencies", f"declared file does not exist: {relative}")
            )
    return violations


CHECKS = (
    check_document_links,
    check_readme_versions,
    check_process_documents,
    check_ai_wave_comments,
    check_windows_subprocess,
    check_snapshot_dependencies,
)


def run_checks(root: Path = ROOT) -> list[str]:
    violations: list[str] = []
    for check in CHECKS:
        violations.extend(check(root))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Team Up repository anti-rot static checks.")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    violations = run_checks(args.root.resolve())
    if violations:
        print("\n".join(violations))
        return 1
    print(f"repo hygiene: {len(CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
