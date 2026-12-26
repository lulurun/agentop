"""Finds what writes the launch fields of a Worker's record, read from the AST: nothing is run.

It goes by the name of the key, not by what the record is, so the same key of another record is found too and must be
reviewed. It can't see a key computed at run time, a record's field changed through an argument or an attribute, a whole
record built or replaced under names it can't tell, nor a copy such as `{**w, 'launch': ...}` saved in its place.
"""

import ast
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from tests.support.boundaries import ratchet

READS = {"get", "setdefault", "pop"}
CHANGES = {"append", "clear", "extend", "insert", "pop", "popitem", "remove", "setdefault", "update",
           "__setitem__", "__delitem__"}
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
BY_KEY = {"pop", "setdefault", "__setitem__", "__delitem__"}


@dataclass(frozen=True)
class Write:
    module: str
    function: str
    receiver: str
    key: str
    line: int

    @property
    def entry(self) -> tuple[str, str, str, str]:
        return self.module, self.function, self.receiver, self.key


class _Module(ast.NodeVisitor):
    def __init__(self, name: str, tree: ast.AST, fields: tuple[str, ...]):
        self.name, self.fields = name, set(fields)
        self.functions, self.found = [], []
        self.names, self.aliases = self.bound(tree), {}
        self.visit(tree)

    def bound(self, tree) -> dict[str, set[str]]:
        """The strings a name of this scope stands for: a constant, or a loop over some."""
        found, left = {}, list(ast.iter_child_nodes(tree))
        while left:
            node = left.pop()
            if isinstance(node, SCOPES):
                continue
            left.extend(ast.iter_child_nodes(node))
            if isinstance(node, ast.Assign):
                targets, values = node.targets, [node.value]
            elif isinstance(node, (ast.For, ast.comprehension)):
                targets, values = [node.target], getattr(node.iter, "elts", [])
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, set()).update(
                        v.value for v in values if isinstance(v, ast.Constant) and isinstance(v.value, str))
        return found

    def keys(self, node) -> set[str]:
        if isinstance(node, ast.Constant):
            return {node.value} & self.fields if isinstance(node.value, str) else set()
        return self.names.get(node.id, set()) & self.fields if isinstance(node, ast.Name) else set()

    def given(self, node) -> set[str]:
        """The owned keys of a mapping written out in the code."""
        if isinstance(node, ast.Dict):
            return set().union(*(self.keys(k) if k else self.given(v) for k, v in zip(node.keys, node.values)), set())
        if isinstance(node, ast.IfExp):
            return self.given(node.body) | self.given(node.orelse)
        if isinstance(node, (ast.BinOp, ast.BoolOp)):
            return set().union(*map(self.given, node.values if isinstance(node, ast.BoolOp) else (node.left, node.right)))
        if isinstance(node, (ast.List, ast.Tuple)):
            return set().union(*(self.keys(e.elts[0]) for e in node.elts if isinstance(e, ast.Tuple) and e.elts), set())
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
            return self.passed(node)
        return set()

    def passed(self, call) -> set[str]:
        found = {k.arg for k in call.keywords} & self.fields
        for node in (*call.args, *(k.value for k in call.keywords if k.arg is None)):
            found |= self.given(node)
        return found

    def within(self, node) -> tuple[str, str] | None:
        """(receiver, key) when `node` is, or is inside, the value of an owned field."""
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id)
        if isinstance(node, ast.BoolOp):
            return next(filter(None, map(self.within, node.values)), None)
        if isinstance(node, ast.Subscript):
            keys, base = self.keys(node.slice), node.value
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in READS and node.args):
            keys, base = self.keys(node.args[0]), node.func.value
        else:
            return None
        return (ast.unparse(base), min(keys)) if keys else self.within(base)

    def add(self, node, receiver, keys) -> None:
        self.found += [Write(self.name, ".".join(self.functions), receiver if isinstance(receiver, str) else
                             ast.unparse(receiver), key, node.lineno) for key in sorted(keys)]

    def function(self, node) -> None:
        outer = self.aliases, self.names
        self.aliases, self.names = dict(self.aliases), {**self.names, **self.bound(node)}
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()
        self.aliases, self.names = outer

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = function

    def alias(self, target, value) -> None:
        if isinstance(target, ast.Name):
            if inside := self.within(value):
                self.aliases[target.id] = inside
            else:
                self.aliases.pop(target.id, None)

    def visit_Assign(self, node) -> None:
        self.generic_visit(node)
        for target in node.targets:
            self.alias(target, node.value)

    def visit_NamedExpr(self, node) -> None:
        self.generic_visit(node)
        self.alias(node.target, node.value)

    def visit_AugAssign(self, node) -> None:
        self.generic_visit(node)
        if isinstance(node.op, ast.BitOr):
            self.add(node, node.target, self.given(node.value))

    def visit_Dict(self, node) -> None:
        self.generic_visit(node)
        # Every Worker has rounds, so this is a whole record written out.
        if any(isinstance(k, ast.Constant) and k.value == "rounds" for k in node.keys):
            self.add(node, "{}", {k for key in node.keys if key for k in self.keys(key)})

    def visit_Subscript(self, node) -> None:
        self.generic_visit(node)
        if isinstance(node.ctx, ast.Load):
            return
        if keys := self.keys(node.slice):
            self.add(node, node.value, keys)
        elif inside := self.within(node.value):
            self.add(node, inside[0], {inside[1]})

    def visit_Call(self, node) -> None:
        self.generic_visit(node)
        name = getattr(node.func, "attr", getattr(node.func, "id", None))
        if name in ("setitem", "delitem") and len(node.args) > 1:
            self.add(node, node.args[0], self.keys(node.args[1]))
        if not isinstance(node.func, ast.Attribute) or name not in CHANGES:
            return
        base = node.func.value
        if isinstance(base, ast.Name) and base.id == "dict" and node.args:
            # dict.update(w, launch=...), dict.pop(w, 'launch')
            base, node = node.args[0], ast.copy_location(ast.Call(node.func, node.args[1:], node.keywords), node)
        keys = self.passed(node) if name == "update" else self.keys(node.args[0]) if name in BY_KEY and node.args else set()
        if keys:
            self.add(node, base, keys)
        elif inside := self.within(base):
            self.add(node, inside[0], {inside[1]})


def writes(package: Path, owner: str, fields: tuple[str, ...]) -> list[Write]:
    """Every write of `fields` in the modules of the folder `package`, but for the module `owner`."""
    found = []
    for path in sorted(package.rglob("*.py")):
        name = path.relative_to(package).with_suffix("").as_posix()
        if name != owner:
            found += _Module(name, ast.parse(path.read_text(), str(path)), fields).found
    return found


def check_writes(package: Path, owner: str, fields: tuple[str, ...], reviewed: dict[tuple, int]) -> None:
    """`reviewed` counts the writes of other records' fields, by (module, function, receiver, key)."""
    found = writes(package, owner, fields)
    lines = {}
    for w in found:
        lines.setdefault(w.entry, []).append(w.line)

    def counted(entries):
        return {(*entry, count) for entry, count in entries.items()}

    ratchet(counted(Counter(w.entry for w in found)), counted(reviewed),
            f"Only {owner}.py writes a Worker's launch fields; call it, or review another record's field "
            f"(module, function, receiver, key, count; lines {lines})",
            "No longer written so; take them off the reviewed list")
