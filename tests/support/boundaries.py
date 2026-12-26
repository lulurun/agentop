"""The checks behind the dependency tests, over any source tree, so that fixtures can show each one failing."""

import ast
from collections import Counter
from pathlib import Path

from tests.support.imports import Scan

CORE = "agentop.core"
RELAY = "agentop.plugins.relay"


def within(name: str, package: str) -> bool:
    return name == package or name.startswith(package + ".")


def runtime(scan: Scan):
    """What a module itself imports: not the packages on the way, nor strings."""
    return [i for i in scan.imports if i.kind in ("static", "dynamic")]


def ratchet(found: set, allowed: set, new: str, stale: str) -> None:
    """Fails for anything not allowed, and for anything allowed which is no longer there."""
    problems = []
    if found - allowed:
        problems.append(f"{new}: {sorted(found - allowed)}")
    if allowed - found:
        problems.append(f"{stale}: {sorted(allowed - found)}")
    assert not problems, "\n".join(problems)


def check_core_depends_on_nothing_above(scan: Scan, may_use: set[str]) -> None:
    outside = {(i.source, i.target) for i in runtime(scan)
               if within(i.source, CORE) and within(i.target, "agentop") and not within(i.target, CORE)}
    bad = sorted(pair for pair in outside if pair[1] not in may_use)
    assert not bad, f"The core imports what is above it: {bad}. Move what it needs into the core, or pass it in."
    ratchet({target for _, target in outside}, may_use, "Not allowed", "No longer imported; take them off CORE_MAY_USE")


def check_only_the_cores_interface_is_used(scan: Scan, implements_harness: set[str], reaching_in: dict,
                                           stands_for: dict | None = None) -> None:
    """`stands_for` says which modules an entry (file, module) of `reaching_in` means, where not the one it names."""
    root = scan.modules["agentop"].parent.parent
    reaching, implemented = set(), set()
    for i in runtime(scan):
        if within(i.source, CORE) or not i.target.startswith(CORE + "."):
            continue
        module = i.target.removeprefix(CORE + ".")
        if within(i.source, "agentop.harnesses") and module in implements_harness:
            implemented.add(module)
            continue
        reaching.add((scan.modules[i.source].relative_to(root).as_posix(), module))
    entries = {(path, module) for path, modules in reaching_in.items() for module in modules}
    unused = sorted(set(stands_for or {}) - entries)
    assert not unused, f"Not in STILL_REACHING_IN any more; take them off the list beside it: {unused}"
    allowed = {(path, m) for path, module in entries for m in (stands_for or {}).get((path, module), {module})}
    ratchet(reaching, allowed,
            "Use agentop.core's interface instead of its modules",
            "No longer imported; take them off STILL_REACHING_IN")
    ratchet(implemented, implements_harness, "Not allowed", "No harness uses these; take them off IMPLEMENTS_HARNESS")


def check_unresolved(scan: Scan, packages: tuple[str, ...], reviewed: list[tuple[str, str]]) -> None:
    """Fails for a dynamic load in `packages` which the scan can't follow, unless reviewed as (module, code)."""
    found = Counter((u.source, u.code) for u in scan.unresolved if any(within(u.source, p) for p in packages))
    allowed = Counter(reviewed)
    problems = []
    if found - allowed:
        lines = sorted((u.source, u.line, u.code) for u in scan.unresolved if (u.source, u.code) in found - allowed)
        problems.append(f"The dependency tests can't tell what these load; import by a literal name: {lines}")
    if allowed - found:
        problems.append(f"No longer there; take them off the reviewed list: {sorted(allowed - found)}")
    assert not problems, "\n".join(problems)


def graph(scan: Scan, package: str) -> dict[str, set[str]]:
    """Who imports whom among the modules of `package`, by name below it; its __init__.py is `__init__`."""
    def short(name):
        return "__init__" if name == package else name.removeprefix(package + ".")

    edges = {short(m): set() for m in scan.modules if within(m, package)}
    for i in scan.imports:
        if within(i.source, package) and within(i.target, package) and i.target in scan.modules and i.source != i.target:
            edges[short(i.source)].add(short(i.target))
    return edges


