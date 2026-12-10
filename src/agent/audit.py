"""Append-only audit trail for natural-language queries.

Every question is recorded with the SQL that was generated, the outcome, and
two fingerprints (the analysis-view definitions and the set of imported files)
so a result can later be tied to the exact schema and data it was run against.
The API key is never stored.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, NamedTuple
from urllib.parse import urlparse

from .llm import generate_sql
from .sql_guard import ANALYSIS_PREFIX, QueryResult, execute_read_only_sql

logger = logging.getLogger(__name__)

_MAX_ERROR_CHARS = 500


class AuditedAnswer(NamedTuple):
    sql: str
    result: QueryResult
    log_id: int


def schema_hash(conn: sqlite3.Connection) -> str:
    """Hash of the analysis view definitions the LLM is allowed to query."""
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'view' ORDER BY name"
    ).fetchall()
    text = "\n".join(f"{r[0]}\n{r[1]}" for r in rows if r[0].lower().startswith(ANALYSIS_PREFIX))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def data_fingerprint(conn: sqlite3.Connection) -> str:
    """Hash of the content hashes of every imported file (order independent)."""
    rows = conn.execute(
        "SELECT file_hash FROM IngestFile WHERE file_hash IS NOT NULL ORDER BY file_hash"
    ).fetchall()
    return hashlib.sha256("\n".join(r[0] for r in rows).encode("utf-8")).hexdigest()


def _provider_host(base_url: str | None) -> str | None:
    return urlparse(base_url).hostname if base_url else None


def log_query(
    conn: sqlite3.Connection,
    question: str,
    status: str,
    *,
    sql: str | None = None,
    error: str | None = None,
    row_count: int | None = None,
    row_limit: int | None = None,
    duration_ms: int | None = None,
    model: str | None = None,
    base_url: str | None = None,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO QueryLog (
            asked_at, question, status, generated_sql, error, row_count, row_limit,
            duration_ms, model, provider_host, schema_hash, data_fingerprint
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            question,
            status,
            sql,
            error[:_MAX_ERROR_CHARS] if error else None,
            row_count,
            row_limit,
            duration_ms,
            model,
            _provider_host(base_url),
            schema_hash(conn),
            data_fingerprint(conn),
        ),
    )
    conn.commit()
    return cursor.lastrowid


def _describe(exc: BaseException, api_key: str | None) -> str:
    text = f"{type(exc).__name__}: {exc}"
    if api_key:
        text = text.replace(api_key, "[redacted]")
    return text


def ask_with_audit(
    conn: sqlite3.Connection,
    question: str,
    *,
    api_key: str,
    base_url: str | None = None,
    model: str | None = None,
    row_limit: int = 25,
) -> AuditedAnswer:
    """Generate SQL for ``question``, run it, and record the outcome.

    Failures are logged and then re-raised so the caller can show them.
    """
    started = time.monotonic()
    sql: str | None = None
    try:
        sql = generate_sql(question, conn, model=model, api_key=api_key, base_url=base_url)
        result = execute_read_only_sql(conn, sql, row_limit=row_limit)
    except Exception as exc:
        try:
            log_query(
                conn, question, "error", sql=sql, error=_describe(exc, api_key),
                row_limit=row_limit, duration_ms=int((time.monotonic() - started) * 1000),
                model=model, base_url=base_url,
            )
        except sqlite3.Error:
            logger.exception("Could not write the failed query to QueryLog")
        raise

    log_id = log_query(
        conn, question, "ok", sql=sql, row_count=len(result.rows), row_limit=row_limit,
        duration_ms=int((time.monotonic() - started) * 1000), model=model, base_url=base_url,
    )
    return AuditedAnswer(sql, result, log_id)


def _rows_as_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def list_queries(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    """Most recent first."""
    return _rows_as_dicts(
        conn.execute("SELECT * FROM QueryLog ORDER BY id DESC LIMIT ?", (int(limit),))
    )


def _csv_safe(value: Any) -> Any:
    # Stop spreadsheet apps treating a logged question as a formula.
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def export_csv(conn: sqlite3.Connection) -> str:
    """The whole log, oldest first, as CSV text."""
    cursor = conn.execute("SELECT * FROM QueryLog ORDER BY id")
    names = [d[0] for d in cursor.description]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(names)
    for row in cursor.fetchall():
        writer.writerow([_csv_safe(v) for v in row])
    return buffer.getvalue()
