from datetime import UTC, datetime
from math import ceil

from sqlalchemy.engine import Connection

from danmaku.persistence.send_repository import GLOBAL_SEND_COOLDOWN_KEY


def preserve_legacy_shared_send_cooldown(connection: Connection) -> None:
    """Restore the verifiable part of a still-active upstream wait recorded before scopes."""
    now = datetime.now(UTC)
    active_until = connection.exec_driver_sql("""
        SELECT MAX(MIN(julianday(c.deadline), julianday(json_extract(a.data, '$.finished_at'))
                        + json_extract(a.data, '$.pacing_wait_seconds') / 86400.0))
        FROM live_send_cooldowns c
        JOIN send_attempts a ON json_extract(a.data, '$.account_id') = c.account_id
        WHERE julianday(c.deadline) > julianday(:now)
          AND c.account_id GLOB '[1-9]*' AND c.account_id NOT GLOB '*[^0-9]*'
          AND json_extract(a.data, '$.outcome') = 'limited'
          AND json_type(a.data, '$.pacing_wait_seconds') IN ('integer', 'real')
          AND json_extract(a.data, '$.pacing_wait_seconds') > 0
          AND json_extract(a.data, '$.pacing_wait_seconds') <= 86400
          AND julianday(json_extract(a.data, '$.finished_at')) BETWEEN julianday(:now) - 1 AND julianday(:now)
          AND (json_extract(a.data, '$.bilibili_error.http_status') = 429
               OR json_extract(a.data, '$.bilibili_error.code') = -509)
    """, {"now": now.isoformat()}).scalar_one()
    if active_until is None:
        return
    epoch_seconds = (active_until - 2440587.5) * 86_400
    deadline = datetime.fromtimestamp(ceil(epoch_seconds * 1000) / 1000, UTC)
    if deadline <= now:
        return
    connection.exec_driver_sql("""
        INSERT INTO live_send_cooldowns (account_id, deadline, consecutive_failures, reason)
        VALUES (?, ?, 0, 'rate_limit')
        ON CONFLICT (account_id) DO UPDATE SET deadline = excluded.deadline
        WHERE julianday(excluded.deadline) > julianday(live_send_cooldowns.deadline)
    """, (GLOBAL_SEND_COOLDOWN_KEY, deadline.isoformat()))


def retire_simulated_deliveries(connection: Connection) -> dict[str, int]:
    # Read legacy JSON directly so old snapshots do not depend on the live-only models.
    connection.exec_driver_sql("""
        CREATE TEMP TABLE delivery_batch_origins AS
        SELECT t.id,
               json_extract(t.inputs, '$.mode') AS task_mode,
               json_extract(b.data, '$.mode') AS batch_mode,
               json_extract(t.inputs, '$.confirmation') IS NOT NULL
                   OR json_extract(b.data, '$.account_id') IS NOT NULL
                   OR json_extract(b.data, '$.secondary_account_id') IS NOT NULL
                   OR EXISTS (
                       SELECT 1 FROM send_deliveries d WHERE d.batch_id = t.id
                       AND (json_extract(d.data, '$.receipt') GLOB 'bilibili:*'
                            OR json_extract(d.data, '$.item.account_role') IS NOT NULL)
                   )
                   OR EXISTS (
                       SELECT 1 FROM send_attempts a WHERE a.batch_id = t.id
                       AND (json_extract(a.data, '$.receipt') GLOB 'bilibili:*'
                            OR json_extract(a.data, '$.account_id') IS NOT NULL
                            OR json_extract(a.data, '$.account_role') IS NOT NULL)
                   ) AS live_evidence,
               EXISTS (
                   SELECT 1 FROM send_deliveries d
                   WHERE d.batch_id = t.id AND json_extract(d.data, '$.receipt') GLOB 'mock:*'
               ) OR EXISTS (
                   SELECT 1 FROM send_attempts a
                   WHERE a.batch_id = t.id AND json_extract(a.data, '$.receipt') GLOB 'mock:*'
               ) AS mock_evidence
        FROM tasks t LEFT JOIN send_batches b ON b.id = t.id
        WHERE t.kind = 'send'
    """)
    connection.exec_driver_sql("""
        CREATE TEMP TABLE simulated_delivery_tasks (id VARCHAR PRIMARY KEY)
    """)
    try:
        conflicts = connection.exec_driver_sql("""
            SELECT COUNT(*) FROM delivery_batch_origins
            WHERE task_mode NOT IN ('mock', 'live') OR batch_mode NOT IN ('mock', 'live')
               OR (
                   (task_mode = 'mock' OR batch_mode = 'mock' OR mock_evidence)
                   AND (task_mode = 'live' OR batch_mode = 'live' OR live_evidence)
               )
        """).scalar_one()
        if conflicts:
            raise RuntimeError(f"Conflicting historical delivery markers in {conflicts} batch(es)")
        connection.exec_driver_sql("""
            INSERT INTO simulated_delivery_tasks
            SELECT id FROM delivery_batch_origins
            WHERE COALESCE(task_mode, 'mock') = 'mock'
              AND COALESCE(batch_mode, 'mock') = 'mock'
              AND NOT live_evidence
        """)
        audit = _audit_deduplication_keys(connection)
        connection.exec_driver_sql("""
            UPDATE publications
            SET task_id = NULL, check_after = 0, checks = 0, overdue = 0,
                checking = 0, due_observed = 0, time_checked = 0
            WHERE task_id IN (SELECT id FROM simulated_delivery_tasks)
        """)
        for table, column, path, kind in (
            ("tasks", "checkpoint", "$", "kind"),
            ("task_events", "snapshot", "$.checkpoint", "json_extract(snapshot, '$.kind')"),
        ):
            connection.exec_driver_sql(f"""
                UPDATE {table}
                SET {column} = json_set({column}, '{path}.next_send_task_id', NULL,
                                        '{path}.priority_ready', json('false'))
                WHERE {kind} = 'send' AND json_extract({column}, '{path}.next_send_task_id')
                    IN (SELECT id FROM simulated_delivery_tasks)
            """)
        for table, column in (
            ("send_attempts", "batch_id"), ("send_deliveries", "batch_id"), ("send_batches", "id"),
            ("send_queue", "task_id"), ("task_events", "task_id"), ("tasks", "id"),
        ):
            deleted = connection.exec_driver_sql(f"""
                DELETE FROM {table} WHERE {column} IN (SELECT id FROM simulated_delivery_tasks)
            """)
            audit[f"removed_{table}"] = deleted.rowcount

        connection.exec_driver_sql("DROP TABLE IF EXISTS mock_send_cooldowns")
        connection.exec_driver_sql("""
            UPDATE tasks SET inputs = json_remove(inputs, '$.mode')
            WHERE kind = 'send' AND json_type(inputs, '$.mode') IS NOT NULL
        """)
        connection.exec_driver_sql("""
            UPDATE send_batches SET data = json_remove(data, '$.mode')
            WHERE id IN (SELECT id FROM delivery_batch_origins)
              AND json_type(data, '$.mode') IS NOT NULL
        """)
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RuntimeError("Foreign key check failed after retiring simulated deliveries")
    finally:
        connection.exec_driver_sql("DROP TABLE simulated_delivery_tasks")
        connection.exec_driver_sql("DROP TABLE delivery_batch_origins")
    return audit


