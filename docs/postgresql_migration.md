# PostgreSQL migration — historical rollout and current operation

**Current state (BM-0024):** PostgreSQL is the only supported runtime and deploy
backend. `BM_DB_BACKEND` defaults to `postgresql`; `BM_POSTGRES_DSN` is required.
Use the private DSN matching the active cutover state and receipt in each instance
file. The ordinary deploy requires the active cutover marker, a valid common
PostgreSQL target, and always runs the native PostgreSQL test gate. FULL requires
a PostgreSQL dump; no SQLite-only FULL can satisfy it. Existing historical SQLite
files remain recoverable and may be included in FULL using a consistent archival
copy. No data is deleted. Explicit legacy recovery tools retain source detection;
never revert to SQLite after PostgreSQL writes. `DB_PATH` is only a historical
migration input. The old repository, aiosqlite dependency, and SQLite functional
test adapters are removed. Native regression tests use the isolated PostgreSQL
cluster. Earlier sections below are historical patch notes, **not current setup
instructions**. For an interrupted pre-activation cutover on an older deployment,
use the corresponding historical release, not the current runtime.

## BM-0010 (foundation)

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

## BM-0012 — Backup FULL and real PostgreSQL release gate

The live SQLite gate is unchanged. No production PostgreSQL database is
created and no credentials are required for this stage. PostgreSQL 14 smoke
from BM-0011b passed on the VPS; the extended smoke now also creates a custom
format dump and restores it into a second empty database in the same private
cluster. It compares all 67 tables (including every synthetic row, duplicates
and nullable keys), column types/defaults, constraint and index definitions,
and the last_value/is_called state of all 11 identity sequences. The test
includes an identity high-water mark beyond the highest surviving id. The
private cluster is removed only after confirmed shutdown.

To validate the candidate BEFORE merge/push, after uploading the ZIP:

```bash
cd ~/Barcellometro2
FOLLOW_LOGS=0 BM_POSTGRES_TEST_GATE=1 ./deploy.sh --start
```

The flag is optional while all three instances use SQLite; once PostgreSQL
is configured, this gate is mandatory even with the flag unset or 0. The
candidate subprocess receives a minimal environment, private HOME and no
production tokens or DSN. The regular pytest batches remain network-isolated.
The real gate is outside pytest and runs before the candidate is published.
A failure blocks publication and invokes the usual rollback/failed-patch
archive. No automatic dependency installation. PostgreSQL utilities and the
Psycopg dependencies must be available (already installed on the VPS).
The extended smoke requires 1536 MiB available RAM and 5 GiB free disk in
/tmp (including the normal deploy disk reserve).

It can also be rerun independently:

```bash
.venv/bin/python -m tools.maintenance.bm_postgres_smoke
```

### FULL snapshot once PostgreSQL is activated in a future release

All instance files must agree on BM_DB_BACKEND and the local DSN. The systemd
instance file overrides .env, as in the existing configuration. The deploy
accepts only a canonical URI of the form
`postgresql://barcellometro_app:PERCENT_ENCODED_PASSWORD@127.0.0.1:5432/barcellometro`.
No alternate host, database, role, libpq service or query options; the password
must be URI-encoded and local TCP authentication must work without TLS. This
is a deliberately narrow backup contract for the planned VPS cutover, not a
configuration instruction for the current release. Conflicting deploy-shell
settings or instance destinations fail closed. The actual systemd environment
will need to be verified during cutover. No global cluster changes.

The existing FULL ZIP includes `_restore/postgresql/barcellometro.dump`
(custom pg_dump format) and `_restore/manifest.json` identifies the backend,
archive path, size and SHA-256. The dump is logically consistent, checks the
connected database and role before proceeding, uses a private temporary
pgpass, never passes passwords on the command line, and verifies the archive
TOC. Raw PostgreSQL utility error output is suppressed in the deploy log.
The complete ZIP is CRC-checked before atomically replacing the previous
FULL. A failed dump/ZIP leaves the previous FULL intact. The optional old
SQLite source remains included if it is still in the project; the active
PostgreSQL backup never depends on it. No PostgreSQL dump or pgpass is allowed
in CODE or patch ZIPs. FULL is private; never send it in chat or commit it.

SQLite FULL reuse remains seven days. PostgreSQL FULL reuse is at most 24
hours and requires matching backend and manifest/archive metadata; the
existing SQLite FULL will never be mistaken for a PostgreSQL backup.
The cache check is not a full CRC/digest re-read on every deployment.
A forced FULL works without restarting the services:

