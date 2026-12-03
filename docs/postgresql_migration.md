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
