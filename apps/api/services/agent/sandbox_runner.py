"""Minimal subprocess sandbox for educational Python execution.

The parent process also calls ``validate_sandbox_code`` before launch. This
file repeats that check and installs an audit hook so a bypass of the parent
blacklist cannot reach ``os.system``, ``open``, or a non-allowlisted import.
``ALLOW_INSECURE_PROCESS_SANDBOX`` still selects this backend for trusted
dev and test runs; it does not disable these checks.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import io
import json
import os
import resource
import signal
import sys


ALLOWED_MODULES = {
    "math",
    "random",
    "string",
    "collections",
    "itertools",
    "functools",
    "datetime",
    "json",
    "re",
    "typing",
    "statistics",
    "decimal",
    "fractions",
    "operator",
    "copy",
    "heapq",
    "bisect",
    "array",
}

BLOCKED_BUILTINS = {
    "open",
    "exec",
    "eval",
    "__import__",
    "compile",
    "globals",
    "locals",
    "breakpoint",
    "exit",
    "quit",
    "input",
    "help",
    # Introspection primitives — block sandbox escape via
    # getattr(().__class__, '__bases__')[0].__subclasses__() etc.
    "getattr",
    "setattr",
    "delattr",
    "vars",
    "dir",
    "type",
    "memoryview",
    "super",
    "classmethod",
    "staticmethod",
}

_BLOCKED_CALLS = {
    "eval",
    "exec",
    "compile",
    "open",
    "__import__",
    "breakpoint",
    "globals",
    "locals",
    "getattr",
    "setattr",
    "delattr",
    "vars",
    "dir",
    "input",
    "help",
    "type",
    "memoryview",
    "super",
    "classmethod",
    "staticmethod",
}

_BLOCKED_OPERATOR_HELPERS = {"attrgetter", "methodcaller", "itemgetter"}

_FRAME_ATTRS = {
    "gi_frame",
    "gi_yieldfrom",
    "gi_code",
    "cr_frame",
    "cr_code",
    "ag_frame",
    "ag_code",
    "f_back",
    "f_code",
    "f_globals",
    "f_locals",
    "f_builtins",
    "tb_frame",
    "tb_next",
}

_MAX_CODE_CHARS = 5000

_ALLOWED_NODE_TYPES = {
    ast.Module,
    ast.FunctionDef,
    ast.ClassDef,
    ast.Return,
    ast.Delete,
    ast.Assign,
    ast.AnnAssign,
    ast.AugAssign,
    ast.For,
    ast.While,
    ast.If,
    ast.With,
    ast.withitem,
    ast.Raise,
    ast.Try,
    ast.ExceptHandler,
    ast.Assert,
    ast.Pass,
    ast.Break,
    ast.Continue,
    ast.BoolOp,
    ast.NamedExpr,
    ast.BinOp,
    ast.UnaryOp,
    ast.Lambda,
    ast.IfExp,
    ast.Dict,
    ast.Set,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.Compare,
    ast.Call,
    ast.FormattedValue,
    ast.JoinedStr,
    ast.Constant,
    ast.Attribute,
    ast.Subscript,
    ast.Starred,
    ast.Name,
    ast.List,
    ast.Tuple,
    ast.Slice,
    ast.Load,
    ast.Store,
    ast.Del,
    ast.Expr,
    ast.arguments,
    ast.arg,
    ast.keyword,
    ast.alias,
    ast.comprehension,
    ast.Import,
    ast.ImportFrom,
    ast.And,
    ast.Or,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.LShift,
    ast.RShift,
    ast.BitOr,
    ast.BitXor,
    ast.BitAnd,
    ast.MatMult,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Is,
    ast.IsNot,
    ast.In,
    ast.NotIn,
    ast.UAdd,
    ast.USub,
    ast.Not,
    ast.Invert,
}
for _match_name in (
    "Match",
    "match_case",
    "MatchValue",
    "MatchSingleton",
    "MatchSequence",
    "MatchStar",
    "MatchMapping",
    "MatchClass",
    "MatchAs",
    "MatchOr",
):
    _match_type = getattr(ast, _match_name, None)
    if _match_type is not None:
        _ALLOWED_NODE_TYPES.add(_match_type)


class _SandboxSafetyVisitor(ast.NodeVisitor):
    """Allowlist syntax and reject the attribute/call shapes used to escape."""

    def __init__(self) -> None:
        self.errors: list[str] = []

    def visit(self, node: ast.AST) -> None:
        if type(node) not in _ALLOWED_NODE_TYPES:
            self.errors.append(f"Blocked syntax: {type(node).__name__}")
            return
        super().visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            top = alias.name.split(".")[0]
            if top not in ALLOWED_MODULES:
                self.errors.append(f"Blocked import: {alias.name}")
            self._reject_alias(alias)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module is None or node.level:
            self.errors.append("Blocked import: relative import")
        else:
            top = node.module.split(".")[0]
            if top not in ALLOWED_MODULES:
                self.errors.append(f"Blocked import: {node.module}")
        for alias in node.names:
            if alias.name == "*":
                self.errors.append("Blocked import: star import")
            elif alias.name.startswith("_") or alias.name in _BLOCKED_OPERATOR_HELPERS:
                self.errors.append(f"Blocked import: {alias.name}")
            self._reject_alias(alias)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        name = node.attr
        if (
            name.startswith("__")
            or name.endswith("__")
            or name in _FRAME_ATTRS
            or name in _BLOCKED_OPERATOR_HELPERS
            or name in _BLOCKED_CALLS
        ):
            self.errors.append(f"Blocked attribute access: {name}")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        # Subscript calls hide the callee, as in recovered_builtins["eval"]().
        if isinstance(func, ast.Subscript):
            self.errors.append("Blocked call: subscript target")
        elif isinstance(func, ast.Name) and func.id in _BLOCKED_CALLS:
            self.errors.append(f"Blocked call: {func.id}()")
        elif isinstance(func, ast.Attribute) and (
            func.attr in _BLOCKED_CALLS or func.attr in _BLOCKED_OPERATOR_HELPERS
        ):
            self.errors.append(f"Blocked call: {func.attr}()")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load) and node.id in {
            "__builtins__",
            "__loader__",
            "__spec__",
            "__import__",
        }:
            self.errors.append(f"Blocked name: {node.id}")
        self.generic_visit(node)

    def _reject_alias(self, alias: ast.alias) -> None:
        if alias.asname and (
            alias.asname.startswith("_") or alias.asname in _BLOCKED_CALLS
        ):
            self.errors.append(f"Blocked import alias: {alias.asname}")


def validate_sandbox_code(code: str) -> str | None:
    """Return an error message when ``code`` must not be executed."""
    if len(code) > _MAX_CODE_CHARS:
        return "Code too long (max 5000 characters)"
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return f"SyntaxError: {exc.msg}"
    visitor = _SandboxSafetyVisitor()
    visitor.visit(tree)
    if visitor.errors:
        return visitor.errors[0]
    return None


def _apply_limits() -> None:
    def _safe_set(limit_name: int, soft: int, hard: int) -> None:
        try:
            current_soft, current_hard = resource.getrlimit(limit_name)
            target_hard = min(
                hard, current_hard if current_hard != resource.RLIM_INFINITY else hard
            )
            target_soft = min(soft, target_hard)
            resource.setrlimit(limit_name, (target_soft, target_hard))
        except (ValueError, OSError):
            return

    _safe_set(resource.RLIMIT_CPU, 2, 2)
    _safe_set(resource.RLIMIT_FSIZE, 1024 * 1024, 1024 * 1024)
    _safe_set(resource.RLIMIT_NOFILE, 32, 32)
    memory_limit = 256 * 1024 * 1024
    _safe_set(resource.RLIMIT_AS, memory_limit, memory_limit)
    signal.alarm(3)


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    top = str(name).split(".")[0]
    if level or top not in ALLOWED_MODULES:
        raise ImportError(f"Module '{name}' is not allowed")
    return builtins.__import__(name, globals, locals, fromlist, level)


def _guard_open(args) -> None:
    path = args[0] if args else ""
    mode = args[1] if len(args) > 1 else "r"
    if not isinstance(path, (str, bytes, os.PathLike)):
        raise PermissionError("blocked open")
    text = os.fspath(path)
    if isinstance(text, bytes):
        text = text.decode("utf-8", "surrogateescape")
    mode_text = mode.decode() if isinstance(mode, bytes) else str(mode)
    if any(flag in mode_text for flag in ("w", "a", "x", "+")):
        raise PermissionError("blocked open")
    real = os.path.realpath(text)
    roots = (
        os.path.realpath(os.path.dirname(os.__file__)),
        os.path.realpath(sys.prefix),
    )
    if not any(real == root or real.startswith(root + os.sep) for root in roots):
        raise PermissionError("blocked open")


def _install_audit_hook() -> None:
    def _audit(event: str, args) -> None:
        if event == "import":
            imported = str(args[0]).split(".")[0] if args else ""
            if imported not in ALLOWED_MODULES:
                raise PermissionError(f"blocked import {imported}")
            return
        if event == "open":
            _guard_open(args)
            return
        if event.startswith(
            (
                "os.",
                "subprocess.",
                "ctypes.",
                "socket.",
                "ssl.",
                "http.",
                "urllib.",
                "webbrowser.",
                "shutil.",
                "pickle.",
                "sqlite3.",
                "pty.",
                "mmap.",
            )
        ) or event in {
            "compile",
            "code.__new__",
            "sys._getframe",
            "sys._current_frames",
            "sys.addaudithook",
        }:
            raise PermissionError(f"blocked {event}")

    sys.addaudithook(_audit)


def _build_globals() -> dict:
    safe_builtins = {
        key: value
        for key, value in vars(builtins).items()
        if key not in BLOCKED_BUILTINS
    }
    safe_builtins["__import__"] = _safe_import
    safe_globals = {"__builtins__": safe_builtins}
    for module_name in ALLOWED_MODULES:
        try:
            safe_globals[module_name] = builtins.__import__(module_name)
        except (ImportError, ModuleNotFoundError):
            continue
    return safe_globals


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload))


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        code = str(payload.get("code", ""))
        problem = validate_sandbox_code(code)
        if problem:
            _emit({"success": False, "output": "", "error": problem})
            return 1
        # Import allowlisted modules and compile before the audit hook.
        # The hook rejects later compile() calls and non-allowlisted imports.
        safe_globals = _build_globals()
        compiled = compile(code, "<sandbox>", "exec")
        _apply_limits()
        os.environ.clear()
        _install_audit_hook()

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()

        with (
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            exec(compiled, safe_globals)  # noqa: S102

        _emit(
            {
                "success": True,
                "output": stdout_buf.getvalue()[:2000],
                "error": stderr_buf.getvalue()[:500],
            }
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - any student error becomes JSON
        _emit(
            {
                "success": False,
                "output": "",
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
