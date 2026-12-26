#!/usr/bin/env python3
"""Compare the loads of Relay state in two checkouts: time, decodes and memory, in both storage schemas.

    python scripts/bench-relay-loads.py [--base REVISION] [--runs 7] [--soak 20] [--json]

Each checkout and schema has a process with its own temporary home; their runs alternate. Needs the test dependencies.
"""

import argparse
import importlib.util
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MEASURES = {
    'load': 'warm load of all projects',
    'pass': 'pass, nothing changed',
    'restart': 'first two passes after a restart',
    'one changed': 'pass, one project changed',
    'all changed': 'pass, every project changed',
}


def options():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--base', default='c7bbe72', help='revision to compare with (default: the one before reuse)')
    parser.add_argument('--runs', type=int, default=7)
    parser.add_argument('--soak', type=int, default=20, help='passes before memory is read; 300 is 10 minutes of service')
    parser.add_argument('--projects', type=int, default=4)
    parser.add_argument('--workers', type=int, default=240, help='ended Workers over all projects')
    parser.add_argument('--usage', type=int, default=20_000, help='usage rows over all projects, at least')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--child', type=int, help=argparse.SUPPRESS)
    return parser.parse_args()


# ---------------------------------------------------------------------- the process of one checkout and schema


def older_names():
    """In a revision which kept these in other modules, let them be found where they are now."""
    package = importlib.import_module('agentop.plugins.relay')
    for name, before in {'store': 'relay', 'schema': 'relay', 'records': 'engine', 'plans': 'engine', 'migration': 'journal'}.items():
        if importlib.util.find_spec(f'agentop.plugins.relay.{name}') is None:
            module = importlib.import_module(f'agentop.plugins.relay.{before}')
            sys.modules[f'agentop.plugins.relay.{name}'] = module
            setattr(package, name, module)


def build(world, args, names):
    from relay_history import said, used

    from agentop.plugins.relay import store

    each = args.workers // args.projects
    rows = math.ceil(args.usage / args.workers)
    for name in names:
        world.project(name)
        threads = world.workers(name, ['claude' if n % 4 == 3 else 'codex' for n in range(each)])
        now = time.time()
        for n, thread in enumerate(threads):
            if n % 4 == 3:
                world.claude_log(thread, *(said(now, f'r{i}', 7) for i in range(rows)))
            else:
                world.rollout(thread, *(used(now, 5 * i, 5) for i in range(1, rows + 1)), day=f'2026/01/{n % 28 + 1:02d}')
        world.rollout(f'{name}-paxton-thread', used(now, 5, 5))
        data = store.load(name)
        for worker in data['workers'].values():
            worker.update(brief=f'brief of {worker["id"]} ' * 500, goal='Measure', acceptance=['Done'])
        world.save(name, data)


def rss():
    return int(next(line for line in Path('/proc/self/status').read_text().splitlines()
                    if line.startswith('VmRSS')).split()[1]) / 1024 if Path('/proc/self/status').exists() else 0


def child(args):
    # The checkout under test comes first on the path; the world is this script's checkout's, the same for both.
    sys.path.append(str(ROOT / 'tests/support'))
    import pytest

    older_names()
    from relay_history import World, used, write

    from agentop.core import Projects
    from agentop.plugins.relay import migration, store

    decode = 'read_state' if hasattr(store, 'read_state') else '_read_state'
    reads, real = [0], getattr(store, decode)

    def counted(*a, **k):
        reads[0] += 1
        return real(*a, **k)

    with tempfile.TemporaryDirectory(prefix='relay-loads-') as folder, pytest.MonkeyPatch.context() as patch:
        world = World(Path(folder) / 'home', patch)
        names = [f'p{n}' for n in range(args.projects)]
        build(world, args, names)
        world.restart()
        done = -1
        while done != (done := sum(len(world.ledger(n)['rows']) for n in names)):
            world.sweep(5)
        if args.child == 3:
            for name in names:
                migration.migrate(Projects.find(name), apply=True)
        setattr(store, decode, counted)
        world.sweep(later=300)
        time.sleep(2)
        world.sweep(5)
        totals, saved = dict.fromkeys(names, 5), [time.monotonic()]

        def settle():
            """A service leaves 2 seconds between passes, so what one saves has settled when the next loads it."""
            time.sleep(max(0, saved[0] + 1.6 - time.monotonic()))

        def append(names):
            settle()
            for name in names:
                totals[name] += 4
                write(world.codex / f'sessions/2026/01/01/rollout-2026-01-01T00-00-00-{name}-paxton-thread.jsonl',
                      used(time.time(), totals[name], 4))

        def load():
            for name in names:
                with store.locked(name):
                    store.load(name)

        def measure(what):
            if 'changed' in what:
                append(names if what == 'all changed' else names[:1])
            elif what == 'restart':
                settle()
                world.restart()
            elif what != last[0]:
                settle()
                world.sweep(3)
            last[0] = what
            before, wall, cpu = reads[0], time.perf_counter(), time.process_time()
            if what == 'load':
                load()
            else:
                world.sweep(2 if what == 'restart' else 1)
            wall, cpu, saved[0] = time.perf_counter() - wall, time.process_time() - cpu, time.monotonic()
            return {'cpu': cpu * 1000, 'wall': wall * 1000, 'decodes': reads[0] - before}

        last = [None]

        def soak(passes):
            peak = 0
            for n in range(passes):
                if n % 10 == 5:
                    append(names[:1])
                    world.sweep()
                    saved[0] = time.monotonic()
                    settle()
                else:
                    world.sweep()
                peak = max(peak, rss())
            return {'rss': rss(), 'peak': peak}

        print(json.dumps({'rows': done, 'state': sum(len(json.dumps(store.load(n), indent=2)) for n in names),
                          'warnings': world.warnings}), flush=True)
        for line in sys.stdin:
            what = line.strip()
            print(json.dumps(soak(args.soak) if what == 'soak' else measure(what)), flush=True)
        assert not world.warnings, world.warnings