```bash
./deploy.sh --snapshot full
```

This produces one current FULL, not a retained daily history. An automatic
backup timer, separate retention/off-host backup and production restore
procedure are still to be configured during cutover. Before schema changes
or cutover, take a fresh independent backup and retain it outside the rotating
FULL path. Never restore over a running production DB; restore first into a
new, isolated database with `pg_restore --single-transaction --exit-on-error
--no-owner --no-acl`, verify it, then use an explicit coordinated recovery
procedure. The synthetic roundtrip does not certify recoverability of actual
production data. Actual source quality audit, version/migration receipt,
verified COPY transfer and the activation gate are still required.

## BM-0013 — Full-data migration rehearsal (no cutover)

The production gate remains SQLite-only. BM-0012's synthetic PostgreSQL 14
backup/restore roundtrip passed on the VPS. This stage rehearses the data
transfer, not activation. Use the normal user (no sudo), outside a live
stream and outside any deploy/backup:

```bash
cd ~/Barcellometro2
.venv/bin/python -m tools.maintenance.bm_postgres_migrate
```

The command acquires the same exclusive lock as the deploy and verifies that
all configured instances use the same SQLite file `bot.sqlite`. It uses the
SQLite Backup API against a read-only source, including committed WAL data,
so the source may remain live. The copy represents a point-in-time snapshot,
not all writes made after its creation. It is not the final cutover backup.
The tool needs at least 1536 MiB available RAM and free temporary space of
6 times the source DB+WAL size plus a 5 GiB reserve. This is a conservative
preflight estimate, not a guarantee of peak space usage; check free space
before running. The work can cause disk and CPU contention with the existing
services. The database is never loaded in full into RAM.

The frozen `bm_sqlite_schema_v1.json` contains only DDL, column and index/FK
metadata from the 67-table production inventory (no sequence values or rows).
It includes `activity_monitoring_config`. Any schema drift blocks the copy.
The tool checks SQLite integrity, foreign keys, storage types, UTF-8/NUL
compatibility and the timestamps used by the native explicit casts (messages,
Barcello feedback, active scheduled publications). Existing textual dates and
JSON are preserved; no automatic repairs, type coercion, truncation or
reformatting. The targeted timestamp audit is not a comprehensive semantic
validation of all date/JSON columns or all application queries.

A fresh socket-only private PostgreSQL 14 cluster (the same mechanism as the
smoke test) is created in `/tmp`. No production DSN or connection to the
existing cluster is accepted. Tables are created in dependency order, loaded
with native COPY and explicit original IDs, then explicit indexes are created.
All writes are in one target transaction. Constraint errors block the rehearsal.
SQLite's high-water sequence values are preserved even when the highest row
has been deleted. Empty unused sequences start at 1. Target column/index
inventory and sequence states are checked. Server-side cursors reread every
row in batches of 1024. The per-table multiset checksum is based on SHA-256
row hashes, count and two modular accumulators, so it is independent of row
order and preserves duplicates and NULL values. It is a cryptographic check,
not a mathematical proof of equality against adversarial collisions.

The command prints only table names, counts, aggregate hashes and sanitized
failure diagnostics. Source and target temporary files are private and removed
on ordinary successful completion or handled failure. If PostgreSQL shutdown
cannot be confirmed the existing private-cluster cleanup reports the directory
and leaves it intact. Never share that directory, the SQLite copy or a FULL
snapshot. Abrupt termination (SIGKILL, power loss) can leave private artifacts;
inspect their ownership and process state before cleanup. The expected final
line is `POSTGRESQL MIGRATION REHEARSAL: PASS | tables=67 rows=... identities=11`.
No Discord/API/AI calls, no scheduler execution, no change to env files or
production databases. A successful rehearsal is NOT a cutover authorization,
and does not write a production migration receipt. BM-0014 must implement the
coordinated final transfer with the services stopped, retain an independent
backup, verify a migration receipt and schema version, and provide production
backup/restore and rollback rules. Do not start PostgreSQL runtime yet.

## BM-0014 — Controlled production cutover

**Do not run prepare until the candidate deploy and its real PostgreSQL gate
have passed.** Deploy with `FOLLOW_LOGS=0 BM_POSTGRES_TEST_GATE=1 ./deploy.sh --start`.
The real gate now includes a synthetic COPY and final read-only verification in
an additional private database, plus receipt preservation during dump/restore.
It does not use either production database.

