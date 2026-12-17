from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
import re
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED, connect
from tempfile import TemporaryDirectory

from sqlalchemy import URL, bindparam, create_engine, event, inspect, select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from danmaku.domain.workbench import ErrorInfo, TERMINAL_STATES, WorkbenchError
from danmaku.domain.inputs import NormalizedItem, REPOST_NOTICE, Snapshot
from danmaku.persistence.delivery_migration import preserve_legacy_shared_send_cooldown, retire_simulated_deliveries
from danmaku.persistence.analysis_repository import AnalysisRunBatchRow, ProcessingPresetRow, ProcessingPresetVersionRow
from danmaku.persistence.input_repository import source_item_data
from danmaku.persistence.input_rows import ImportChunkRow, ImportRequestRow, SnapshotRow, SourcePayloadRow, SourcePullRow
from danmaku.persistence.review_repository import BulkReceiptRow, ReviewSelectionRow
from danmaku.persistence.send_repository import SendRepository, priority_resend_index
from danmaku.persistence.repository import Base, TaskRow

SCHEMA_VERSION = 44
BACKUP_RETENTION_COUNT = 3


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.engine = create_engine(
            URL.create("sqlite", database=str(path)),
            hide_parameters=True,
        )

        @event.listens_for(self.engine, "connect")
        def configure(connection, _):
            connection.isolation_level = None
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=250")

        @event.listens_for(self.engine, "begin")
        def begin(connection):
            statement = "BEGIN IMMEDIATE" if connection.get_execution_options().get("write") else "BEGIN"
            connection.exec_driver_sql(statement)

    def initialize(self) -> dict[str, int] | None:
        raw = self.engine.raw_connection()
        try:
            mode = raw.driver_connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError("SQLite WAL initialization failed")
        finally:
            raw.close()

        upgraded_from = None
        retirement = None
        with self._schema_transaction() as connection:
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_version ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL, simulation_retirement JSON)"
            ))
            version = connection.scalar(text("SELECT version FROM schema_version WHERE id=1"))
            if version is None:
                Base.metadata.create_all(connection)
                self._install_row_creation_times(connection)
                connection.execute(text("INSERT INTO schema_version (id, version) VALUES (1, :version)"),
                                   {"version": SCHEMA_VERSION})
            elif 1 <= version < SCHEMA_VERSION:
                retirement = self._upgrade_schema(connection, version)
                upgraded_from = version
            elif version != SCHEMA_VERSION:
                raise RuntimeError(f"Unsupported database schema version: {version}")
            priority_resend_index.create(connection, checkfirst=True)
        if upgraded_from is not None:
            self._prune_old_backups(upgraded_from)
        return retirement

    def _upgrade_schema(self, connection: Connection, version: int) -> dict[str, int] | None:
        self._backup_before_upgrade(version)
        if version >= 34:
            for table in (
                ImportRequestRow, ImportChunkRow, BulkReceiptRow, ProcessingPresetRow, ProcessingPresetVersionRow,
                AnalysisRunBatchRow,
            ):
                table.__table__.create(connection, checkfirst=True)
            ReviewSelectionRow.__table__.create(connection, checkfirst=True)
            if version == 34:
                preserve_legacy_shared_send_cooldown(connection)
            self._add_publication_release_state(connection)
            self._add_project_repost_notice_text(connection)
            self._add_console_usage(connection)
            self._migrate_foreign_subtitle_keys(connection)
            self._install_row_creation_times(connection)
            connection.exec_driver_sql("DROP TABLE IF EXISTS review_settings")
            self._migrate_review_current_state(connection)
            connection.execute(text("UPDATE schema_version SET version = :version WHERE id = 1"),
                               {"version": SCHEMA_VERSION})
            return None
        Base.metadata.create_all(connection)
        self._add_project_repost_notice_text(connection)
        self._share_source_item_payloads(connection)
        if version == 6:
            connection.exec_driver_sql(
                "ALTER TABLE live_send_cooldowns ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0"
            )
            connection.exec_driver_sql("ALTER TABLE live_send_cooldowns ADD COLUMN reason VARCHAR")
            connection.exec_driver_sql("UPDATE live_send_cooldowns SET reason = 'rate_limit'")
        if version < 9:
            with Session(connection) as session, session.begin():
                SendRepository(session).add_repost_notice(None, REPOST_NOTICE.text)
        if version < 10:
            connection.exec_driver_sql(
                'INSERT OR IGNORE INTO send_queue (task_id) SELECT id FROM tasks '
                "WHERE kind = 'send' AND state IN ('queued', 'running', 'pausing', 'backoff', 'paused') "
                'ORDER BY "order"'
            )
        if version < 15:
            connection.exec_driver_sql(
                'WITH numbered AS (SELECT s.id, ROW_NUMBER() OVER (PARTITION BY t.project_id '
                'ORDER BY t."order") AS sequence FROM source_snapshots s JOIN tasks t ON s.id = t.id '
                "WHERE json_extract(s.summary, '$.state') = 'complete' "
                "AND COALESCE(json_extract(s.summary, '$.range_kind'), '') <> 'merged') "
                "UPDATE source_snapshots SET summary = json_set(summary, '$.sequence', "
                "(SELECT sequence FROM numbered WHERE numbered.id = source_snapshots.id)) "
                "WHERE json_extract(summary, '$.sequence') IS NULL AND id IN (SELECT id FROM numbered)"
            )
            connection.exec_driver_sql(
                'WITH latest AS (SELECT r.project_id, r.id, r.snapshot_id, r.inputs, ROW_NUMBER() OVER ('
                'PARTITION BY r.project_id ORDER BY t."order" DESC) AS rank '
                'FROM analysis_runs r JOIN tasks t ON t.id = r.id) '
                "INSERT OR IGNORE INTO project_workflows (project_id, data) "
                "SELECT project_id, json_object('snapshot_id', snapshot_id, 'analysis_id', id, "
                "'chinese_subtitle_id', json_extract(inputs, '$.subtitle_version_id'), "
                "'japanese_subtitle_id', json_extract(inputs, '$.japanese_subtitle_version_id')) "
                "FROM latest WHERE rank = 1"
            )
        if version < 16:
            connection.exec_driver_sql(
                "INSERT OR IGNORE INTO project_creation_order (project_id) SELECT id FROM projects ORDER BY rowid"
            )
        if version < 17:
            connection.exec_driver_sql(
                "UPDATE tasks SET checkpoint = json_set(checkpoint, '$.started', json('true')) "
                "WHERE kind = 'send' AND json_extract(inputs, '$.mode') = 'live' "
                "AND (state IN ('running', 'pausing', 'backoff', 'succeeded') OR EXISTS ("
                "SELECT 1 FROM task_events WHERE task_id = tasks.id "
                "AND json_extract(snapshot, '$.state') = 'running'))"
            )
            connection.exec_driver_sql(
                "WITH starts AS (SELECT e.task_id, MIN(e.seq) AS seq FROM task_events e "
                "JOIN tasks t ON t.id = e.task_id "
                "WHERE t.kind = 'send' AND json_extract(t.checkpoint, '$.started') = 1 "
                "AND json_extract(e.snapshot, '$.state') = 'running' GROUP BY e.task_id) "
                "UPDATE task_events SET snapshot = json_set(snapshot, '$.checkpoint.started', json('true')) "
                "FROM starts WHERE task_events.task_id = starts.task_id AND task_events.seq >= starts.seq"
            )
        if version < 20:
            connection.exec_driver_sql("DROP TABLE IF EXISTS send_queue_wait")
            connection.exec_driver_sql(
                "UPDATE send_timing SET data = json_remove(data, '$.task_interval_seconds') "
                "WHERE json_type(data, '$.task_interval_seconds') IS NOT NULL"
            )
            connection.exec_driver_sql(
                "UPDATE send_timing SET data = json_remove(data, '$.rate_limit_seconds') "
                "WHERE json_extract(data, '$.rate_limit_seconds') = 30"
            )
        if version < 19:
            self._migrate_confirmed_send_keys(connection)
        if version < 20:
            self._allow_subtitle_free_runs(connection)
        if version < 24:
            self._reclassify_unsupported_deliveries(connection)
        if version < 28 and not any(
            column["name"] == "time_checked" for column in inspect(connection).get_columns("publications")
        ):
            connection.exec_driver_sql(
                "ALTER TABLE publications ADD COLUMN time_checked BOOLEAN NOT NULL DEFAULT 0"
            )
        self._add_publication_release_state(connection)
        self._backfill_source_history(connection)
        self._install_row_creation_times(connection)
        if version < 33 and not any(
            column["name"] == "summaries" for column in inspect(connection).get_columns("analysis_console_logs")
        ):
            connection.exec_driver_sql("ALTER TABLE analysis_console_logs ADD COLUMN summaries JSON")
        self._add_console_usage(connection)
        self._migrate_foreign_subtitle_keys(connection)
        connection.exec_driver_sql(
            "UPDATE analysis_console_logs "
            "SET row_created_at = CAST(strftime('%s', substr(created_at, 1, 19)) AS INTEGER) "
            "WHERE row_created_at IS NULL"
        )
        connection.exec_driver_sql("DROP TABLE IF EXISTS review_settings")
        self._migrate_review_current_state(connection)
        retirement = retire_simulated_deliveries(connection)
        preserve_legacy_shared_send_cooldown(connection)
        if not any(column["name"] == "simulation_retirement" for column in inspect(connection).get_columns("schema_version")):
            connection.exec_driver_sql("ALTER TABLE schema_version ADD COLUMN simulation_retirement JSON")
        connection.execute(text("""
            UPDATE schema_version SET version = :version, simulation_retirement = :retirement WHERE id = 1
        """), {"version": SCHEMA_VERSION, "retirement": json.dumps(retirement)})
        return retirement

    @staticmethod
    def _migrate_review_current_state(connection: Connection) -> None:
        if Database._table_exists(connection, "review_decisions"):
            reset_scope = (
                "AND d.revision > COALESCE((SELECT MAX(r.revision) FROM review_resets r "
                "WHERE r.run_id = d.run_id), 0)"
                if Database._table_exists(connection, "review_resets") else ""
            )
            connection.exec_driver_sql(f"""
                WITH ranked AS (
                    SELECT d.run_id, d.item_id, d.snapshot_id, d.selected, d.actor_id, d.changed_at,
                           ROW_NUMBER() OVER (PARTITION BY d.run_id, d.item_id ORDER BY d.revision DESC) AS position
                    FROM review_decisions d
                    WHERE 1 = 1 {reset_scope}
                )
                INSERT OR REPLACE INTO review_selections
                    (run_id, item_id, snapshot_id, selected, actor_id, changed_at)
                SELECT run_id, item_id, snapshot_id, selected, actor_id, changed_at
                FROM ranked WHERE position = 1
            """)
        for table in ("review_decisions", "review_revisions", "review_resets"):
            connection.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        if Database._table_exists(connection, "review_bulk_receipts"):
            connection.exec_driver_sql("DELETE FROM review_bulk_receipts")

        def update_json(table: str, key: str, value_column: str, transform) -> None:
            if not Database._table_exists(connection, table):
                return
            rows = list(connection.exec_driver_sql(f"SELECT {key}, {value_column} FROM {table}"))
            for identifier, raw in rows:
                data = json.loads(raw) if isinstance(raw, str) else raw
                if transform(data):
                    connection.execute(text(
                        f"UPDATE {table} SET {value_column} = :data WHERE {key} = :identifier"
                    ), {
                        "data": json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                        "identifier": identifier,
                    })

        def strip_review_snapshot(summary: dict) -> bool:
            part = summary.get("part")
            if not isinstance(part, dict) or part.get("kind") != "review":
                return False
            changed = "revision" in part
            part.pop("revision", None)
            title = part.get("title")
            if isinstance(title, str) and title.startswith("审核另存 · "):
                cleaned = re.sub(r" · 修订 \d+$", "", title)
                if cleaned != title:
                    part["title"] = cleaned
                    changed = True
            return changed

        if Database._table_exists(connection, "source_snapshots"):
            rows = list(connection.exec_driver_sql("SELECT id, summary FROM source_snapshots"))
            for identifier, raw in rows:
                summary = json.loads(raw) if isinstance(raw, str) else raw
                if strip_review_snapshot(summary):
                    connection.execute(text("UPDATE source_snapshots SET summary = :summary WHERE id = :identifier"), {
                        "summary": json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
                        "identifier": identifier,
                    })

        def strip_confirmation(data: dict) -> bool:
            review = data.get("review")
            if not isinstance(review, dict) or "revision" not in review:
                return False
            review.pop("revision")
            return True

        def strip_send_batch(data: dict) -> bool:
            return data.pop("review_revision", None) is not None

        def strip_send_input(data: dict) -> bool:
            changed = data.pop("expected_review_revision", None) is not None
            title = data.get("title")
            if isinstance(title, str) and title.startswith("审核另存 · "):
                cleaned = re.sub(r" · 修订 \d+$", "", title)
                if cleaned != title:
                    data["title"] = cleaned
                    changed = True
            return changed

        update_json("project_workflows", "project_id", "data", strip_confirmation)
        update_json("send_batches", "id", "data", strip_send_batch)
        update_json("tasks", "id", "inputs", strip_send_input)

    @staticmethod
    def _table_exists(connection: Connection, table: str) -> bool:
        return connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,),
        ).first() is not None

    @staticmethod
    def _add_console_usage(connection: Connection) -> None:
        if "usage" not in {column["name"] for column in inspect(connection).get_columns("analysis_console_logs")}:
            connection.exec_driver_sql("ALTER TABLE analysis_console_logs ADD COLUMN usage JSON")

    @staticmethod
    def _migrate_foreign_subtitle_keys(connection: Connection) -> None:
        columns = (
            ("project_workflows", "data", "japanese_subtitle_id", "foreign_subtitle_id"),
            ("analysis_runs", "inputs", "japanese_subtitle_version_id", "foreign_subtitle_version_id"),
            ("tasks", "inputs", "japanese_subtitle_version_id", "foreign_subtitle_version_id"),
        )
        for table, column, old_key, new_key in columns:
            connection.execute(text(
                f"UPDATE {table} SET {column} = json_set({column}, '$.{new_key}', "
                f"json_extract({column}, '$.{old_key}')) "
                f"WHERE json_type({column}, '$.{old_key}') IS NOT NULL "
                f"AND json_type({column}, '$.{new_key}') IS NULL"
            ))
            connection.execute(text(
                f"UPDATE {table} SET {column} = json_remove({column}, '$.{old_key}') "
                f"WHERE json_type({column}, '$.{old_key}') IS NOT NULL"
            ))

    @staticmethod
    def _add_project_repost_notice_text(connection: Connection) -> None:
        if "repost_notice_text" not in {column["name"] for column in inspect(connection).get_columns("projects")}:
            connection.exec_driver_sql("ALTER TABLE projects ADD COLUMN repost_notice_text VARCHAR")
            connection.execute(text("UPDATE projects SET repost_notice_text = :notice"), {"notice": REPOST_NOTICE.text})

    @staticmethod
    def _add_publication_release_state(connection: Connection) -> None:
        if not any(column["name"] == "release_state" for column in inspect(connection).get_columns("publications")):
            connection.exec_driver_sql("ALTER TABLE publications ADD COLUMN release_state VARCHAR")

    @staticmethod
    def _share_source_item_payloads(connection: Connection) -> None:
        columns = {column["name"] for column in inspect(connection).get_columns("source_items")}
        if "raw" not in columns:
            return
        connection.exec_driver_sql("""
            CREATE TABLE source_items_new (
                snapshot_id VARCHAR NOT NULL REFERENCES source_snapshots (id),
                source_key VARCHAR NOT NULL,
                time_ms INTEGER NOT NULL,
                payload_id VARCHAR NOT NULL REFERENCES source_item_payloads (id),
                delivery_key VARCHAR,
                row_created_at INTEGER,
                PRIMARY KEY (snapshot_id, source_key)
            )
        """)
        created_at = "row_created_at" if "row_created_at" in columns else "NULL AS row_created_at"
        legacy = text(f"SELECT snapshot_id, source_key, time_ms, raw, normalized, {created_at} FROM source_items").columns(
            raw=SourcePayloadRow.__table__.c.raw.type, normalized=SourcePayloadRow.__table__.c.normalized.type,
        )
        for rows in connection.execute(legacy).partitions(1000):
            payloads, items = [], []
            for snapshot_id, key, time_ms, raw, normalized, created in rows:
                normalized = {**normalized, "source_key": key, "time_ms": time_ms}
                defaults = NormalizedItem.model_validate(normalized).model_dump()
                payload, item = source_item_data(snapshot_id, raw, {**defaults, **normalized})
                payloads.append(payload)
                items.append({**item, "row_created_at": created})
            connection.execute(insert(SourcePayloadRow).on_conflict_do_nothing(), payloads)
            connection.execute(text("""
                INSERT INTO source_items_new (snapshot_id, source_key, time_ms, payload_id, delivery_key, row_created_at)
                VALUES (:snapshot_id, :source_key, :time_ms, :payload_id, :delivery_key, :row_created_at)
            """), items)
        connection.exec_driver_sql("DROP TABLE source_items")
        connection.exec_driver_sql("ALTER TABLE source_items_new RENAME TO source_items")
        connection.exec_driver_sql("CREATE INDEX ix_source_items_time ON source_items (snapshot_id, time_ms, source_key)")
        connection.exec_driver_sql("CREATE INDEX ix_source_items_payload_id ON source_items (payload_id)")
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RuntimeError("Foreign key check failed after migrating source items")

    @staticmethod
    def _backfill_source_history(connection: Connection) -> None:
        completed = {}
        if any(column["name"] == "row_created_at" for column in inspect(connection).get_columns("task_events")):
            completed = dict(connection.exec_driver_sql("""
                SELECT task_id, MIN(row_created_at) FROM task_events
                WHERE json_extract(snapshot, '$.state') = 'succeeded' AND row_created_at IS NOT NULL GROUP BY task_id
            """).all())
        with Session(connection) as session, session.begin():
            repository = SendRepository(session)
            rows = session.execute(
                select(SnapshotRow, TaskRow.created_by, TaskRow.order).join(TaskRow, TaskRow.id == SnapshotRow.id)
                .where(SnapshotRow.summary["state"].as_string() == "complete")
            ).all()
            for row, owner_id, _ in sorted(rows, key=lambda entry: (completed.get(entry[0].id, -1), entry[2])):
                snapshot = Snapshot.model_validate(row.summary)
                snapshot.content_hash = repository.snapshot_content_hash(snapshot.id)
                repository.save_snapshot(snapshot)
                if snapshot.range_kind == "current_segments" and snapshot.mode == "bilibili":
                    timestamp = datetime.fromtimestamp(completed[row.id], UTC).isoformat() if row.id in completed else None
                    session.execute(insert(SourcePullRow).values(
                        task_id=row.id, snapshot_id=row.id, owner_id=owner_id, cid=snapshot.part.cid,
                        completed_at=timestamp, unchanged=False, changes=None,
                        capture=snapshot.model_dump(mode="json", exclude={"last_pull"}),
                    ).on_conflict_do_nothing())

    @staticmethod
    def _install_row_creation_times(connection: Connection) -> None:
        schema = inspect(connection)
        quote = connection.dialect.identifier_preparer.quote_identifier
        for name in schema.get_table_names():
            table = quote(name)
            if not any(column["name"] == "row_created_at" for column in schema.get_columns(name)):
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN row_created_at INTEGER")
            trigger = quote(f"set_{name}_row_created_at")
            connection.exec_driver_sql(f"""
                CREATE TRIGGER IF NOT EXISTS {trigger}
                AFTER INSERT ON {table}
                WHEN NEW.row_created_at IS NULL
                BEGIN
                    UPDATE {table} SET row_created_at = CAST(strftime('%s', 'now') AS INTEGER)
                    WHERE rowid = NEW.rowid;
                END
            """)

    @contextmanager
    def _schema_transaction(self) -> Iterator[Connection]:
        with self.engine.connect().execution_options(write=True) as connection:
            driver = connection.connection.driver_connection
            # Rebuilding analysis_runs must preserve foreign keys in its dependent tables.
            driver.execute("PRAGMA foreign_keys=OFF")
            try:
                with connection.begin():
                    yield connection
            finally:
                driver.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _allow_subtitle_free_runs(connection: Connection) -> None:
        connection.exec_driver_sql("""
            CREATE TABLE analysis_runs_new (
                id VARCHAR NOT NULL PRIMARY KEY REFERENCES tasks (id),
                project_id VARCHAR NOT NULL REFERENCES projects (id),
                snapshot_id VARCHAR NOT NULL REFERENCES source_snapshots (id),
                subtitle_version_id VARCHAR REFERENCES subtitle_versions (id),
                inputs JSON NOT NULL,
                UNIQUE (id, snapshot_id)
            )
        """)
        connection.exec_driver_sql("""
            INSERT INTO analysis_runs_new (id, project_id, snapshot_id, subtitle_version_id, inputs)
            SELECT id, project_id, snapshot_id, subtitle_version_id, inputs FROM analysis_runs
        """)
        connection.exec_driver_sql("DROP TABLE analysis_runs")
        connection.exec_driver_sql("ALTER TABLE analysis_runs_new RENAME TO analysis_runs")
        connection.exec_driver_sql("CREATE INDEX ix_analysis_project ON analysis_runs (project_id, id)")
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RuntimeError("Foreign key check failed after migrating analysis runs")

    @staticmethod
    def _migrate_confirmed_send_keys(connection: Connection) -> None:
        connection.exec_driver_sql("DELETE FROM live_send_keys")
        connection.exec_driver_sql("""
            INSERT OR IGNORE INTO live_send_keys (project_id, target_cid, source_key)
            SELECT t.project_id, json_extract(b.data, '$.target.cid'),
                   COALESCE(json_extract(d.data, '$.item.delivery_key'), json_extract(d.data, '$.item.item_id'))
            FROM send_deliveries d JOIN send_batches b ON b.id = d.batch_id JOIN tasks t ON t.id = b.id
            WHERE d.status = 'confirmed' AND json_extract(b.data, '$.mode') = 'live'
        """)
        restored = connection.execute(text("""
            UPDATE send_deliveries AS d
            SET status = 'pending', data = json_set(d.data, '$.status', 'pending', '$.error_code', NULL)
            WHERE d.status = 'skipped' AND json_extract(d.data, '$.error_code') = 'duplicate_live_delivery'
              AND EXISTS (
                  SELECT 1 FROM tasks t JOIN send_batches b ON b.id = t.id
                  WHERE t.id = d.batch_id AND t.state NOT IN :terminal
                    AND json_extract(b.data, '$.mode') = 'live'
                    AND NOT EXISTS (
                        SELECT 1 FROM live_send_keys k WHERE k.project_id = t.project_id
                          AND k.target_cid = json_extract(b.data, '$.target.cid')
                          AND k.source_key = COALESCE(json_extract(d.data, '$.item.delivery_key'),
                                                     json_extract(d.data, '$.item.item_id'))
                    )
              )
            RETURNING batch_id
        """).bindparams(bindparam("terminal", expanding=True)), {"terminal": tuple(TERMINAL_STATES)})
        counts = Counter(restored.scalars())
        with Session(connection) as session, session.begin():
            repository = SendRepository(session)
            for task_id, count in counts.items():
                record = repository.task(task_id)
                assert record is not None
                task = record.task
                progress = task.progress.model_copy(update={
                    "done": task.progress.done - count, "skipped": task.progress.skipped - count,
                })
                error = None if task.error and task.error.code == "send_failed_review" else task.error
                record.task = task.model_copy(update={"version": task.version + 1, "progress": progress, "error": error})
                repository.save_task(record)

    @staticmethod
    def _reclassify_unsupported_deliveries(connection: Connection) -> None:
        reclassified = connection.exec_driver_sql("""
            UPDATE send_deliveries AS d
            SET status = 'failed', data = json_set(d.data, '$.status', 'failed')
            WHERE d.status = 'skipped'
              AND json_extract(d.data, '$.error_code') IN ('unsupported_effect', 'unstable_source')
              AND EXISTS (SELECT 1 FROM send_batches b WHERE b.id = d.batch_id
                          AND json_extract(b.data, '$.mode') = 'live')
            RETURNING batch_id
        """)
        counts = Counter(reclassified.scalars())
        with Session(connection) as session, session.begin():
            repository = SendRepository(session)
            for task_id, count in counts.items():
                record = repository.task(task_id)
                assert record is not None
                task = record.task
                progress = task.progress.model_copy(update={
                    "failed": task.progress.failed + count, "skipped": task.progress.skipped - count,
                })
                changes = {"version": task.version + 1, "progress": progress}
                if task.state == "succeeded":
                    changes.update(state="failed", error=ErrorInfo(code="send_partial", message="部分投递失败"))
                record.task = task.model_copy(update=changes)
                repository.save_task(record)

    def _backup_path(self, version: int) -> Path:
        return self.path.with_name(f"{self.path.name}.v{version}.bak")

    def _backup_before_upgrade(self, version: int) -> None:
        backup = self._backup_path(version)
        if backup.exists():
            return
        with TemporaryDirectory(dir=self.path.parent) as directory:
            temporary = Path(directory) / backup.name
            with closing(connect(self.path)) as source, closing(connect(temporary)) as target:
                source.backup(target)
            temporary.rename(backup)

    def _prune_old_backups(self, upgraded_from: int) -> None:
        existing_backups = []
        for version in range(SCHEMA_VERSION - 1, 0, -1):
            if version != upgraded_from:
                backup = self._backup_path(version)
                if not backup.is_symlink() and backup.is_file():
                    existing_backups.append(backup)

        for backup in existing_backups[BACKUP_RETENTION_COUNT - 1:]:
            try:
                backup.unlink()
            except OSError:
                # A backup may still be open in another process.
                continue
            for suffix in ("-wal", "-shm"):
                try:
                    backup.with_name(backup.name + suffix).unlink(missing_ok=True)
                except OSError:
                    continue

    @contextmanager
    def __call__(self, *, write: bool = False) -> Iterator[SendRepository]:
        try:
            with self.engine.connect().execution_options(write=write) as connection:
                with Session(connection) as session, session.begin():
                    yield SendRepository(session)
        except OperationalError as exc:
            code = getattr(exc.orig, "sqlite_errorcode", 0) or 0
            if code & 0xff in {SQLITE_BUSY, SQLITE_LOCKED}:
                raise WorkbenchError(503, "database_busy", "数据库繁忙，请稍后重试", True) from None
            raise

    def close(self) -> None:
        self.engine.dispose()

