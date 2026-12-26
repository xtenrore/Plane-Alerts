"""Finds database calls that would run on the event loop, by reading the source."""
from __future__ import annotations

import ast
from pathlib import Path

# The methods of V7Database that block. Async code uses the ones with an "a" in front.
BLOCKING = frozenset({
    "connection", "initialize", "fetch_one", "fetch_all", "fetch_scalar", "execute", "get_setting", "get_all_settings",
    "set_settings", "write_audit", "applied_migrations", "db_size_bytes",
})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _own_calls(function: ast.AST) -> list[ast.Call]:
    """The calls a function makes itself, without those of functions defined inside it: they run when they are called."""
    found, todo = [], list(ast.iter_child_nodes(function))
    while todo:
        node = todo.pop()
        if isinstance(node, _FUNCTIONS):
            continue
        if isinstance(node, ast.Call):
            found.append(node)
        todo.extend(ast.iter_child_nodes(node))
    return found


def _name(call: ast.Call) -> str:
    return f".{call.func.attr}" if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else ""


def _definitions(tree: ast.Module) -> list[tuple[str, ast.FunctionDef]]:
    """Every function that is not async, by the way it is called: "name" or, for a method, ".name"."""
    methods = {
        id(item) for node in ast.walk(tree) if isinstance(node, ast.ClassDef) for item in node.body if isinstance(item, ast.FunctionDef)
    }
    return [
        (f".{node.name}" if id(node) in methods else node.name, node)
        for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    ]


def blocking_calls(folder: Path) -> list[str]:
    """Every call in an async function that reads or writes the database directly, or through functions that do."""
    trees = {file: ast.parse(file.read_text(encoding="utf-8")) for file in sorted(folder.rglob("*.py"))}
    functions: dict[str, list[ast.FunctionDef]] = {}
    for tree in trees.values():
        for name, function in _definitions(tree):
            functions.setdefault(name, []).append(function)
    blocks = {f".{name}" for name in BLOCKING}
    while True:
        more = {
            name for name, all_of_it in functions.items()
            if name not in blocks and all(any(_name(call) in blocks for call in _own_calls(function)) for function in all_of_it)
        }
        if not more:
            break
        blocks |= more
    return [
        f"{file.relative_to(folder).as_posix()}:{call.lineno} {node.name} calls {ast.unparse(call.func)}()"
        for file, tree in trees.items()
        for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
        for call in sorted(_own_calls(node), key=lambda call: call.lineno) if _name(call) in blocks
    ]