Provision a fresh dedicated database on the existing PostgreSQL 14 cluster.
As the normal project user, open `sudo -u postgres psql -X -P pager=off -v ON_ERROR_STOP=1 -d postgres`.
Run these commands interactively; choose a strong unique password at the hidden
password prompt. Never paste passwords or production backups into support chats.
Do not drop or reuse existing roles/databases if creation fails.

```sql
CREATE ROLE barcellometro_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
\password barcellometro_app
CREATE DATABASE barcellometro OWNER barcellometro_app TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C';
REVOKE ALL ON DATABASE barcellometro FROM PUBLIC;
\connect barcellometro
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO barcellometro_app;
\q
```

From `~/Barcellometro2`, run as the project user:

```sh
.venv/bin/python -m tools.maintenance.bm_postgres_cutover prepare
```

Enter the same password at the hidden prompt. Only Barcellometro's three
services are stopped, and the legacy service must already be inactive. This
operation uses the deploy lock, checks the empty target, reserves a write lock
on the stopped SQLite source, creates a final consistent copy, runs COPY with
integrity checks and sequence restoration, and writes a migration receipt in
`bm_control` in the same PostgreSQL transaction. It retains an independent
SQLite backup, PostgreSQL dump and original instance files in a private
`BM_snapshots/cutover-<id>/` directory. It updates only the two database settings
in each of the three instance env files. The private root state file fences
both database backends until activation. No Discord login, scheduler execution,
AI requests, or Overlay Manager change is performed by the tool. A failure
leaves the fence and backups in place, rather than automatically restarting.

After `POSTGRESQL CUTOVER PREPARED`, inspect the result. The following command
rechecks backup digests, config files, the source file signature, the committed
receipt, and all 67 tables and 11 sequences again in a read-only transaction:

```sh
.venv/bin/python -m tools.maintenance.bm_postgres_cutover activate
```

Only after `POSTGRESQL CUTOVER ACTIVE`:

```sh
sudo -n systemctl start barcellometro@main.service barcellometro@worker1.service barcellometro@worker2.service
systemctl is-active barcellometro@main.service barcellometro@worker1.service barcellometro@worker2.service
```

Startup now requires the local active state, matching dedicated DSN, expected
PostgreSQL database/role, table inventory and committed receipt. SQLite is
blocked after authorization. Do not remove the state file to force a fallback.
If startup fails, keep all three instances stopped and diagnose PostgreSQL;
new writes may have occurred. Before `activate` only, explicit `abort` restores
the original three env files, removes the fence, and leaves services stopped:

```sh
.venv/bin/python -m tools.maintenance.bm_postgres_cutover abort
```

After a successful pre-activation abort, the operator may explicitly start
SQLite again. Neither abort nor prepare drops or overwrites a nonempty target.
A retry after COPY committed requires inspecting the dedicated database and
provisioning a fresh empty target; never automatically drop data. If activation
has already authorized PostgreSQL, rollback to the old SQLite file requires a
separate reconciliation/migration of new PostgreSQL writes.

After activation and healthy startup, run a new private FULL snapshot:

```sh
FOLLOW_LOGS=0 ./deploy.sh --snapshot full
.venv/bin/python -m tools.maintenance.bm_postgres_cutover daily-backup
```

The latter is an independent online dump with three retained generations in
`BM_snapshots/postgres_daily`. It shares the deploy lock, checks the live
receipt, and prunes older verified generations only after success. No timer is
installed automatically. To automate it, schedule this command daily as the
project user (e.g. cron with absolute working directory and venv), retain output
privately and monitor failures. Do not upload FULL, cutover directories, daily
dumps, the private state file or env files. FULL includes the active state and
instance configuration, while CODE explicitly excludes these private files.

For disaster recovery, restore a verified custom-format dump to an empty,
separately provisioned target with the dedicated owner, retaining the local
active state/config from the matching FULL. Rehearse restore on an isolated
cluster before changing production. Do not restore over a running database.

## BM-0015: functional compatibility gate

The existing PostgreSQL release gate now runs six additional synthetic functional
scenarios (`tools/maintenance/bm_postgres_functional.py`) on the private smoke
cluster. They cover message/QNA retrieval, both Discord mention syntaxes, AURA
aggregates and missions, Barcello history, phrase counters, moderation filters,
campaign configuration, and native voice cleanup/retention. The gate refuses any
server identity other than the disposable smoke database and private Unix socket.
The offline tests exercise five scenarios using the existing test-only SQLite
executor; they do not establish PostgreSQL dialect compatibility. A successful
real gate is required for deployment, and is not a substitute for functional
checks against normal Discord traffic. No production migration is repeated.

