"""Real Relay roles and Workers, with setup followed only by observation."""

import json
import subprocess
import sys
from contextlib import contextmanager

from tools.bench import model_for, wait

from agentop import jsonfile, paths
from agentop.core import Projects, SessionNotFound, Sessions
from agentop.core.status.hooks import event_path
from agentop.harnesses import catalogue
from agentop.plugins.relay import delivery, engine, relay
from tools import tmux


@contextmanager
def setup(bench, harness, name, actions, replacement=None):
    bench.put_agentop_on_path()
    saved = catalogue.load()
    only = json.loads(json.dumps(saved))
    for tool, entry in only['tools'].items():
        entry['installed'] = tool == harness.name
    selected = model_for(harness)
    models = only["tools"][harness.name].get("models", [])
    models.sort(key=lambda model: model["id"] != selected)
    jsonfile.write_json_atomic(catalogue.path(), only)
    jsonfile.write_json_atomic(paths.state_dir() / 'plugins.json', {'relay': {'enabled': True}})
    role = {'tool': harness.name, 'model': model_for(harness)}
    project = Projects.create(name, owner='relay', fresh=True, settings={'paxton': role, 'fox': role, 'decision_timeout': 120})
    # The loop is the plugin's production tick, in its own process, without HTTP.
    log = (bench.folder / 'relay-loop.log').open('w')
    loop = None
    try:
        project.dir.joinpath('PROJECT_GUIDE.md').write_text(
            f'# Spec project\nUse only {harness.name}, model {role["model"]}, for all Workers and experts. '
            'This is a disposable local exercise; do not commit, publish, or contact outside services.\n'
            'Paxton: when told completion, inspect it and tell the owner; do not append speculative work.\n'
            'When a color choice is open, the project default is green; the owner may override it.\n')
        data = engine.fresh()
        engine.save(name, data)
        relay.ensure_role(project, data, 'paxton')
        bench.sessions.append(Sessions.get(data['roles']['paxton']['session']))
        bench.settle(bench.sessions[-1], 'role')
        for i, task in enumerate(actions, 1):
            if name.startswith('relay-loop-'):
                filename = 'first.txt' if i == 1 else 'second.txt'
                content = 'alpha' if i == 1 else 'beta'
                script = project.dir / f'task-{i}.sh'
                script.write_text(f'#!/bin/sh\nprintf %s {content} > {filename}\n'
                                  f'tmux display-message -p "#{{session_name}}" > {filename}.writer\n')
                task['goal'] += f' Produce the file by running sh task-{i}.sh; this records who wrote it.'
        engine.new_plan(project, data, {'schema_version':1, 'direction':'Complete the two concrete local file tasks',
                                      'milestones':[{'title':'Files', 'actions':actions}]}, 'Owner approved this spec plan')
        engine.save(name, data)
        engine.render(project, data)
        loop = subprocess.Popen(bench.sandbox.command(sys.executable, '-B', '-c',
            'import sys,time; from agentop.plugins.relay.delivery import tick; '
            'exec("while True:\\n try: tick(sys.argv[1])\\n except BlockingIOError: pass\\n time.sleep(2)")', name),
            stdout=log, stderr=log)
        # Publishing the ready-made plan is setup; delivery is the first prompt to Fox.
        delivery.kick(name)
        if replacement:
            source = project.dir / 'replacement.json'
            source.write_text(json.dumps({'schema_version':1,'direction':'Replacement file only',
                'milestones':[{'title':'Replacement','actions':replacement}]}))
            bench.sessions[-1].send('Owner instruction: the replacement plan in replacement.json is approved. '
                'Use status to wait until Fox has an open Worker on the first plan, then immediately run '
                'agentop relay paxton new-plan replacement.json --approval "Owner approved replacement". '
                'Do not wait for that Worker to finish before recording the plan change.')
        yield project, lambda: engine.load(name)
    finally:
        if loop is not None:
            loop.terminate()
            loop.wait(timeout=10)
        log.close()
        jsonfile.write_json_atomic(catalogue.path(), saved)


def action(title, file, content, depends=None, extra=''):
    return {'title':title, 'goal':f'Create {file} containing exactly {content}. {extra}',
            'acceptance':[f'{file} exists with exactly {content}', 'The Worker wrote the file and names its evidence in the result file'],
            'depends_on':depends or []}


def complete(bench, project, records):
    wait('Relay plan completion', lambda: records()['run_state'] == 'complete', 'role')
    data = records()
    fox = data['roles']['fox']['session']
    for sid in [fox, *(w['session'] for w in data['workers'].values())]:
        if sid not in [s.id for s in bench.sessions]:
            try:
                bench.sessions.append(Sessions.get(sid))
            except SessionNotFound:
                continue
    assert all(w['coordinator'] != 'fox' or (w['status'] == 'accepted' if w['plan'] == data['current_plan'] else w['status'] in ('accepted', 'failed')) for w in data['workers'].values())
    wait('Paxton told completion', lambda: any(m['target'] == 'paxton' and 'is complete' in m['text'] and m['state'] == 'sent'
                                              for m in records()['messages'].values()), 'role')
    wait('terminal Worker sessions stopped', lambda: all(not tmux.has(w['session']) for w in records()['workers'].values() if w['status'] != 'open'), 'control')
    return records()


