# PostgreSQL migration — BM-0010 (foundation)

## State and limits

The production Discord bot continues using the existing SQLite `DatabaseService`.
No tables, data, PostgreSQL roles, databases, server settings, or credentials are
created or modified by this patch. The PostgreSQL transport is deliberately not
registered with the bot: all native repository queries/schema, deploy backups,
real integration tests and data migration must be completed before cutover.
`BM_DB_BACKEND=postgresql` in the bot configuration is rejected during startup;
there is no automatic fallback to SQLite. Do not set it in production yet.

## Configuration reserved for PostgreSQL tools

`DatabaseConfig.from_env()` reads these variables. These are preparation defaults,
not changes to PostgreSQL server-wide parameters.

| Variable | Default |
| --- | --- |
| `BM_DB_BACKEND` | `sqlite` |
| `DB_PATH` | `bot.sqlite` (unchanged) |
| `BM_POSTGRES_DSN` | empty; required for explicit PostgreSQL tools |
| `BM_POSTGRES_POOL_MIN` | 1 |
| `BM_POSTGRES_POOL_MAX` | 3 MAIN, 2 per worker |
| `BM_POSTGRES_CONNECT_TIMEOUT` | 10 seconds |
| `BM_POSTGRES_POOL_TIMEOUT` | 15 seconds |
| `BM_POSTGRES_STATEMENT_TIMEOUT_MS` | 30000 |
| `BM_POSTGRES_LOCK_TIMEOUT_MS` | 5000 |

Pool bounds are per process; the proposed aggregate maximum of seven is achieved
by leaving these defaults in all three instances. The DSN is omitted from the
configuration repr. Do not put credentials in Git, ZIP patches or shared logs.

Optional dependencies, to be installed in the existing venv before a future
PostgreSQL integration rehearsal (not necessary for this deploy):

```sh
.venv/bin/python -m pip install -r tools/maintenance/requirements_postgres.txt
```

The native PostgreSQL transport uses Psycopg 3 async connections, parameterized
`%s` queries, dictionary rows, explicit transaction context managers and UTC
session timestamps. Statements outside transactions use autocommit. The executor
returned from `transaction()` must be used for all statements in that transaction;
never call outer pool methods from inside the transaction. Only serialization and
deadlock errors are classified as potentially retryable; no automatic write retries
or retries of individual statements inside an aborted transaction are performed.
The runtime statement timeout is an initial choice; bulk COPY/import needs a
separate appropriately configured maintenance connection. Real PostgreSQL driver
and server behavior are not validated by the mock-based unit tests in BM-0010.

## Source inventory (metadata only)

```sh
cd ~/Barcellometro2
umask 077
.venv/bin/python tools/maintenance/bm_sqlite_inventory.py bot.sqlite > /tmp/bm-sqlite-schema.json
```

The inventory opens the existing database read-only, enables query-only mode,
and takes a consistent metadata snapshot. It includes table DDL, column metadata,
foreign keys, indexes, views, triggers, autoincrement sequence high-water marks
and page metadata. It does not read application table rows. Inspect DDL before
sharing (DDL may contain literal defaults). The live source has 67 application
tables versus 66 initialized by current code; preserve `activity_monitoring_config`
as a legacy table, including its data, rather than silently dropping it.

## Next stages

1. Convert native schema and repository queries; compare schema and semantics,
   including unique constraints, legacy data, timestamps and autoincrement IDs.
2. Add real PostgreSQL integration tests on an isolated database, atomic counters,
   scheduler claims, concurrency tests and deploy backup/restore support.
3. Implement a read-only source audit and COPY-based migration with exhaustive
   verification and sequence alignment. Rehearse on a consistent SQLite backup.
4. Stop all three BM instances, perform final backup and verified import, switch
   all instances together. Keep the original SQLite. After new PostgreSQL writes,
   automatic fallback to the old SQLite would lose data and is prohibited.

Production baseline: PostgreSQL 14/main, port 5432, existing `overlay_manager`
database 63 GB, 100 max connections, shared_buffers 128 MB, work_mem 4 MB; source
SQLite 1.902 GiB, WAL. Use separate database and least-privilege credentials;
no modification of the Overlay Manager database or cluster-wide settings.

## BM-0011 — Frozen schema and native repository, part 1

The new `app/services/postgres_schema_v1.py` defines native PostgreSQL 14 DDL
for all **67** application tables in the production inventory: 548 columns,
23 explicit indexes, 11 BIGINT identity columns. The legacy table
`activity_monitoring_config` is included. No production rows or sequence values
are bundled. Foreign-key dependencies are created in order. The initializer
is transactional, rejects a nonempty public schema and checks the actual
connection database against an explicit Barcellometro-only target name.
It is not invoked during deploy or bot startup.

Data type decisions for the first cutover candidate:

