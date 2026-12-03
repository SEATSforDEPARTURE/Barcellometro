from pathlib import Path
import json
import pytest
from tools.maintenance import bm_postgres_performance as audit


def test_redacts_plan_predicates_and_nested_output():
    raw = [{'Execution Time': 1.2, 'Planning Time': .4, 'Plan': {
        'Node Type': 'Limit', 'Actual Rows': 1, 'Shared Hit Blocks': 4,
        'Output': ['private-text'], 'Plans': [{'Node Type': 'Index Scan', 'Index Name': 'idx_messages_ts',
        'Index Cond': 'private-id', 'Filter': 'private-content', 'Actual Rows': 1}]}}]
    out = audit.plan_metrics(raw)
    assert out['shared_hit_blocks'] == 4 and len(out['nodes']) == 2
    assert 'private' not in json.dumps(out)
    assert audit.plan_metrics(json.dumps(raw)) == out


def test_probe_parameters_and_query_contracts():
    import ast
    tree = ast.parse(Path('app/services/postgres_repository.py').read_text())
    source = "\n".join(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str))
    normalize = lambda s: ' '.join(s.split())
    row = dict(guild_id='g', channel_id='c', author_id='u', user_id='u', ts='2026-12-03T12:00:00+00:00',
               window_minutes=60, window_end_ts='end', period_start='start', period_end='end')
    for name, (_, sql) in audit.PROBES.items():
        assert sql.strip().startswith('SELECT ')
        assert normalize(sql) in normalize(source), name
        assert sql.count('%s') == len(audit.probe_params(name, row, 7))
    assert audit.start_of_window(row['ts'], 7) == '2026-11-26T12:00:00+00:00'


class Cursor:
    def __init__(self, *, readonly=True):
        self.readonly = readonly
        self.query = None
        self.calls = []
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, query, params=None):
        self.query = query
        self.calls.append((query, params))
        if 'FROM events WHERE' in query and query.startswith('EXPLAIN'):
            raise RuntimeError('private-id')
    def fetchone(self):
        if self.query.startswith('SHOW'): return {'transaction_read_only': 'on' if self.readonly else 'off'}
        if self.query == audit.DB_STATS: return {'deadlocks': 0}
        if self.query == audit.SAMPLES['messages']: return {'guild_id':'secret-g','author_id':'secret-u','channel_id':'secret-c','ts':'2026-12-03T12:00:00+00:00'}
        if self.query == audit.SAMPLES['events']: return {'channel_id':'secret-c','ts':'2026-12-03T12:00:00+00:00'}
        if self.query.startswith('EXPLAIN'): return {'QUERY PLAN':[{'Plan':{'Node Type':'Seq Scan','Filter':'secret'}}]}
        return None
    def fetchall(self): return []


class Conn:
    autocommit = True
    def __init__(self, readonly=True): self.cur = Cursor(readonly=readonly)
    def cursor(self): return self.cur


@pytest.mark.parametrize('analyze',[True,False])
def test_collect_is_redacted_and_continues_after_probe_error(analyze):
    conn = Conn()
    report = audit.collect(conn, analyze=analyze)
    assert len(report['probes']) == len(audit.PROBES)
    assert report['probes']['events_channel_window']['error_type'] == 'RuntimeError'
    assert report['probes']['barcello_history']['skipped']
    assert 'secret' not in json.dumps(report) and 'private-id' not in json.dumps(report)
    assert all(('ANALYZE' in q) == analyze for q,p in conn.cur.calls if q.startswith('EXPLAIN'))


def test_refuses_write_session_and_invalid_window():
    conn = Conn(readonly=False)
    with pytest.raises(RuntimeError, match='read-only'):
        audit.collect(conn)
    assert len(conn.cur.calls) == 1
    with pytest.raises(ValueError):
        audit.collect(Conn(), days=31)
    conn.autocommit = False
    with pytest.raises(ValueError):
        audit.collect(conn)
