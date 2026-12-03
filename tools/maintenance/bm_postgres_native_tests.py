"""Run converted historical pytest cases against the private smoke cluster.

The offline suite never collects these files; the mandatory PostgreSQL gate
runs every explicitly listed test and checks that every case actually passed.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

CASES = {
    'pg_voice_sessions_cleanup.py': 3,
    'pg_voice_participant_events.py': 1,
    'pg_barcello_schedule_db.py': 3,
    'pg_moderation_actions_db.py': 7,
    'pg_greetings_backfill_service.py': 1,
    'pg_scheduled_publications.py': 6,
    'pg_campaign_content_scheduler_and_db.py': 4,
    'pg_summary_schedule_dst.py': 6,
    'pg_inactivity_activity_recovery.py': 9,
    'pg_member_flow_events_db.py': 6,
    'pg_aura.py': 4,
    'pg_message_scheduler.py': 8,
    'pg_member_flow_notifications.py': 6,
    'pg_trigger_phrases_global.py': 19,
    'pg_resoconto_channel_summary_regressions.py': 3,
    'pg_database_retention.py': 1,
    'pg_inactive_members_moderation_state.py': 3,
    'pg_automatic_ai_guard.py': 9,
    'pg_postgres_schema_repository.py': 9,
    'pg_postgres_runtime_integration.py': 2,
    'pg_postgres_indexes.py': 1,
    'pg_postgres_functional_contracts.py': 5,
}
DIRECTORY = Path('tests/postgres_native')


class Coverage:
    def __init__(self):
        self.collected = set()
        self.passed = set()
        self.completed = set()
        self.invalid = False

    def pytest_collection_finish(self, session):
        self.collected = {item.nodeid for item in session.items}

    def pytest_runtest_logreport(self, report):
        if report.skipped or report.failed or hasattr(report, 'wasxfail'):
            self.invalid = True
        if report.when == 'call' and report.passed and not hasattr(report, 'wasxfail'):
            self.passed.add(report.nodeid)
        if report.when == 'teardown' and report.passed:
            self.completed.add(report.nodeid)

    def valid(self, expected):
        return (not self.invalid and len(self.collected) == expected
                and self.collected == self.passed == self.completed)


def run_native_tests(dsn):
    from tools.maintenance.bm_postgres_migrate import verify_private_endpoint
    verify_private_endpoint(dsn)
    if {p.name for p in DIRECTORY.glob('pg_*.py')} != set(CASES):
        raise RuntimeError('Native regression file manifest mismatch')
    env = {k: v for k, v in os.environ.items() if k in {
        'PATH', 'HOME', 'LANG', 'LC_ALL', 'PYTHONNOUSERSITE', 'PYTHONDONTWRITEBYTECODE'}}
    env.update(BM_NATIVE_TEST_DSN=dsn, PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',
               PYTHONDONTWRITEBYTECODE='1')
    for name in CASES:
        subprocess.run([sys.executable, '-m', 'tools.maintenance.bm_postgres_native_tests', name],
                       env=env, check=True, timeout=120)
    print(f'PASS: {sum(CASES.values())} converted regression tests on native PostgreSQL ({len(CASES)} files)', flush=True)


def main():
    from tools.maintenance.bm_postgres_migrate import verify_private_endpoint
    if len(sys.argv) != 2 or sys.argv[1] not in CASES:
        raise SystemExit('Only a manifest-listed native test file is allowed')
    name = sys.argv[1]
    verify_private_endpoint(os.environ.get('BM_NATIVE_TEST_DSN', ''))

    def guard(event, args):
        # libpq uses the explicitly verified private Unix socket. Python-level
        # network calls (including accidental provider calls) are prohibited.
        if event in {'socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname',
                     'socket.gethostbyaddr', 'socket.sendto'}:
            raise PermissionError('Network prohibited in native regression tests')
    sys.addaudithook(guard)
    import pytest
    coverage = Coverage()
    result = pytest.main(['-q', '-p', 'no:cacheprovider', str(DIRECTORY / name)], plugins=[coverage])
    if result != 0 or not coverage.valid(CASES[name]):
        raise SystemExit(f'Native regression failed/incomplete: {name}')


if __name__ == '__main__':
    main()