- TEXT remains TEXT, including Discord identifiers, timestamp strings, dates,
  local clock strings, and serialized JSON. `COLLATE "C"` preserves binary
  text ordering. UTC `CURRENT_TIMESTAMP` text defaults are rendered explicitly
  in the original SQLite format. This revises the earlier proposal to convert
  every timestamp immediately to TIMESTAMPTZ: raw string preservation avoids
  changing historic identifiers/JSON/date keys and existing Python contracts.
  Native timestamp comparisons are introduced explicitly where needed;
  malformed times must be audited before activation. A later typed-column
  migration can normalize validated time series and add indexes.
- INTEGER becomes BIGINT, including integer flags and identity references.
  Identity is GENERATED BY DEFAULT, allowing the future COPY tool to preserve
  all old IDs. Sequence high-water marks must be imported from the final source
  snapshot, not inferred solely from MAX(id).
- SQLite allows NULL in 26 tables' declared primary keys. Their keys become
  equivalent ordinary UNIQUE constraints in PostgreSQL 14. This preserves
  NULL-containing records and their existing uniqueness semantics, including
  multiple guild-wide AURA results. No NULL is replaced by a sentinel, and no
  duplicates are removed. A later explicit data audit may tighten constraints
  after deciding how to handle existing rows. The remaining primary keys,
  CHECK constraints, foreign keys and partial unique voice-session index are
  retained. There are no views or triggers in the provided inventory.
- Production data must still be inspected for SQLite's dynamic-type anomalies,
  invalid dates, embedded NULs in TEXT, and FK violations before COPY.

`app/services/postgres_repository.py` is a separate, native repository with
139 methods from DatabaseService (including the time-validation helper), plus
2 native publication methods. It covers settings, permissions/usage counters,
message/event ingestion, part of voice session management, all five scheduled
publication tables, campaigns, daily report settings, AURA result persistence,
and inactivity history/checkpoints. It uses explicit `%s` parameters, `RETURNING
id`, atomic counter increments, native transactions for paired deletes and
checkpoint pruning, and PostgreSQL-specific `ctid` only within a single
retention statement. The new publication CAS checks both the due slot and the
configuration update timestamp; missed slots are selected using TIMESTAMPTZ
casts. It does not update `last_sent_at` for skipped publications.

This is transitional parallel code, not a runtime SQLite-to-PostgreSQL SQL
translator. Runtime wiring is deliberately absent. The remaining repository
methods and external raw SQL callers (moderation, full AURA and Barcello,
search/report queries, QNA, voice cleanup/error handling, trigger logic) must
be converted/reviewed. The existing scheduler still uses SQLite and does not
call the new CAS yet. The future PG path must be tested with actual concurrent
connections and must not start until migration, backup, integration tests and
cutover are complete. No new indexes beyond the source inventory are added in
this patch; performance indexes require real plans/data measurements.

Offline verification: structural contract tests compare the native DDL mapped
back to SQLite-compatible types to the current initialized SQLite schema, and
exercise shared DML semantics on an in-memory SQLite fixture. Separate tests
verify native SQL generation and schema-transaction control with fakes. This
is not a PostgreSQL parser or a live PostgreSQL test. The delivered DDL and all
native methods remain candidates until real integration tests run. The existing
SQLite service and activation guard are unchanged.

## BM-0011a — Native repository, part 2

All 332 domain methods of the original 355-method DatabaseService are now
implemented directly in PostgresRepository, with signature parity checked by
an offline test. The 23 excluded methods are SQLite-specific initialization,
schema migration, transport and lifecycle methods. PostgreSQL uses its own
transport and frozen schema initializer. No production service is switched.

The 193 additional domain methods cover moderation and member flow, Barcello,
AURA ledger and missions, QNA, trigger rules, reporting, cache, voice cleanup,
search and remaining configuration operations. Explicit native SQL replaces
SQLite date functions, INSERT OR IGNORE, connection-level changes() and JSON
extraction. Keep nullable keys and string timestamps as in schema v1. The
feedback and nearest-message queries cast timestamps to timestamptz, so source
value auditing is mandatory before real execution against migrated data.
PostgreSQL's NULL ordering and numeric SUM(bigint) result are handled where
needed to preserve existing contracts. Multi-statement ban/grace cleanup is
transactional. Config updates for AURA, inactivity and users' DMs update only
requested fields; AURA exclude_bots=0 and inactivity check_interval_minutes
are now honored in the native repository. QNA expiry deletion is conditional
on the observed expiry, and voice cleanup locks open rows before parsing legacy
metadata, skipping malformed JSON without failing the entire cleanup.

Fifteen additional native endpoints prepare the remaining external SQL calls:

