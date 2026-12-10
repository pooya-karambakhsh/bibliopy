"""Regression tests for ingestion bugs found in review.

All data here is invented and built inline, so these run on a fresh clone.
"""

import sqlite3

import pytest

from normalise import (
    IngestSummary,
    generate_name_key_from_au,
    get_db_connection,
    ingest_file,
    init_db,
)


def record(ut, title="A title", da="2025-01-01", year="2020", authors=("Smith, J",)):
    lines = ["PT J"]
    lines += [f"AU {a}" for a in authors]
    lines += [f"TI {title}", "SO TEST JOURNAL", "DT Article"]
    if year:
        lines.append(f"PY {year}")
    if ut:
        lines.append(f"UT {ut}")
    lines += [f"DA {da}", "ER", ""]
    return "\n".join(lines)


@pytest.fixture
def conn():
    c = get_db_connection(":memory:")
    init_db(c)
    yield c
    c.close()


# --- filename reuse -------------------------------------------------------

def test_same_filename_with_new_content_is_recorded_and_not_reimported(conn):
    first = record("WOS:A1", "First export")
    second = record("WOS:B1", "Second export")

    assert ingest_file(conn, first, "savedrecs.txt") == 1
    assert ingest_file(conn, second, "savedrecs.txt") == 1
    assert conn.execute("SELECT COUNT(*) FROM IngestFile").fetchone()[0] == 2

    # Both contents are now known, so importing either again is skipped.
    assert ingest_file(conn, first, "savedrecs.txt") == 0
    assert ingest_file(conn, second, "savedrecs.txt") == 0
    assert conn.execute("SELECT COUNT(*) FROM Document").fetchone()[0] == 2


def test_legacy_database_with_unique_filename_is_migrated():
    conn = get_db_connection(":memory:")
    conn.execute(
        "CREATE TABLE IngestFile (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "filename TEXT UNIQUE NOT NULL, export_date TEXT) STRICT"
    )
    conn.execute("INSERT INTO IngestFile (filename, export_date) VALUES ('old.txt', '2025-07-18')")
    conn.commit()

    init_db(conn)
    init_db(conn)  # running it again must be harmless

    unique_columns = [
        [c[2] for c in conn.execute(f"PRAGMA index_info('{i[1]}')")]
        for i in conn.execute("PRAGMA index_list('IngestFile')") if i[2]
    ]
    assert ["filename"] not in unique_columns
    assert conn.execute("SELECT filename, export_date FROM IngestFile").fetchall()[0][:] == ("old.txt", "2025-07-18")

    assert ingest_file(conn, record("WOS:A1", "One"), "savedrecs.txt") == 1
    assert ingest_file(conn, record("WOS:B1", "Two"), "savedrecs.txt") == 1
    conn.close()


# --- import summary -------------------------------------------------------

def test_records_without_a_ut_are_skipped_and_flagged(conn):
    content = record("WOS:A1") + record(None, "No identifier here")
    summary = ingest_file(conn, content, "export.txt", return_summary=True)

    assert summary.rows_read == 2
    assert summary.added == 1
    assert summary.skipped == 1
    assert summary.duplicates_merged == 0
    assert summary.flagged == 1
    flagged = conn.execute("SELECT ut, reason FROM FlaggedRecord").fetchall()
    assert [tuple(r) for r in flagged] == [("(missing)", "Missing UT: No identifier here")]


def test_every_record_is_accounted_for_in_the_summary(conn):
    first = record("WOS:A1", "Original", da="2025-01-01") + record("WOS:A1", "Original", da="2025-01-01") \
        + record(None, "No identifier")
    s1 = ingest_file(conn, first, "one.txt", return_summary=True)
    assert (s1.added, s1.duplicates_merged, s1.skipped, s1.updated) == (1, 1, 1, 0)

    newer = record("WOS:A1", "Original, corrected", da="2025-06-01") + record("WOS:B1", "Brand new")
    s2 = ingest_file(conn, newer, "two.txt", return_summary=True)
    assert (s2.added, s2.updated, s2.duplicates_merged, s2.skipped) == (1, 1, 0, 0)
    assert conn.execute("SELECT title FROM Document WHERE ut = 'WOS:A1'").fetchone()[0] == "Original, corrected"

    for s in (s1, s2):
        assert s.rows_read == s.added + s.updated + s.duplicates_merged + s.skipped


def test_plain_return_value_counts_added_and_updated(conn):
    assert ingest_file(conn, record("WOS:A1", da="2025-01-01"), "one.txt") == 1
    assert ingest_file(conn, record("WOS:A1", "Changed", da="2025-06-01"), "two.txt") == 1
    assert ingest_file(conn, record("WOS:A1", "Changed", da="2025-06-01") + "\n", "three.txt") == 0


def test_summary_defaults_keep_old_call_sites_working():
    assert IngestSummary(1, 1, 0, 0) == IngestSummary(1, 1, 0, 0, updated=0, skipped=0)


# --- author name keys -----------------------------------------------------

@pytest.mark.parametrize("name, expected", [
    ("Okan, Ö.", "OKAN O"),
    ("Müller, Hans", "MULLER HANS"),
    ("Smith-Jones, A", "SMITH JONES A"),
    ("Andreou, Professor Konstantin", "ANDREOU KONSTANTIN"),
    ("O’Brien, P", "OBRIEN P"),  # a curly apostrophe must not add a token
])
def test_latin_name_keys_are_unchanged(name, expected):
    assert generate_name_key_from_au(name) == expected


def test_non_latin_names_no_longer_collapse_to_an_empty_key():
    assert generate_name_key_from_au("王, 伟") == "王 伟"
    assert generate_name_key_from_au("李, 娜") == "李 娜"
    assert generate_name_key_from_au("王, 伟") != generate_name_key_from_au("李, 娜")
    assert generate_name_key_from_au("Wang, 伟") == "WANG 伟"


def test_non_latin_authors_stay_distinct_in_the_database(conn):
    content = record("WOS:A1", authors=("王, 伟", "李, 娜"))
    ingest_file(conn, content, "export.txt")
    keys = sorted(r[0] for r in conn.execute("SELECT name_key FROM Author"))
    assert keys == ["李 娜", "王 伟"]
