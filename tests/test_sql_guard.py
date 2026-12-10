import sqlite3

import pytest

from agent.sql_guard import (
    ANALYSIS_PREFIX,
    QueryResult,
    _restricted,
    execute_read_only_sql,
    validate_select_sql,
)


# --- validation -----------------------------------------------------------

def test_validate_allows_select_on_analysis_views():
    sql = "SELECT COUNT(*) AS n FROM analysis_documents"
    assert validate_select_sql(sql, ANALYSIS_PREFIX) == sql


def test_validate_without_prefix_does_not_check_table_names():
    sql = "SELECT COUNT(*) AS n FROM Document"
    assert validate_select_sql(sql) == sql


@pytest.mark.parametrize("sql", [
    "SELECT year FROM analysis_documents UNION SELECT year FROM analysis_documents",
    "SELECT year FROM analysis_documents INTERSECT SELECT year FROM analysis_documents",
    "WITH a AS (SELECT * FROM analysis_documents) SELECT COUNT(*) FROM a",
    "SELECT title FROM analysis_documents;",
])
def test_validate_allows_set_operations_ctes_and_trailing_semicolon(sql):
    validate_select_sql(sql, ANALYSIS_PREFIX)


def test_validate_rejects_non_select():
    with pytest.raises(ValueError, match="Only SELECT statements are allowed"):
        validate_select_sql("DELETE FROM Document")


def test_validate_rejects_multiple_statements():
    with pytest.raises(ValueError, match="single SQL statement"):
        validate_select_sql("SELECT 1; DROP TABLE Document")


def test_validate_rejects_empty():
    with pytest.raises(ValueError, match="cannot be empty"):
        validate_select_sql("   ")


@pytest.mark.parametrize("sql", [
    "SELECT * FROM Document",
    "SELECT name FROM sqlite_master",
    "SELECT * FROM pragma_table_info('Document')",
    "SELECT * FROM analysis_documents JOIN Document ON 1 = 1",
    "WITH a AS (SELECT * FROM Document) SELECT * FROM a",
])
def test_validate_rejects_objects_outside_the_analysis_views(sql):
    with pytest.raises(ValueError):
        validate_select_sql(sql, ANALYSIS_PREFIX)


# --- execution ------------------------------------------------------------

def test_execute_returns_column_names_and_rows(dummy_conn):
    result = execute_read_only_sql(
        dummy_conn, "SELECT ut, total_authors FROM analysis_documents ORDER BY ut", row_limit=2)
    assert isinstance(result, QueryResult)
    assert result.columns == ["ut", "total_authors"]
    assert result.rows == [("WOS:DUMMY0001", 1), ("WOS:DUMMY0002", 2)]


def test_single_column_results_keep_their_shape(dummy_conn):
    result = execute_read_only_sql(dummy_conn, "SELECT title FROM analysis_documents ORDER BY id", row_limit=1)
    assert result.columns == ["title"]
    # The title is wrapped over two lines in the export.
    assert result.rows == [("Wage shares and the profit rate in a small open economy",)]


def test_union_and_cte_queries_run(dummy_conn):
    union = execute_read_only_sql(
        dummy_conn,
        "SELECT year FROM analysis_documents WHERE year = 2020 "
        "UNION SELECT year FROM analysis_documents WHERE year = 2021 ORDER BY 1")
    assert union.rows == [(2020,), (2021,)]
    cte = execute_read_only_sql(
        dummy_conn, "WITH a AS (SELECT * FROM analysis_documents) SELECT COUNT(*) AS n FROM a")
    assert cte.rows == [(25,)]


def test_count_star_on_a_view_is_allowed(dummy_conn):
    assert execute_read_only_sql(dummy_conn, "SELECT COUNT(*) AS n FROM analysis_authorships").rows == [(31,)]


@pytest.mark.parametrize("limit", [-1, 0])
def test_non_positive_row_limits_cannot_remove_the_cap(dummy_conn, limit):
    result = execute_read_only_sql(dummy_conn, "SELECT * FROM analysis_documents", row_limit=limit)
    assert len(result.rows) == 1  # clamped to the minimum, not "unlimited"


def test_base_tables_are_rejected(dummy_conn):
    with pytest.raises(ValueError):
        execute_read_only_sql(dummy_conn, "SELECT * FROM Document")


@pytest.mark.parametrize("sql", [
    "SELECT * FROM Document",
    "SELECT name FROM sqlite_master",
    "SELECT * FROM pragma_table_info('Document')",
    "WITH a AS (SELECT * FROM Document) SELECT * FROM a",
    "SELECT * FROM (SELECT title FROM Document)",
    "SELECT load_extension('x')",
])
def test_authoriser_blocks_access_even_if_validation_is_bypassed(dummy_conn, sql):
    with pytest.raises(sqlite3.DatabaseError):
        with _restricted(dummy_conn, ANALYSIS_PREFIX, timeout=5):
            dummy_conn.execute(sql).fetchall()


def test_writes_are_blocked_inside_the_restricted_context(dummy_conn):
    with pytest.raises(sqlite3.DatabaseError):
        with _restricted(dummy_conn, ANALYSIS_PREFIX, timeout=5):
            dummy_conn.execute("INSERT INTO Source (name) VALUES ('x')")


def test_connection_is_restored_after_a_query(dummy_conn):
    execute_read_only_sql(dummy_conn, "SELECT COUNT(*) AS n FROM analysis_documents")
    dummy_conn.execute("INSERT INTO Source (name) VALUES ('writable again')")  # no error
    assert dummy_conn.execute("PRAGMA query_only").fetchone()[0] == 0


def test_connection_is_restored_after_a_blocked_query(dummy_conn):
    with pytest.raises(sqlite3.DatabaseError):
        with _restricted(dummy_conn, ANALYSIS_PREFIX, timeout=5):
            dummy_conn.execute("SELECT * FROM Document").fetchall()
    dummy_conn.execute("SELECT * FROM Document").fetchall()  # authoriser removed


def test_runaway_queries_are_interrupted(dummy_conn):
    runaway = (
        "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) "
        "SELECT COUNT(*) AS n FROM r"
    )
    with pytest.raises(ValueError, match="second limit"):
        execute_read_only_sql(dummy_conn, runaway, timeout=0.2)
