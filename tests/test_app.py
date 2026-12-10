from normalise import IngestSummary, get_db_connection, init_db

from app import ingest_uploaded_wos


def test_ingest_uploaded_wos_decodes_utf8_bom_and_forwards_content(monkeypatch):
    calls = []
    expected_summary = IngestSummary(rows_read=1, added=1, duplicates_merged=0, flagged=0)

    def fake_ingest_file(conn, content, filename, return_summary):
        calls.append((conn, content, filename, return_summary))
        return expected_summary

    monkeypatch.setattr("app.ingest_file", fake_ingest_file)

    summary = ingest_uploaded_wos("db", "export.txt", "TI Sample\nER\n".encode("utf-8-sig"))

    assert summary == expected_summary
    assert calls == [("db", "TI Sample\nER\n", "export.txt", True)]


def test_ingest_uploaded_wos_imports_a_record(tmp_path):
    conn = get_db_connection(str(tmp_path / "upload.db"))
    init_db(conn)
    record = """PT J
TI Uploaded Paper
SO TEST JOURNAL
DT Article
AU Smith J
AF Smith, Jane
UT WOS:UPLOADTEST
PY 2024
ER
"""

    summary = ingest_uploaded_wos(conn, "export.txt", record.encode("utf-8-sig"))

    assert summary.added == 1
    assert conn.execute("SELECT title FROM Document WHERE ut = 'WOS:UPLOADTEST'").fetchone()[0] == "Uploaded Paper"
    conn.close()