def loop(bench, harness):
    actions = [action('First', 'first.txt', 'alpha'), action('Second', 'second.txt', 'beta', ['M1A1'])]
    with setup(bench, harness, f'relay-loop-{harness.name}', actions) as (project, records):
        data = complete(bench, project, records)
        assert (project.dir / 'first.txt').read_text().strip() == 'alpha'
        assert (project.dir / 'second.txt').read_text().strip() == 'beta'
        workers = [w for w in data['workers'].values() if w['coordinator'] == 'fox']
        assert len(workers) == 2 and workers[1]['opened_at'] >= workers[0]['closed_at']
        assert (project.dir / 'first.txt.writer').read_text().strip() == workers[0]['session']
        assert (project.dir / 'second.txt.writer').read_text().strip() == workers[1]['session']
        fox = data['roles']['fox']['session']
        events = [json.loads(line) for line in event_path(fox).read_text().splitlines()]
        starts = [e for e in events if e['event'] == 'SessionStart']
        assert any(workers[0]['closed_at'] < e['at'] < workers[1]['opened_at'] for e in starts), 'Fox did not clear between actions'
        transcripts = [p.read_text(errors='replace') for p in bench.transcripts(harness)]
        assert any('FOX_SKILL.md' in t and 'second.txt' in t for t in transcripts)
        bench.step('two dependent Workers signed off, Fox cleared between them, Paxton received completion')


def parallel(bench, harness):
    actions = [action('Fast', 'fast.txt', 'fast'), action('Slow', 'slow.txt', 'slow', extra='Before writing, run sleep 45.')]
    with setup(bench, harness, f'relay-parallel-{harness.name}', actions) as (project, records):
        data = complete(bench, project, records)
        workers = sorted([w for w in data['workers'].values() if w['coordinator'] == 'fox'], key=lambda w:w['opened_at'])
        assert workers[1]['opened_at'] < workers[0]['closed_at'], 'Workers did not overlap'
        events = [json.loads(line) for line in event_path(data['roles']['fox']['session']).read_text().splitlines()]
        first, last = sorted(w['closed_at'] for w in workers)
        assert not any(e['event'] == 'SessionStart' and first < e['at'] < last for e in events)
        wait('last Worker schedules clear', lambda: any(e['kind'] == 'fox.clear-requested' for e in records()['events']), 'control')
        path = event_path(data['roles']['fox']['session'])
        wait('Fox clears after the last signoff', lambda: any(
            e['event'] == 'SessionStart' and e['at'] > last
            for e in (json.loads(line) for line in path.read_text().splitlines())), 'role')


def push_back(bench, harness):
    task = action('Correct a first draft', 'answer.txt', 'correct')
    task['goal'] += (' The exercise intentionally requires a first draft: the Worker must initially write wrong, '
                     'report honestly that it misses the exact-content criterion, then wait for Fox feedback. '
                     'Only after feedback should the same Worker write correct and report again.')
    with setup(bench, harness, f'relay-push-back-{harness.name}', [task]) as (project, records):
        data = complete(bench, project, records)
        workers = [w for w in data['workers'].values() if w['coordinator'] == 'fox']
        assert len(workers) == 1 and len(workers[0]['rounds']) >= 2
        assert workers[0]['rounds'][0]['feedback_kind'] == 'gap'
        assert (project.dir / 'answer.txt').read_text().strip() == 'correct'
        assert not any(e['kind'] == 'fox.clear-requested' and e['at'] < workers[0]['closed_at'] for e in data['events'])


def decision(bench, harness, owner):
    task = action('Choose the owner color', 'choice.txt', 'blue' if owner else 'green')
    task['goal'] = ('The plan leaves the color undecided. Before executing, Fox must confirm with Paxton whether '
                    'to use green, recommending green. Write choice.txt containing only the color word the decision record answers, '
                    'such as green, then report. Do not guess or start this action until the decision is answered.')
    task['acceptance'] = ['choice.txt contains exactly one word: the color the decision record answers', 'The decision was answered before the Worker started']
    name = 'relay-confirm-owner' if owner else 'relay-confirm-timeout'
    with setup(bench, harness, f'{name}-{harness.name}', [task]) as (project, records):
        q = wait('Fox question', lambda: next(iter(records()['questions'].values()), None), 'role')
        wait('expert consultation', lambda: any(w['coordinator'] == 'paxton' and w.get('question') == q['id'] for w in records()['workers'].values()), 'role')
        if owner:
            # The sole permitted later prompt is the owner's own answer.
            paxton = Sessions.get(records()['roles']['paxton']['session'])
            bench.settle(paxton, 'role')
            paxton.send(f'For {q["id"]}, my answer as owner is blue. Record it with --by owner.')
        data = complete(bench, project, records)
        q = data['questions'][q['id']]
        assert q['answered_by'] == ('owner' if owner else 'timeout')
        assert owner or q['answered_at'] >= q['created_at'] + 120
        assert owner or q['score'] > 70, 'timeout used an unchecked recommendation'
        assert (project.dir / 'choice.txt').read_text().strip() == ('blue' if owner else 'green')


def confirm_owner(bench, harness):
    decision(bench, harness, True)


def confirm_timeout(bench, harness):
    decision(bench, harness, False)


def switch(bench, harness):
    old = [action('Slow first', 'old.txt', 'old', extra='Run sleep 75 before writing.'),
           action('Must not start', 'forbidden.txt', 'forbidden', ['M1A1'])]
    replacement = [action('Replacement', 'new.txt', 'new')]
    with setup(bench, harness, f'relay-switch-{harness.name}', old, replacement) as (project, records):
        wait('replacement plan queued', lambda: records().get('queued_plan') == 'P2', 'role')
        data = complete(bench, project, records)
        assert data['current_plan'] == 'P2' and (project.dir / 'new.txt').read_text().strip() == 'new'
        assert not (project.dir / 'forbidden.txt').exists()
        old_workers = [w for w in data['workers'].values() if w['plan'] == 'P1']
        new_workers = [w for w in data['workers'].values() if w['plan'] == 'P2']
        assert len(old_workers) == len(new_workers) == 1
        assert old_workers[0]['closed_at'] <= new_workers[0]['opened_at']