| Current callers | Native methods |
| --- | --- |
| author/footer/embed_images/discord_adapter | list_settings_by_prefix, delete_setting |
| voice_ingest | count_open_voice_sessions, close_open_voice_sessions |
| commands_modular/admin | get_channel_enabled_value |
| qna_sessions_repo | delete_expired_qna_followups, upsert_qna_followup, fetch_qna_followup |
| triggers_service | count_nonbot_channel_messages, recent_barcello_activity, fetch_trigger_target_messages |
| greetings_backfill_service | count_canonical_member_flow, list_moderation_backfill_rows, list_member_join_leave_events, list_temp_ban_backfill_rows, list_inactivity_backfill_rows |
| scheduled_publications | publication_candidates, compare_and_swap_publication, record_summary_publication_sent |

These methods are not yet wired to callers. Next integrate the runtime via a
backend-neutral service interface, migrate external raw SQL calls and handle
SQLite-specific exception handling in voice/QNA/triggers. The status service
needs a redacted PostgreSQL status instead of db_path, and startup must verify
schema/migration readiness. Keep require_live_sqlite until real integration,
backup/restore, source audit and cutover checks are in place. Do not mix backend
instances, change .env or enable PostgreSQL at this stage. No runtime SQL
translator is introduced. No production rows are transferred.

Offline verification: native contract and Core tests plus selected SQLite
regressions. Native tests use SQLite only as a test-only executor for shared SQL
semantics and mock PostgreSQL-specific operations. A real PostgreSQL 14 server,
Psycopg 3, and concurrent transactions are not exercised by these checks; full
PostgreSQL integration is still a mandatory release gate. The source schema
remains unchanged at 67 tables. Real query plans, date normalization, FK/data
quality checks, migration verification and backups remain separate work.

## BM-0011b — Runtime routing and isolated PostgreSQL smoke

The production gate remains **closed**. `create_live_repository` enforces
`require_live_sqlite` even if `create_bot` is invoked programmatically.
`initialize_runtime_database` preserves SQLite initialization and rejects a
PostgreSQL runtime. `create_repository` is available for explicitly configured
standalone test/migration tools. `verify_postgres_schema` performs a read-only
name/version/table-presence check, not a cutover authorization. A versioned
migration marker, actual data verification, and startup readiness checks must
be added before the final gate is opened.

The native PostgreSQL paths are connected in the scheduler, QNA follow-up and
member lookup, AURA archetype, Barcello trigger activity/target queries,
greetings backfill, voice ingest, channel status and settings/template lookups.
SQLite and test-double paths remain unchanged in the transitional branches;
there is no general SQL translator or failover to SQLite on a PostgreSQL
error. Lock conflicts are classified by SQLSTATE on the PostgreSQL path.
Voice startup reconciles only the known PostgreSQL uniqueness violations;
unrelated integrity/connection errors are not hidden. Diagnostics report the
backend without exposing a DSN. PostgreSQL sessions use the explicit public
schema search path. The current production SQLite schema and data are untouched.

### Run the real smoke test separately after the regular deploy

The following commands are run as the normal project user from the project
root. They install the optional Psycopg dependencies in the existing venv and
run a **new disposable cluster**, not the installed production cluster:

```bash
cd ~/Barcellometro2
.venv/bin/python -m pip install -r tools/maintenance/requirements_postgres.txt
.venv/bin/python -m tools.maintenance.bm_postgres_smoke
```

The smoke tool uses the existing PostgreSQL 14 server binaries
(`/usr/lib/postgresql/14/bin`, overridable via `--bin-dir`). It rejects root,
checks available RAM (1536 MiB) and disk (1 GiB), creates a private directory
under `/tmp`, and uses a private Unix socket only (no TCP listener). No
production DSN or PG environment variables are used. It neither invokes sudo
or systemd nor starts Discord/AI. It does not import the source `bot.sqlite` or
contact `overlay_manager`. Its cluster has a 32 MiB shared buffer allocation,
2 MiB work_mem, and at most 12 connections; these settings do not affect the
existing cluster. All synthetic data and the cluster are removed on confirmed
shutdown. If cleanup cannot be confirmed, the tool reports the private path
and returns an error instead of deleting a potentially running server's files.

The smoke exercises all 67 DDL tables, transaction rollback, cross-pool atomic
counters, message ingestion/inactivity deduplication, trigger/AURA queries,
QNA persistence and expiry, moderation/member flow/status, concurrent voice
session uniqueness, and all five scheduled publication families including
stale-slot skipping and concurrent claims. It is an initial real integration
check, not exhaustive coverage of the 332 domain methods or a data migration.
The ordinary deploy pytest remains offline; no test in it opens a PostgreSQL
connection or starts a cluster. The next stages must implement full integration
coverage, versioned schema lifecycle, backups/restore, source-data auditing,
verified COPY migration and a coordinated cutover for all three instances.
