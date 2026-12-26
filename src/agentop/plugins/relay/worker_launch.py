"""A Worker's launch: every change of its state, and of the record fields which go with it.

Pure over the record: the caller holds the state lock, saves, and tells people. Nothing else writes these fields.
"""

# `error` and `stopped` here are a Worker's; messages, scripts and roles have fields of the same names.
FIELDS = ('launch', 'launch_claim', 'launch_identity', 'launch_failure', 'launch_adopted', 'launch_attempts',
          'launch_seconds', 'process_mark', 'writer_hold', 'replacement', 'error', 'stopped', 'stop_error')


def _move(w, state):
    """Any source state is taken: refusing one would break the pass which meets a damaged record."""
    if state != 'starting':
        w.pop('launch_claim', None)
    w['launch'] = state


def initial(*, replacement=False):
    """The fields of a new Worker's record."""
    return {'launch': 'replacement-pending' if replacement else 'queued'}


def await_end(w, old, prompt, now):
    """`w` takes the place of the Worker `old`, and waits until that one is confirmed stopped."""
    w['replacement'] = {'state': 'pending', 'of': old, 'requested_at': now, 'prompt': prompt}


def queue_replacement(w, now):
    w['replacement'].update(state='launched', launched_at=now)
    _move(w, 'queued')


def claim(w, starter):
    """One starter takes the launch. What an earlier launch left goes, but not its identity."""
    for key in ('error', 'launch_failure', 'writer_hold', 'process_mark'):
        w.pop(key, None)
    _move(w, 'starting')
    w['launch_claim'] = starter


def requeue(w):
    """The claimed launch started nothing and is wanted still."""
    _move(w, 'queued')


def withdraw(w):
    _move(w, 'withdrawn')


def hold(w, code, text, now):
    """Note why a queued launch waits. Returns whether that reason is new."""
    held = w.get('writer_hold')
    new = not held or held['code'] != code
    if new:
        held = w['writer_hold'] = {'code': code, 'since': now, 'told': False}
    held.update(text=text, at=now)
    return new


def hold_told(w):
    w['writer_hold']['told'] = True


def start(w, pid, started_at, *, mark=None, conversation=None, seconds=None):
    """The agent runs as this process. An earlier failure stays: only `claim`, `adopt` and `retry` take it away."""
    if mark:
        w['process_mark'] = mark
    w['launch_identity'] = {'pid': pid, 'started_at': started_at}
    if conversation:
        w['conversation'] = conversation
    if seconds:
        w['launch_seconds'] = seconds
    _move(w, 'started')


def adopt(w, pid, started_at, now):
    """The tool of an uncertain launch appeared after all."""
    failure = w.pop('launch_failure', None)
    w.pop('error', None)
    start(w, pid, started_at)
    w['launch_adopted'] = {'at': now, 'failure': failure}


def note_mark(w, mark):
    w['process_mark'] = mark


def fail(w, failure):
    """Failed when it is confirmed that nothing of it runs or can start, else uncertain."""
    _move(w, 'failed' if failure.get('confirmed') else 'uncertain')
    w.update(error=failure['message'], launch_failure=failure)


def retry(w, previous, now):
    """Launch the same attempt again; one which replaces another waits for that one's end again."""
    w.setdefault('launch_attempts', []).append({'at': now, 'launch': previous, 'failure': w.pop('launch_failure', None)})
    w.pop('error', None)
    w['stopped'] = False
    if w.get('replaces'):
        w['replacement'].update(state='pending')
        _move(w, 'replacement-pending')
    else:
        _move(w, 'queued')


def stop(w, by):
    """Stopped on purpose, by 'operator' or 'budget': confirmed, or never started."""
    w['stopped'] = True
    _move(w, f'{by}-stopped')


def end(w, *, clear_error=False):
    """Nothing of a closed attempt runs. Its launch state stays, as it says how far it came."""
    w['stopped'] = True
    if clear_error:
        w.pop('stop_error', None)


def stop_failed(w, error):
    w['stop_error'] = error