### BM-0017 — Automatic AI replay safety

The active PostgreSQL runtime consumes message campaign slots atomically before generation or sending. A failed one-shot after consumption remains disabled and must be explicitly rescheduled; it is not automatically retried after an uncertain send or failed bookkeeping. Preflight skips remain eligible for a later attempt without calling AI. Existing scheduled summary/editorial claims are retained. Automatic climate analyses reserve a durable cache key before the provider call and reuse validated classifications; a failed write retains the attempt marker and prevents re-analysis for 24 hours. Guard records store digests/markers and climate classifications, not raw prompts. The shared automatic provider guard applies only inside scheduled/automatic scopes, limits concurrency and duplicate requests and backs off on repeated provider exceptions. See `PATCH_NOTES/BM-0017.md` for precise limits and failure semantics. Manual requests retain their normal behavior. This is not a permanent per-prompt deduplicator or a monetary spending cap.

### BM-0018 — Read-only performance baseline

Run once on the live dedicated database as the project user, without sudo:

```sh
.venv/bin/python -m tools.maintenance.bm_postgres_performance --analyze > BM_snapshots/Barcellometro-postgres-performance.txt
```

This verifies the active cutover and receipt, then collects database/table/index
statistics and eight representative existing SELECT plans. `--analyze` actually
executes the SELECTs (never returns message contents or sample IDs); omit it for
estimated plans. Each statement is bounded to 3 seconds, locks to 1 second,
with 2 MB work_mem and no parallel query workers. Probes run sequentially in
read-only autocommit. The seven-day window ends at a sampled recent row, not
necessarily the wall clock. Empty tables, errors or timeouts are reported per
probe. Aggregate counters are cumulative since reset, include audit activity,
and may not reflect a long enough workload; no statistics are reset. The report
omits raw predicates, credentials and row contents. No schema change, new
scheduler, AI request or service stop is performed by the audit. Run outside
busy periods if possible. PostgreSQL may update internal statistics/cache as
part of ordinary reads; this is not a zero-load operation. Use actual plans and
index sizes to select the next small set of indexes. The existing Barcello
snapshot primary key already covers channel/window history, so do not duplicate
it. The live measurement is manual; deploy only tests the tool on synthetic data.

### BM-0019 — Targeted online indexes

The production baseline from 2026-12-03 showed two full scans of `events`,
filtering about 203,000 rows each; `aura_events_ledger` scanned the older
(guild,user,time) index for a guild-wide time range. Add five nonunique B-tree
indexes for events by channel/time and channel/type/time, messages by
channel/time and guild/author/time, and AURA ledger by guild/time. Existing
indexes are retained. The Barcello history queries now use descending NULLS
FIRST, matching a backward scan of the existing primary key; the filtered
window_end_ts cannot be NULL, so the results do not change. No new Barcello or
AURA result index is justified by this single baseline.

Install the code through the ordinary deploy. Then explicitly install indexes
as the normal project user while the bot is running (prefer a quiet period):

```sh
.venv/bin/python -m tools.maintenance.bm_postgres_indexes --apply
```

The command verifies all instance configurations, active cutover receipt,
DB/role, shared deploy lock and a local disk reserve. Each index is built
concurrently with bounded statement/lock times and low maintenance memory.
The operation does not edit the database server settings or table contents.
It is idempotent and does not silently accept same-name invalid or unrelated
indexes. If interrupted, inspect the performance audit; retry the command to
continue. Only if a matching invalid index remains, run the same command with
`--repair-invalid` to drop and rebuild that specific invalid index. A different
index definition always blocks installation. Builds may add load and wait for
transactions; successful earlier builds are retained on later failure. The
frozen migration schema is deliberately unchanged; the command may be rerun
after restoring a backup taken before BM-0019. The next normal dump will include
these indexes. No recurring maintenance job is added.

Repeat the baseline after installation:

```sh
.venv/bin/python -m tools.maintenance.bm_postgres_performance --analyze \
  > BM_snapshots/Barcellometro-postgres-performance-after-BM-0019.txt
```

