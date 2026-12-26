"""What each module of a source tree imports, read from its AST: nothing is run. Used by the dependency tests."""

import ast
import re
from dataclasses import dataclass
from pathlib import Path

# Calls which load a module by name.
LOADERS = {"__import__", "builtins.__import__", "importlib.__import__", "importlib.import_module",
           "pkgutil.resolve_name", "runpy.run_module"}
# Calls which run code the scan can't follow.
OPAQUE = {"eval", "exec", "importlib.machinery.SourceFileLoader", "importlib.util.spec_from_file_location",
          "runpy.run_path"}
MODULE_NAME = re.compile(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)(?::[\w.]+)?")


@dataclass(frozen=True)
class Import:
    source: str
    target: str
    line: int
    # "static": an import statement; "dynamic": a loader called with a literal; "implied": a package on the way to a
    # target, whose __init__.py the import also runs; "reference": a string naming a module, for something else to load.
    kind: str


@dataclass(frozen=True)
class Unresolved:
    source: str
    code: str
    line: int


@dataclass(frozen=True)
class Scan:
    modules: dict[str, Path]
    imports: tuple[Import, ...]
    unresolved: tuple[Unresolved, ...]


def scan(package: Path) -> Scan:
    """Every module under the package folder `package`, named from the folder's own name down."""
    modules = {}
    for path in sorted(package.rglob("*.py")):
        parts = path.relative_to(package.parent).with_suffix("").parts
        modules[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path
    imports, unresolved = [], []
    for name, path in modules.items():
        _Module(name, path, modules, imports, unresolved).scan()
    return Scan(modules, tuple(imports), tuple(unresolved))


def _ancestors(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts))]


def _literal(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _Module:
    def __init__(self, name, path, modules, imports, unresolved):
        self.name, self.modules, self.imports, self.unresolved = name, modules, imports, unresolved
        self.package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        self.tree = ast.parse(path.read_text(), str(path))
        self.parents = {child: node for node in ast.walk(self.tree) for child in ast.iter_child_nodes(node)}
        self.aliases = {}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                for a in node.names:
                    self.aliases[a.asname or a.name] = f"{node.module}.{a.name}"

    def add(self, target: str, line: int, kind: str) -> None:
        self.imports.append(Import(self.name, target, line, kind))
        if kind == "reference":
            return
        # The source's own packages are already loaded when it runs.
        loaded = {self.name, *_ancestors(self.name)}
        for package in _ancestors(target):
            if package in self.modules and package not in loaded:
                self.imports.append(Import(self.name, package, line, "implied"))

    def cannot(self, node) -> None:
        while not hasattr(node, "lineno"):  # A comprehension has none; its parent expression does.
            node = self.parents[node]
        self.unresolved.append(Unresolved(self.name, ast.unparse(node), node.lineno))

    def relative(self, level: int, module: str, package: str) -> str:
        parts = package.split(".")
        if level > len(parts):
            raise ValueError(f"{self.name}: relative import leaves the top package")
        return ".".join([*parts[:len(parts) - level + 1], *([module] if module else [])])

    def from_import(self, base: str, names: list[str], line: int, kind: str) -> None:
        for name in names:
            submodule = f"{base}.{name}"
            self.add(submodule if submodule in self.modules else base, line, kind)

    def qualified(self, node) -> str | None:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id if node.id in {"__import__", "eval", "exec"} else None)
        if isinstance(node, ast.Attribute) and (base := self.qualified(node.value)):
            return f"{base}.{node.attr}"
        return None

    def scan(self) -> None:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.add(a.name, node.lineno, "static")
            elif isinstance(node, ast.ImportFrom):
                base = self.relative(node.level, node.module, self.package) if node.level else node.module
                self.from_import(base, [a.name for a in node.names], node.lineno, "static")
            elif isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                self.loader_use(node)
            elif (text := _literal(node)) and (match := MODULE_NAME.fullmatch(text)) and match[1] in self.modules:
                self.add(match[1], node.lineno, "reference")

    def loader_use(self, node) -> None:
        name, parent = self.qualified(node), self.parents[node]
        called = isinstance(parent, ast.Call) and parent.func is node
        if name in LOADERS:
            if called:
                self.load(parent, name)
            else:
                self.cannot(parent)
        elif name in OPAQUE or name == "importlib" and not isinstance(parent, ast.Attribute):
            self.cannot(parent)
        elif name == "sys.modules":
            self.loaded_module(node, parent)

    def loaded_module(self, node, parent) -> None:
        """`sys.modules` hands out a module without an import."""
        if isinstance(parent, ast.Compare):
            return
        key, use = None, parent
        if isinstance(parent, ast.Subscript):
            key = parent.slice
        elif isinstance(parent, ast.Attribute) and parent.attr == "get":
            use = self.parents[parent]
            key = use.args[0] if isinstance(use, ast.Call) and use.args else None
        if isinstance(key, ast.Name) and key.id == "__name__":
            return
        if text := _literal(key):
            self.add(text, node.lineno, "dynamic")
        else:
            self.cannot(use)

    def load(self, call: ast.Call, loader: str) -> None:
        keywords = {k.arg: k.value for k in call.keywords}

        def argument(position, keyword):
            return call.args[position] if len(call.args) > position else keywords.get(keyword)

        first = argument(0, "name" if loader != "runpy.run_module" else "mod_name")
        if isinstance(first, ast.Name) and first.id == "__name__":
            return
        target = _literal(first)
        if target is None or None in keywords or any(isinstance(a, ast.Starred) for a in call.args):
            return self.cannot(call)
        if loader.endswith("__import__"):
            return self.builtin_import(call, target, argument(3, "fromlist"), argument(4, "level"))
        if loader == "pkgutil.resolve_name":
            target = target.partition(":")[0]
            while target not in self.modules and "." in target and target.startswith(self.name.split(".")[0] + "."):
                target = target.rpartition(".")[0]
        if target.startswith("."):
            anchor = argument(1, "package")
            package = _literal(anchor)
            if isinstance(anchor, ast.Name) and anchor.id in {"__name__", "__package__"}:
                package = self.name if anchor.id == "__name__" else self.package
            if package is None:
                return self.cannot(call)
            level = len(target) - len(target.lstrip("."))
            target = self.relative(level, target[level:], package)
        self.add(target, call.lineno, "dynamic")

    def builtin_import(self, call, target, fromlist, level) -> None:
        if level is not None:
            if not (isinstance(level, ast.Constant) and isinstance(level.value, int)):
                return self.cannot(call)
            if level.value:
                target = self.relative(level.value, target, self.package)
        if fromlist is None or isinstance(fromlist, ast.Constant) and fromlist.value is None:
            return self.add(target, call.lineno, "dynamic")
        names = [_literal(e) for e in fromlist.elts] if isinstance(fromlist, (ast.List, ast.Tuple)) else [None]
        if None in names:
            return self.cannot(call)
        if not names:
            return self.add(target, call.lineno, "dynamic")
        self.from_import(target, names, call.lineno, "dynamic")
