import csv
import io
import sqlite3

import pytest

from agent import audit
from agent.audit import (
    ask_with_audit,
    data_fingerprint,
    export_csv,
    list_queries,
    schema_hash,
)
from normalise import ingest_file

GOOD_SQL = "SELECT doc_type, COUNT(*) AS n FROM analysis_documents GROUP BY doc_type ORDER BY doc_type"


def fake_generate(sql):
    return lambda question, conn, model=None, api_key=None, base_url=None: sql


def last_log(conn):
    return dict(zip(
        [c[1] for c in conn.execute("PRAGMA table_info('QueryLog')")],
        conn.execute("SELECT * FROM QueryLog ORDER BY id DESC LIMIT 1").fetchone(),
    ))


def test_successful_query_is_logged(dummy_conn, monkeypatch):
    monkeypatch.setattr(audit, "generate_sql", fake_generate(GOOD_SQL))

    answer = ask_with_audit(
        dummy_conn, "How many documents are there by type?",
        api_key="sk-test-key", base_url="https://api.example.com/v1", model="test-model", row_limit=25,
    )

    assert answer.result.columns == ["doc_type", "n"]
    assert answer.result.rows == [
        ("article", 13), ("book_review", 3), ("correction", 1), ("editorial", 2),
        ("letter", 1), ("other", 1), ("proceedings_paper", 1), ("retraction", 1),
        ("review", 2),
    ]
    row = last_log(dummy_conn)
    assert row["id"] == answer.log_id
    assert row["status"] == "ok"
    assert row["question"] == "How many documents are there by type?"
    assert row["generated_sql"] == GOOD_SQL
    assert row["row_count"] == 9 and row["row_limit"] == 25
    assert row["model"] == "test-model"
    assert row["provider_host"] == "api.example.com"
    assert row["schema_hash"] == schema_hash(dummy_conn)
    assert row["data_fingerprint"] == data_fingerprint(dummy_conn)
    assert row["asked_at"].endswith("+00:00")
    assert "sk-test-key" not in " ".join(str(v) for v in row.values())


def test_failed_generation_is_logged_with_the_key_redacted(dummy_conn, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("Incorrect API key provided: sk-secret123")

    monkeypatch.setattr(audit, "generate_sql", boom)

    with pytest.raises(RuntimeError):
        ask_with_audit(dummy_conn, "anything", api_key="sk-secret123")

    row = last_log(dummy_conn)
    assert row["status"] == "error"
    assert row["generated_sql"] is None
    assert "sk-secret123" not in row["error"]
    assert "[redacted]" in row["error"]


def test_sql_rejected_by_the_guard_is_logged_with_the_sql(dummy_conn, monkeypatch):
    monkeypatch.setattr(audit, "generate_sql", fake_generate("SELECT * FROM Document"))

    with pytest.raises(ValueError):
        ask_with_audit(dummy_conn, "show me everything", api_key="k")

    row = last_log(dummy_conn)
    assert row["status"] == "error"
    assert row["generated_sql"] == "SELECT * FROM Document"
    assert "analysis_" in row["error"]


def test_a_logging_failure_does_not_hide_the_original_error(dummy_conn, monkeypatch):
    monkeypatch.setattr(audit, "generate_sql", fake_generate("SELECT * FROM Document"))

    def broken_log(*args, **kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(audit, "log_query", broken_log)

    with pytest.raises(ValueError, match="analysis_"):
        ask_with_audit(dummy_conn, "show me everything", api_key="k")


def test_log_is_append_only(dummy_conn, monkeypatch):
    monkeypatch.setattr(audit, "generate_sql", fake_generate(GOOD_SQL))
    ask_with_audit(dummy_conn, "q", api_key="k")

    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        dummy_conn.execute("UPDATE QueryLog SET question = 'edited'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        dummy_conn.execute("DELETE FROM QueryLog")


def test_generated_sql_cannot_read_the_log(dummy_conn, monkeypatch):
    monkeypatch.setattr(audit, "generate_sql", fake_generate("SELECT question FROM QueryLog"))
    with pytest.raises(ValueError):
        ask_with_audit(dummy_conn, "what has everyone asked?", api_key="k")


def test_fingerprint_tracks_imports_and_schema_hash_is_stable(dummy_conn):
    before_data, before_schema = data_fingerprint(dummy_conn), schema_hash(dummy_conn)
    ingest_file(dummy_conn, "PT J\nTI Extra\nSO J\nDT Article\nPY 2020\nUT WOS:EXTRA\nDA 2025-01-01\nER\n", "extra.txt")
    assert data_fingerprint(dummy_conn) != before_data
    assert schema_hash(dummy_conn) == before_schema


def test_history_is_newest_first_and_exports_to_csv(dummy_conn, monkeypatch):
    monkeypatch.setattr(audit, "generate_sql", fake_generate(GOOD_SQL))
    ask_with_audit(dummy_conn, "first question", api_key="k")
    ask_with_audit(dummy_conn, "=HYPERLINK(\"http://example.com\")", api_key="k")

    history = list_queries(dummy_conn, limit=10)
    assert [h["question"] for h in history][-1] == "first question"
    assert history[0]["id"] > history[1]["id"]

    rows = list(csv.DictReader(io.StringIO(export_csv(dummy_conn))))
    assert [r["question"] for r in rows][0] == "first question"          # oldest first
    assert rows[1]["question"].startswith("'=")                          # not a live formula
    assert set(rows[0]) >= {"asked_at", "question", "generated_sql", "schema_hash", "data_fingerprint"}