def components(edges: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected components of two or more modules (Tarjan), largest first."""
    index, low, stack, found = {}, {}, [], []

    def visit(node):
        index[node] = low[node] = len(index)
        stack.append(node)
        for other in sorted(edges[node]):
            if other not in index:
                visit(other)
                low[node] = min(low[node], low[other])
            elif other in stack:
                low[node] = min(low[node], index[other])
        if low[node] == index[node]:
            members = stack[stack.index(node):]
            del stack[stack.index(node):]
            if len(members) > 1:
                found.append(sorted(members))

    for node in sorted(edges):
        if node not in index:
            visit(node)
    return sorted(found, key=lambda c: (-len(c), c))


def mutual_pairs(edges: dict[str, set[str]]) -> list[tuple[str, str]]:
    return sorted((a, b) for a in edges for b in edges[a] if a < b and a in edges[b])


def cyclic_edges(edges: dict[str, set[str]]) -> set[tuple[str, str]]:
    return {(a, b) for members in components(edges) for a in members for b in edges[a] if b in members}


def check_cycles(scan: Scan, package: str, baseline: dict[str, set[str]]) -> None:
    found = {f"{a} -> {b}" for a, b in cyclic_edges(graph(scan, package))}
    ratchet(found, {f"{a} -> {b}" for a, targets in baseline.items() for b in targets},
            "New imports inside an import cycle; remove them, or move what both sides need into a module "
            "which imports neither",
            "No longer in a cycle; take them out of the baseline, which only shrinks")


def check_reaches_none(scan: Scan, package: str, modules: set[str], others: set[str]) -> None:
    """Fails if one of `modules` imports one of `others`, itself or through any other module of `package`."""
    edges = graph(scan, package)
    assert not (gone := sorted((modules | others) - set(edges))), f"No such modules: {gone}"
    problems = []
    for start in sorted(modules):
        came, waiting = {start: None}, [start]
        for name in waiting:
            for other in sorted(edges[name] - set(came)):
                came[other] = name
                waiting.append(other)
        for name in sorted(others & set(came)):
            path = [name]
            while came[path[0]]:
                path.insert(0, came[path[0]])
            problems.append(" -> ".join(path))
    assert not problems, f"These may not depend on what is above or beside them: {problems}"


def check_reads_nothing(scan: Scan, module: str, may_use: dict[str, set[str]]) -> None:
    """Fails unless `module`, and each module of agentop it reaches, imports only what `may_use` gives it by full name.

    `may_use` has an entry for each module reached. The packages on the way run first whatever a module does, so they
    are not counted. Opening a file needs no import, so that is refused by its name.
    """
    waiting, reached = [module], set()
    problems = []
    while waiting:
        name = waiting.pop()
        if name in reached:
            continue
        reached.add(name)
        found = {i.target for i in scan.imports if i.source == name and i.kind != "implied"}
        if extra := found - may_use.get(name, set()):
            problems.append(f"{name} may not import {sorted(extra)}")
        waiting += [t for t in found if t in scan.modules]
        tree = ast.parse(scan.modules[name].read_text())
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} & {"open", "input", "breakpoint"}
        used |= {f"time.{n.attr}" for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                 and n.value.id == "time" and n.attr not in ("strftime", "localtime")}
        if used:
            problems.append(f"{name} may not use {sorted(used)}")
    if stale := set(may_use) - reached:
        problems.append(f"No longer reached; take them off: {sorted(stale)}")
    check_unresolved(scan, tuple(reached), [])
    assert not problems, "It decides from what it is handed, so pass this in instead:\n" + "\n".join(problems)


def fixture_tree(root: Path, files: dict[str, str]) -> Path:
    """A source tree `root/agentop` of the given files, each folder of it a package."""
    package = root / "agentop"
    for name, text in files.items():
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for folder in [package, *(p for p in package.rglob("*") if p.is_dir())]:
        (folder / "__init__.py").touch()
    return package
