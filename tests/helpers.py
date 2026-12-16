import json
from pathlib import Path
import sqlite3
from core.goal_store import GOAL_COLUMNS

SID = '11111111-2222-3333-4444-555555555555'
OTHER = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'


def make_db(home):
    path = Path(home) / 'goals_1.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE thread_goals (
          thread_id TEXT PRIMARY KEY NOT NULL, goal_id TEXT NOT NULL,
          objective TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN
          ('active','paused','blocked','usage_limited','budget_limited','complete')),
          token_budget INTEGER, tokens_used INTEGER NOT NULL DEFAULT 0,
          time_used_seconds INTEGER NOT NULL DEFAULT 0,
          created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL);
        CREATE TABLE thread_goal_continuation_deferrals (
          thread_id TEXT PRIMARY KEY NOT NULL REFERENCES thread_goals(thread_id) ON DELETE CASCADE);
        """)
    return path


def add_goal(home, status='usage_limited', budget=None, sid=SID, goal_id='fixture-goal', deferred=False):
    goal = dict(zip(GOAL_COLUMNS, (sid, goal_id, 'Synthetic task', status, budget, 12345, 67,
                                  1788000000000, 1788000010000)))
    with sqlite3.connect(Path(home) / 'goals_1.sqlite') as db:
        db.execute('INSERT INTO thread_goals VALUES (?,?,?,?,?,?,?,?,?)', tuple(goal.values()))
        if deferred:
            db.execute('INSERT INTO thread_goal_continuation_deferrals VALUES (?)', (sid,))
    return goal


def transcript(home, sid=SID, messages=1):
    path = Path(home) / 'sessions/2026/09/01' / f'rollout-2026-09-01T12-00-00-{sid}.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{'timestamp': '2026-09-01T12:00:00Z', 'ordinal': 0, 'type': 'session_meta',
             'payload': {'id': sid, 'timestamp': '2026-09-01T12:00:00Z', 'cwd': 'C:/fixture/project', 'source': 'cli'}}]
    for i in range(messages):
        rows.append({'timestamp': f'2026-09-01T12:{i+1:02d}:00Z', 'ordinal': i+1,
                     'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Synthetic conversation'}})
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    return path