def _audit_deduplication_keys(connection: Connection) -> dict[str, int]:
    candidates, real_overlap, live_skips = connection.exec_driver_sql("""
        WITH deliveries AS MATERIALIZED (
            SELECT t.project_id, json_extract(b.data, '$.target.cid') AS cid,
                   COALESCE(NULLIF(json_extract(d.data, '$.item.delivery_key'), ''),
                            json_extract(d.data, '$.item.item_id')) AS stable_key,
                   t.id AS task_id, d.id AS delivery_id, d.status,
                   json_extract(d.data, '$.error_code') AS error_code,
                   t.id IN (SELECT id FROM simulated_delivery_tasks) AS simulated
            FROM send_deliveries d JOIN send_batches b ON b.id = d.batch_id JOIN tasks t ON t.id = b.id
            WHERE t.kind = 'send'
        ), candidates AS (
            SELECT DISTINCT k.project_id, k.target_cid, k.source_key
            FROM deliveries d
            JOIN live_send_keys k
              ON (k.project_id, k.target_cid, k.source_key) = (d.project_id, d.cid, d.stable_key)
            WHERE d.simulated AND d.status = 'confirmed' AND EXISTS (
                SELECT 1 FROM send_attempts a WHERE a.batch_id = d.task_id AND a.delivery_id = d.delivery_id
                AND json_extract(a.data, '$.resolution') = 'confirmed'
            )
        )
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM deliveries d WHERE NOT d.simulated AND d.status = 'confirmed'
                   AND (d.project_id, d.cid, d.stable_key) = (c.project_id, c.target_cid, c.source_key)
               )),
               (
                   SELECT COUNT(*) FROM deliveries d
                   JOIN candidates sk
                     ON (sk.project_id, sk.target_cid, sk.source_key) = (d.project_id, d.cid, d.stable_key)
                   WHERE NOT d.simulated AND d.status = 'skipped' AND d.error_code = 'duplicate_live_delivery'
               )
        FROM candidates c
    """).one()
    # The key stores no origin. A deleted live batch can leave a key behind, and
    # its creation time has second precision. A matching mock resolution alone
    # cannot establish that the key was newly inserted in that transaction.
    return {
        "candidate_keys": candidates,
        "retained_with_live_confirmation": real_overlap,
        "retained_ambiguous": candidates - real_overlap,
        "removed_mock_only_keys": 0,
        "retained_live_duplicate_skips": live_skips,
    }
