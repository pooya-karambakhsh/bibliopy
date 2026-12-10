from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from typing import Iterator, NamedTuple

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

ANALYSIS_PREFIX = "analysis_"
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_ROW_LIMIT = 1000
# Largest string or blob a generated query may build (bytes). Stops queries
# such as randomblob(900000000) from exhausting memory.
MAX_VALUE_BYTES = 10_000_000

# SQLite functions that can reach outside the database. Python disables
# extension loading by default, but the allow-list should not rely on that.
_DENIED_FUNCTIONS = frozenset(
    {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}
)


class QueryResult(NamedTuple):
    """Column names plus rows, so callers can label their output."""

    columns: list[str]
    rows: list[tuple]
    truncated: bool = False


def validate_select_sql(sql: str, allowed_prefix: str | None = None) -> str:
    """Accept one read-only SQLite query and return it normalised.

    SELECT, UNION/INTERSECT/EXCEPT and CTEs are accepted. When ``allowed_prefix``
    is given, every table or view referenced must start with it (CTE names
    excepted). This is a friendly early check; the authoriser applied in
    ``execute_read_only_sql`` is what actually enforces the boundary.
    """
    cleaned = (sql or "").strip()
    if not cleaned:
        raise ValueError("SQL cannot be empty")

    try:
        statements = [s for s in parse(cleaned, read="sqlite") if s is not None]
    except SqlglotError as exc:
        raise ValueError(f"Invalid SQL: {exc}") from exc

    if len(statements) != 1:
        raise ValueError("Only a single SQL statement is allowed")

    parsed = statements[0]
    if not isinstance(parsed, exp.Query):
        raise ValueError("Only SELECT statements are allowed")

    if allowed_prefix:
        prefix = allowed_prefix.lower()
        cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE)}
        # The authoriser trusts reads made on behalf of an analysis view, and
        # SQLite reports a CTE's name the same way, so a CTE named like a view
        # could read any table.
        for cte_name in cte_names:
            if cte_name.startswith(prefix):
                raise ValueError(
                    f"CTE names may not start with '{allowed_prefix}' (found '{cte_name}')"
                )
        for table in parsed.find_all(exp.Table):
            name = table.name.lower()
            if not name:
                raise ValueError("Table-valued functions are not allowed")
            if table.db and table.db.lower() != "main":
                raise ValueError("Only the main database may be queried")
            # A schema-qualified name ("main.x") never refers to a CTE.
            is_cte = name in cte_names and not table.db
            if not is_cte and not name.startswith(prefix):
                raise ValueError(
                    f"Only the {allowed_prefix}* views may be queried (found '{table.name}')"
                )

    return parsed.sql(dialect="sqlite")


def _make_authorizer(prefix: str, view_names: frozenset[str]):
    """Build an sqlite3 authoriser that only lets analysis views be read.

    SQLite reports the view (or CTE) being expanded as ``source``. A CTE name
    is attacker-controlled, so only sources that are real analysis views count
    as trusted. Column-less reads (``col == ""``) are the row-existence probes
    SQLite makes for COUNT(*); they expose row counts but no column data.
    """
    prefix = prefix.lower()

    def authorizer(action, arg1, arg2, db_name, source):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_DENY if (arg2 or "").lower() in _DENIED_FUNCTIONS else sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if (arg1 or "").lower().startswith(prefix):
                return sqlite3.SQLITE_OK
            if source is not None and source.lower() in view_names:
                return sqlite3.SQLITE_OK
            if source is None and not arg2:
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorizer


@contextmanager
def _restricted(conn: sqlite3.Connection, prefix: str, timeout: float) -> Iterator[None]:
    """Temporarily make ``conn`` read-only, view-restricted and time-limited."""
    view_names = frozenset(
        row[0].lower()
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall()
        if row[0].lower().startswith(prefix.lower())
    )
    previous = conn.execute("PRAGMA query_only").fetchone()[0]
    conn.execute("PRAGMA query_only = ON")
    deadline = time.monotonic() + timeout
    conn.set_authorizer(_make_authorizer(prefix, view_names))
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    previous_length = conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
    try:
        yield
    finally:
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous_length)
        conn.set_progress_handler(None, 0)
        conn.set_authorizer(None)
        conn.execute(f"PRAGMA query_only = {int(previous)}")


def execute_read_only_sql(
    conn: sqlite3.Connection,
    sql: str,
    row_limit: int = 100,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> QueryResult:
    """Run a validated query against the analysis views only.

    The connection is made read-only for the duration of the call, only
    ``analysis_*`` views may be read, and long-running queries are aborted.
    ``truncated`` is True when the query had more rows than ``row_limit``.
    """
    validated_sql = validate_select_sql(sql, ANALYSIS_PREFIX)
    # A negative LIMIT means "no limit" in SQLite, so clamp explicitly.
    limit = max(1, min(int(row_limit), MAX_ROW_LIMIT))
    # Fetch one extra row to tell the caller whether the result was cut off.
    limited_sql = f"SELECT * FROM ({validated_sql}) LIMIT {limit + 1}"

    try:
        with _restricted(conn, ANALYSIS_PREFIX, timeout):
            cursor = conn.execute(limited_sql)
            columns = [d[0] for d in cursor.description]
            rows = [tuple(row) for row in cursor.fetchall()]
    except sqlite3.DatabaseError as exc:
        message = str(exc).lower()
        if "not authorized" in message or "prohibited" in message:
            raise ValueError(f"Query uses objects outside the {ANALYSIS_PREFIX}* views") from exc
        if "interrupted" in message:
            raise ValueError(f"Query exceeded the {timeout:g} second limit") from exc
        if "too big" in message:
            raise ValueError("Query built a value larger than the size limit") from exc
        raise
    return QueryResult(columns, rows[:limit], truncated=len(rows) > limit)
