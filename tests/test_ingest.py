import pytest
from normalise import get_db_connection, init_db, find_matching_author_seq

def test_orcid_edge_cases():
    authors = [
        {"author_seq": 1, "raw_author_string": "Ferreira-Aldana, Victor M."},
        {"author_seq": 2, "raw_author_string": "Pellegrino, Marco Valente"},
        {"author_seq": 3, "raw_author_string": "Andreou, Konstantin"},
        {"author_seq": 4, "raw_author_string": "Han, Seo B."},
        {"author_seq": 5, "raw_author_string": "Okan, Ö."}
    ]
    
    assert find_matching_author_seq("Ferreira Aldana, Victor", authors) == 1
    assert find_matching_author_seq("Valente Pellegrino, Marco", authors) == 2
    assert find_matching_author_seq("Andreou, Professor Konstantin", authors) == 3
    assert find_matching_author_seq("Han, Seo Bin", authors) == 4
    assert find_matching_author_seq("Okan, Ozge", authors) == 5

def test_synthetic_ea_and_flagged(temp_db_path, ingest_file_func):
    conn = get_db_connection(temp_db_path)
    init_db(conn)
    
    rec1 = """PT J
TI Test EA Only
SO TEST JOURNAL
DT Article
EA MAR 2022
UT WOS:SYNTHETIC001
DA 2025-01-01
ER
"""
    ingest_file_func(conn, rec1, "file1.txt")
    cursor = conn.cursor()
    cursor.execute("SELECT year, year_source FROM Document WHERE ut = 'WOS:SYNTHETIC001'")
    row = cursor.fetchone()
    assert row["year"] == 2022
    assert row["year_source"] == "EA"
    conn.close()

def test_pd_is_not_year_fallback_and_content_hash(temp_db_path, ingest_file_func):
    conn = get_db_connection(temp_db_path)
    init_db(conn)
    record = """PT J
TI Test PD Fallback
SO TEST JOURNAL
DT Article
PD MAY 2021
UT WOS:SYNTHETIC002
DA 2025-01-01
ER
"""

    first_summary = ingest_file_func(conn, record, "first.txt", return_summary=True)
    assert first_summary.rows_read == 1
    assert first_summary.added == 1
    assert first_summary.duplicates_merged == 0
    assert first_summary.flagged == 1
    assert ingest_file_func(conn, record, "renamed.txt") == 0

    cursor = conn.cursor()
    cursor.execute("SELECT year, year_source FROM Document WHERE ut = 'WOS:SYNTHETIC002'")
    assert tuple(cursor.fetchone()) == (None, None)
    cursor.execute("SELECT COUNT(*) FROM IngestFile")
    assert cursor.fetchone()[0] == 1
    conn.close()

def test_same_initial_authors_keep_positions(temp_db_path, ingest_file_func):
    conn = get_db_connection(temp_db_path)
    init_db(conn)
    record = """PT J
TI Same Initial Authors
SO TEST JOURNAL
DT Article
AU Wang J
AU Wang J
AF Wang, Jian
AF Wang, Jun
UT WOS:SYNTHETIC003
DA 2025-01-01
ER
"""

    assert ingest_file_func(conn, record, "collision.txt") == 1
    cursor = conn.cursor()
    cursor.execute("""
        SELECT a.author_seq, au.name_key
        FROM Authorship a
        JOIN Author au ON au.id = a.author_id
        JOIN Document d ON d.id = a.document_id
        WHERE d.ut = 'WOS:SYNTHETIC003'
        ORDER BY a.author_seq
    """)
    # Keys come from AF, so the two Wangs are different authors.
    assert [tuple(row) for row in cursor.fetchall()] == [(1, "WANG JIAN"), (2, "WANG JUN")]
    conn.close()