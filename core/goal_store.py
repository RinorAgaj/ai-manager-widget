"""Version-checked goal access. Never reads credentials or creates Codex schemas."""
from contextlib import closing
from pathlib import Path
import sqlite3

GOAL_COLUMNS = ('thread_id', 'goal_id', 'objective', 'status', 'token_budget',
                'tokens_used', 'time_used_seconds', 'created_at_ms', 'updated_at_ms')
STATUSES = {'active', 'paused', 'blocked', 'usage_limited', 'budget_limited', 'complete'}


def connect(path, writable=False):
    path = Path(path)
    if not path.is_file():
        raise ValueError('Goal database is missing; initialize it through Codex first.')
    db = sqlite3.connect(path.resolve().as_uri() + ('?mode=rw' if writable else '?mode=ro'),
                         uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    if not writable:
        db.execute('PRAGMA query_only=ON')
    return db


def validate(db):
    info = list(db.execute('PRAGMA table_info(thread_goals)'))
    cols = tuple(row[1] for row in info)
    defer = tuple(row[1] for row in db.execute('PRAGMA table_info(thread_goal_continuation_deferrals)'))
    if cols != GOAL_COLUMNS or defer != ('thread_id',) or not info or info[0][5] != 1:
        raise ValueError('Unsupported goal schema; no migration or transfer was attempted.')


def read_goal(db, thread_id):
    validate(db)
    row = db.execute('SELECT ' + ','.join(GOAL_COLUMNS) +
                     ' FROM thread_goals WHERE thread_id=?', (thread_id,)).fetchone()
    return dict(row) if row else None


def read_state(db, thread_id):
    goal = read_goal(db, thread_id)
    deferred = bool(db.execute('SELECT 1 FROM thread_goal_continuation_deferrals WHERE thread_id=?',
                               (thread_id,)).fetchone())
    if deferred and not goal:
        raise ValueError('Orphan goal deferral; transfer refused.')
    return goal, deferred


def inspect_goal(home, thread_id):
    path = Path(home) / 'goals_1.sqlite'
    if not path.exists():
        return None, False
    with closing(connect(path)) as db:
        return read_state(db, thread_id)


def snapshot(path, destination):
    """SQLite backup includes committed WAL pages; never raw-copy the DB."""
    destination = Path(destination)
    if destination.exists():
        raise ValueError('Backup destination already exists.')
    with closing(connect(path)) as source, closing(sqlite3.connect(destination)) as target:
        source.backup(target)
        if target.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('Goal backup verification failed.')


def put_state(db, thread_id, goal, deferred, replace=False):
    validate(db)
    current, current_deferred = read_state(db, thread_id)
    if (current, current_deferred) == (goal, deferred):
        return False
    if current and not replace:
        raise ValueError('Destination goal differs; explicit replacement is required.')
    if goal:
        if goal['thread_id'] != thread_id or goal['status'] not in STATUSES:
            raise ValueError('Invalid goal state.')
        collision = db.execute('SELECT 1 FROM thread_goals WHERE goal_id=? AND thread_id<>?',
                               (goal['goal_id'], thread_id)).fetchone()
        if collision:
            raise ValueError('Goal ID belongs to another destination thread; copy refused.')
    db.execute('DELETE FROM thread_goal_continuation_deferrals WHERE thread_id=?', (thread_id,))
    if current:
        db.execute('DELETE FROM thread_goals WHERE thread_id=?', (thread_id,))
    if goal:
        db.execute('INSERT INTO thread_goals (' + ','.join(GOAL_COLUMNS) + ') VALUES (' +
                   ','.join('?' for _ in GOAL_COLUMNS) + ')', tuple(goal[c] for c in GOAL_COLUMNS))
        if deferred:
            db.execute('INSERT INTO thread_goal_continuation_deferrals(thread_id) VALUES (?)', (thread_id,))
    if read_state(db, thread_id) != (goal, deferred):
        raise ValueError('Goal verification failed.')
    return True