Compare actual plans, rows filtered and blocks as well as timings; cache warmth,
sampled rows and ongoing traffic can differ. The native release gate installs
and verifies all five indexes twice in its isolated test database and includes
them in the dump/restore comparison. It does not install indexes in production.


## BM-0020 — PostgreSQL-only application boundary

The bot's config loader, live factory and runtime initialization reject legacy
SQLite regardless of local state. Services refer to the native repository rather
than importing the SQLite implementation for annotations. The private active
marker, DSN fingerprint, database/role and committed receipt remain mandatory.
`DB_PATH` is not read by runtime configuration; deployment and migration tools
still use it when locating the retained SQLite source. Existing compatibility
branches and exception handling for legacy unit tests are retained, as are the
legacy repository and aiosqlite test dependency. No data, DDL, service settings
or production configuration files are modified.


### BM-0021 — Native service calls only

All application services/plugins now use the named repository API rather than
issuing their own SQLite queries or branching on the concrete database class.
Only the startup boundary checks the repository type. Scheduled publication
claims, AI attempts and campaign finalization always take the durable native path;
missing repository methods are errors, never permission to bypass persistence.
Runtime lock/unique-constraint handling recognizes PostgreSQL SQLSTATE only.

The legacy repository is still retained as a frozen historical test reference.
`tests/_legacy_service_fixture.py` adapts a small allowlist of native query
endpoints for existing SQLite integration fixtures only; it is not imported by
the application, and is not a substitute for the real PostgreSQL deploy gate.
The next cleanup stage converts the remaining historical tests before removing
the legacy repository and third-party aiosqlite dependency. Keep the migration
archives and recovery tooling; BM-0021 neither deletes nor rewrites databases.

### BM-0022 — Native regression gate and removal of the external SQLite dependency

The main requirements now include the canonical PostgreSQL requirements file.
`aiosqlite` is no longer required, imported or injected into `sys.modules` by
application/test code. The retired application repository has been removed
from `app/`; a frozen standard-library SQLite reference in
`tests/_legacy_sqlite_reference.py` remains exclusively for historical contracts
and tests not yet ported. Its former compatibility shim is gone. Static
checks for active persistence methods now inspect the native repository and
schema. The migration/backup tools that intentionally read historic SQLite
files continue using Python's standard-library `sqlite3`.

Eight regression modules (31 test cases, including scheduling, moderation,
greetings, campaigns and voice) are now in `tests/postgres_native/`. Each
DB scenario uses the actual `PostgresRepository`, native parameter binding
and a newly created database in the existing disposable Unix-socket cluster.
The PostgreSQL integration/restore gate runs these modules individually in
sanitized subprocesses after the existing smoke checks. The fixed manifest
checks collection, successful calls and successful teardown; any skipped,
xfail, missing or failing case blocks deployment. This phase never connects
to production or invokes a real Discord/AI endpoint. Offline tests still
exercise the remaining historical reference; they cannot certify the native
SQL dialect. The first run of the converted cases must be verified on the VPS.

No production data, schema, credentials, backup files or running services are
changed by the code patch. The old installed package may remain in an existing
venv until explicitly uninstalled; new installations no longer require it.

### BM-0023 — Remove the historical test repository and SQL adaptation

The retired SQLite application repository and its service fixture are removed
from `tests/`. The former SQLite-backed `LocalExecutor` is also removed.
The historical method signatures and Python regex expressions are retained
as a static JSON contract (`tests/postgres_repository_contract.json`), not
an executable database backend. Native schema tests compare actual PostgreSQL
catalog columns, identities, unique keys, foreign keys and indexes to the
frozen source migration inventory.

The private native regression gate now covers 116 cases in 22 modules
(85 additional cases). The remaining unit tests keep their existing mocks
and do not need a database server. SQL in converted fixtures uses native
Psycopg binding; the test repository logs SQL only for existing assertions,
without adapting it. The obsolete SQLite in-place schema upgrade test is
replaced by the equivalent application regression on the current native schema:
a historic ban remains present and a new unban can be inserted. All other
scenario names are retained except the renamed native schema and AI smoke
checks. The release gate rejects missing, skipped, failed or xfailed cases.

SQLite remains solely for historic migration, backup/recovery tooling and its
tests, and explicit negative checks that the runtime rejects SQLite. No old
DB files, snapshots, dependencies installed in the existing venv or production
configuration are deleted. Obsolete batch families with missing source files
are removed from the historical qualification manifest; no unverified group
is enabled. The native regression gate must pass on the VPS before publication.