# ---------------------------------------------------------------------- the comparison


def start(source, schema, args):
    env = {**os.environ, 'PYTHONPATH': str(source / 'src')}
    env.pop('PYTHONSAFEPATH', None)
    command = [sys.executable, __file__, '--child', str(schema), '--soak', str(args.soak)]
    for name in ('projects', 'workers', 'usage'):
        command += [f'--{name}', str(getattr(args, name))]
    return subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=source)


def ask(process, what):
    process.stdin.write(what + '\n')
    process.stdin.flush()
    return json.loads(process.stdout.readline())


def summary(samples, key):
    values = sorted(s[key] for s in samples)
    quarter = len(values) // 4
    return {'median': round(statistics.median(values), 1), 'low': round(values[quarter], 1),
            'high': round(values[-1 - quarter], 1)}


def compare(sources, schema, args):
    processes = {name: start(source, schema, args) for name, source in sources.items()}
    try:
        about = {name: json.loads(p.stdout.readline()) for name, p in processes.items()}
        samples = {name: {what: [] for what in MEASURES} for name in processes}
        for what in MEASURES:
            for n in range(args.runs):
                for name in list(processes)[::1 if n % 2 else -1]:
                    samples[name][what].append(ask(processes[name], what))
        for process in processes.values():
            process.stdin.write('soak\n')
            process.stdin.flush()
        memory = {name: json.loads(p.stdout.readline()) for name, p in processes.items()}
    finally:
        for process in processes.values():
            process.stdin.close()
            process.wait(60)
    return {'about': about, 'memory_mib': memory, 'measures': {what: {name: {
        key: summary(samples[name][what], key) for key in ('cpu', 'wall', 'decodes')} for name in processes}
        for what in MEASURES}}


def main():
    args = options()
    if args.child:
        return child(args)
    with tempfile.TemporaryDirectory(prefix='relay-loads-base-') as folder:
        archive = subprocess.run(['git', '-C', str(ROOT), 'archive', args.base, 'src'], check=True, capture_output=True)
        subprocess.run(['tar', '-x', '-C', folder], input=archive.stdout, check=True)
        sources = {'base': Path(folder), 'here': ROOT}
        with ThreadPoolExecutor() as pool:
            found = pool.map(lambda schema: compare(sources, schema, args), (2, 3))
            result = {f'schema {schema}': one for schema, one in zip((2, 3), found, strict=True)}
    if args.json:
        print(json.dumps(result, indent=2))
        return
    for schema, found in result.items():
        about = found['about']['here']
        print(f'\n{schema}: {args.projects} projects, {args.workers} ended Workers, {about["rows"]} usage rows, '
              f'{about["state"] / 1e6:.0f} MB of state; ms, median (quartiles) of {args.runs}')
        print(f'{"":30}{"base CPU":>22}{"CPU here":>22}{"base wall":>22}{"wall here":>22}{"decodes":>10}')
        for what, label in MEASURES.items():
            rows = found['measures'][what]
            cells = [f'{r["median"]:.0f} ({r["low"]:.0f}-{r["high"]:.0f})'
                     for key in ('cpu', 'wall') for r in (rows['base'][key], rows['here'][key])]
            decodes = '{:g} > {:g}'.format(*(rows[name]['decodes']['median'] for name in ('base', 'here')))
            print(f'{label:30}' + ''.join(f'{cell:>22}' for cell in cells) + f'{decodes:>10}')
        memory = found['memory_mib']
        print(f'memory after {args.soak} passes: {memory["base"]["rss"]:.0f} > {memory["here"]["rss"]:.0f} MiB '
              f'(highest {memory["base"]["peak"]:.0f} > {memory["here"]["peak"]:.0f})')


if __name__ == '__main__':
    main()
