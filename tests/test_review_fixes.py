"""Regression tests for the SQL guard, LLM, ingestion and schema fixes.

All data is invented and built inline, so these run on a fresh clone.
"""

import sqlite3
from types import SimpleNamespace

import pytest
from openai import APIConnectionError, AuthenticationError
from tenacity import wait_none

from agent import llm
from agent.audit import ask_with_audit, log_query
from agent.sql_guard import (
    ANALYSIS_PREFIX,
    execute_read_only_sql,
    validate_select_sql,
)
try:  # newer openai releases use httpx2, older ones httpx
    import httpx2 as http
except ImportError:  # pragma: no cover
    import httpx as http

from normalise import (
    SchemaVersionError,
    get_db_connection,
    ingest_file,
    init_db,
    parse_cited_reference,
    split_address,
)


def wos(ut, *, au=("Smith, J",), af=None, extra=(), da="2026-01-01"):
    lines = ["PT J"]
    lines += [f"AU {a}" for a in au]
    lines += [f"AF {a}" for a in (af or ())]
    lines += ["TI A title", "SO TEST JOURNAL", "DT Article", "PY 2020"]
    lines += list(extra)
    lines += [f"UT {ut}", f"DA {da}", "ER", ""]
    return "\n".join(lines)


@pytest.fixture
def conn():
    c = get_db_connection(":memory:")
    init_db(c)
    yield c
    c.close()


def rows(conn, sql, params=()):
    return [tuple(r) for r in conn.execute(sql, params)]


# --- SQL guard ------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "WITH querylog AS (SELECT 1), analysis_documents AS "
    "(SELECT question FROM main.querylog) SELECT * FROM analysis_documents",
    "WITH document AS (SELECT 1), analysis_x AS "
    "(SELECT abstract FROM main.document) SELECT * FROM analysis_x",
    "WITH querylog AS (SELECT 1) SELECT * FROM main.querylog",
])
def test_ctes_cannot_impersonate_views_or_hide_base_tables(conn, sql):
    log_query(conn, "SECRET", "ok", sql="SELECT 1")
    with pytest.raises(ValueError):
        validate_select_sql(sql, ANALYSIS_PREFIX)
    with pytest.raises(ValueError):
        execute_read_only_sql(conn, sql)


def test_plain_ctes_still_work(conn):
    ingest_file(conn, wos("WOS:A"), "a.txt")
    result = execute_read_only_sql(
        conn,
        "WITH d AS (SELECT * FROM analysis_documents) SELECT COUNT(*) FROM d",
    )
    assert result.rows == [(1,)]


def test_huge_values_are_refused_and_limit_is_restored(conn):
    with pytest.raises(ValueError, match="size limit"):
        execute_read_only_sql(conn, "SELECT length(randomblob(900000000))")
    big = conn.execute("SELECT length(randomblob(20000000))").fetchone()[0]
    assert big == 20_000_000


def test_truncation_is_reported(conn):
    ingest_file(conn, wos("WOS:A") + wos("WOS:B") + wos("WOS:C"), "a.txt")
    cut = execute_read_only_sql(
        conn, "SELECT ut FROM analysis_documents", row_limit=2)
    whole = execute_read_only_sql(
        conn, "SELECT ut FROM analysis_documents", row_limit=3)
    assert (len(cut.rows), cut.truncated) == (2, True)
    assert (len(whole.rows), whole.truncated) == (3, False)


# --- LLM ------------------------------------------------------------------

def fake_client(replies, calls):
    def create(**kwargs):
        calls.append(kwargs)
        reply = replies[min(len(calls), len(replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=reply))])
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(llm._complete.retry, "wait", wait_none())


@pytest.mark.parametrize("reply, expected", [
    ("Here is the query:\n```sql\nSELECT 1\n```\nHope that helps.",
     "SELECT 1"),
    ("```\nSELECT 2\n```", "SELECT 2"),
    ("SELECT 3", "SELECT 3"),
    (None, ""),
])
def test_extract_sql(reply, expected):
    assert llm.extract_sql(reply) == expected


def test_invalid_sql_fails_once_with_its_real_message(conn, monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "get_client", lambda **k: fake_client(
        ["SELECT * FROM Document"], calls))
    with pytest.raises(ValueError, match="analysis_"):
        ask_with_audit(conn, "q", api_key="k", model="m")
    assert len(calls) == 1
    error = conn.execute("SELECT error FROM QueryLog").fetchone()[0]
    assert error.startswith("ValueError: Only the analysis_")


def test_auth_errors_are_not_retried(conn, monkeypatch, no_wait):
    request = http.Request("POST", "https://ai.example/v1")
    response = http.Response(401, request=request)
    error = AuthenticationError("bad key", response=response, body=None)
    calls = []
    monkeypatch.setattr(llm, "get_client", lambda **k: fake_client(
        [error], calls))
    with pytest.raises(AuthenticationError):
        ask_with_audit(conn, "q", api_key="k", model="m")
    assert len(calls) == 1


def test_connection_errors_are_retried_then_succeed(conn, monkeypatch,
                                                    no_wait):
    request = http.Request("POST", "https://ai.example/v1")
    calls = []
    monkeypatch.setattr(llm, "get_client", lambda **k: fake_client(
        [APIConnectionError(request=request),
         "SELECT COUNT(*) FROM analysis_documents"], calls))
    answer = ask_with_audit(conn, "q", api_key="k", model="m")
    assert len(calls) == 2
    assert answer.result.rows == [(0,)]


def test_connection_errors_surface_unwrapped(conn, monkeypatch, no_wait):
    request = http.Request("POST", "https://ai.example/v1")
    calls = []
    monkeypatch.setattr(llm, "get_client", lambda **k: fake_client(
        [APIConnectionError(request=request)], calls))
    with pytest.raises(APIConnectionError):
        ask_with_audit(conn, "q", api_key="k", model="m")
    assert len(calls) == 3


def test_schema_context_has_notes_and_values(conn):
    ingest_file(conn, wos("WOS:A", extra=(
        "C1 [Smith, J] Univ X, Dept Y, Boston, MA 02115 USA.",)), "a.txt")
    context = llm.build_schema_context(conn)
    assert "VIEW analysis_cited_references(" in context
    assert "COUNT(DISTINCT document_id)" in context
    assert "doc_type values: article" in context
    assert "country values: USA" in context


# --- ingestion: new fields ------------------------------------------------

def test_citations_categories_references_and_countries(conn):
    content = wos("WOS:A", au=("Smith, J", "Lee, K"),
                  af=("Smith, Jane", "Lee, Kim"), extra=(
        "C1 [Smith, Jane] Univ Example, Dept Econ, Sydney, NSW, Australia.",
        "   [Lee, Kim] Harvard Univ, Cambridge, MA 02138 USA.",
        "CR Marlowe J, 2009, J APPL STUD, V6, P210, DOI 10.9999/JAS.2009.006",
        "   [Anonymous], 2010, Statistical Yearbook",
        "   Bai X, 2003, PAC ECON REC, V46, P1",
        "TC 14",
        "Z9 15",
        "WC Economics; Political Science",
        "SC Business & Economics",
    ))
    ingest_file(conn, content, "a.txt")
    assert rows(conn, "SELECT times_cited, times_cited_all_db "
                "FROM analysis_documents") == [(14, 15)]
    assert rows(conn, "SELECT category_type, category FROM "
                "analysis_document_categories ORDER BY 1, 2") == [
        ("SC", "Business & Economics"),
        ("WC", "Economics"), ("WC", "Political Science")]
    assert rows(conn, "SELECT ref_seq, cited_first_author, cited_year, "
                "cited_source, cited_doi FROM analysis_cited_references "
                "ORDER BY ref_seq") == [
        (1, "Marlowe J", 2009, "J APPL STUD", "10.9999/jas.2009.006"),
        (2, "[Anonymous]", 2010, "Statistical Yearbook", None),
        (3, "Bai X", 2003, "PAC ECON REC", None)]
    assert rows(conn, "SELECT author_seq, organisation, country FROM "
                "analysis_affiliations ORDER BY author_seq") == [
        (1, "Univ Example", "Australia"), (2, "Harvard Univ", "USA")]


@pytest.mark.parametrize("address, expected", [
    ("Univ X, Dept Y, Beijing 100871, Peoples R China.",
     ("Univ X", "Peoples R China")),
    ("Univ X, New York, NY 10027 USA", ("Univ X", "USA")),
    ("Univ X", ("Univ X", None)),
])
def test_split_address(address, expected):
    assert split_address(address) == expected


def test_cited_reference_with_bracketed_doi():
    ref = parse_cited_reference(
        "Ito H, 1998, PAC ECON REV, V4, P1, DOI [10.1/A, 10.1/B]")
    assert ref["cited_doi"] == "10.1/a"


def test_newer_export_replaces_categories_and_references(conn):
    ingest_file(conn, wos("WOS:A", extra=("WC Economics", "CR Old R, 2000, J",
                                          "TC 1")), "a.txt")
    ingest_file(conn, wos("WOS:A", da="2026-06-01", extra=(
        "WC History", "CR New R, 2010, J", "TC 5")), "b.txt")
    assert rows(conn, "SELECT category FROM analysis_document_categories") \
        == [("History",)]
    assert rows(conn, "SELECT cited_first_author FROM "
                "analysis_cited_references") == [("New R",)]
    assert rows(conn, "SELECT times_cited FROM analysis_documents") == [(5,)]


# --- ingestion: fixes -----------------------------------------------------

def test_export_date_comes_from_the_file(conn):
    ingest_file(conn, wos("WOS:A", da="2026-03-04")
                + wos("WOS:B", da="2026-03-05"), "a.txt")
    assert rows(conn, "SELECT export_date FROM IngestFile") == [
        ("2026-03-05",)]


@pytest.mark.parametrize("content, message", [
    ("PT\tAU\tTI\tUT\nJ\tSmith, J\tA paper\tWOS:1\n", "tab-delimited"),
    ("Just some text\n", "No Web of Science records"),
    ("", "No Web of Science records"),
])
def test_unrecognised_files_are_rejected_and_not_recorded(conn, content,
                                                          message):
    with pytest.raises(ValueError, match=message):
        ingest_file(conn, content, "savedrecs.txt")
    assert rows(conn, "SELECT COUNT(*) FROM IngestFile") == [(0,)]


def test_reimport_is_reported_as_already_imported(conn):
    content = wos("WOS:A")
    assert not ingest_file(conn, content, "a.txt",
                           return_summary=True).already_imported
    assert ingest_file(conn, content, "b.txt",
                       return_summary=True).already_imported


def test_flags_are_not_repeated_on_re_export(conn):
    no_year = "PT J\nTI T\nSO J\nDT Article\nUT WOS:NY\nDA {}\nER\n"
    ingest_file(conn, no_year.format("2026-01-01"), "a.txt")
    summary = ingest_file(conn, no_year.format("2026-02-01"), "b.txt",
                          return_summary=True)
    assert summary.flagged == 1
    assert rows(conn, "SELECT ut, reason, filename FROM FlaggedRecord") == [
        ("WOS:NY", "Missing year", "a.txt")]


def test_failed_import_rolls_back_completely(conn, monkeypatch):
    import normalise

    def boom(ref):
        raise RuntimeError("disk on fire")

    content = wos("WOS:A", extra=("CR X, 2000, J",))
    monkeypatch.setattr(normalise, "parse_cited_reference", boom)
    with pytest.raises(RuntimeError):
        ingest_file(conn, content, "a.txt")
    log_query(conn, "q", "ok", sql="SELECT 1")  # commits the connection
    assert rows(conn, "SELECT COUNT(*) FROM IngestFile") == [(0,)]
    assert rows(conn, "SELECT COUNT(*) FROM Document") == [(0,)]

    monkeypatch.undo()
    assert ingest_file(conn, content, "a.txt") == 1


def test_repeated_keyword_in_one_field_is_stored_once(conn):
    ingest_file(conn, wos("WOS:A", extra=(
        "DE Profit rate; profit-rate; Capital", "ID PROFIT RATE")), "a.txt")
    assert rows(conn, "SELECT keyword_norm, keyword_type FROM "
                "analysis_document_keywords ORDER BY 1, 2") == [
        ("capital", "DE"), ("profit rate", "DE"), ("profit rate", "ID")]


# --- author identity ------------------------------------------------------

def author_ids(conn):
    return dict(rows(conn, "SELECT ut || '#' || author_seq, author_id "
                     "FROM analysis_authorships"))


def test_same_initials_different_people_are_not_merged(conn):
    ingest_file(conn, wos("WOS:A", af=("Smith, John",))
                + wos("WOS:B", af=("Smith, Jane",)), "a.txt")
    ids = author_ids(conn)
    assert ids["WOS:A#1"] != ids["WOS:B#1"]


def test_orcid_links_differently_spelt_names(conn):
    ingest_file(conn, wos("WOS:A", af=("Smith, John",), extra=(
        "OI Smith, John/0000-0002-1825-0097",))
        + wos("WOS:B", au=("Smith, JA",), af=("Smith, John A.",), extra=(
            "OI Smith, John A./0000-0002-1825-0097",)), "a.txt")
    ids = author_ids(conn)
    assert ids["WOS:A#1"] == ids["WOS:B#1"]
    assert rows(conn, "SELECT DISTINCT match_method FROM "
                "analysis_authorships") == [("orcid",)]


def test_malformed_orcid_falls_back_to_full_name(conn):
    ingest_file(conn, wos("WOS:A", af=("Smith, John",), extra=(
        "OI Smith, John/not-an-orcid",)), "a.txt")
    assert rows(conn, "SELECT name_key, orcid, match_method FROM "
                "analysis_authorships") == [
        ("SMITH JOHN", "not-an-orcid", "name_only")]


def test_repeated_name_in_one_paper_is_not_shared_across_papers(conn):
    ingest_file(conn, wos("WOS:A", au=("Wang, Y", "Wang, Y"))
                + wos("WOS:B", au=("Zhao, Q", "Wang, Y", "Wang, Y")),
                "a.txt")
    ids = author_ids(conn)
    assert ids["WOS:A#1"] == ids["WOS:B#2"]  # first Wang Y in each paper
    assert ids["WOS:A#2"] != ids["WOS:B#3"]  # the repeats stay separate
    assert len(set(ids.values())) == 4


# --- schema upgrade -------------------------------------------------------

def old_database(with_document):
    c = get_db_connection(":memory:")
    c.executescript("""
        CREATE TABLE Document (id INTEGER PRIMARY KEY, ut TEXT) STRICT;
        CREATE TABLE QueryLog (id INTEGER PRIMARY KEY, question TEXT);
        INSERT INTO QueryLog (question) VALUES ('kept');
    """)
    if with_document:
        c.execute("INSERT INTO Document (ut) VALUES ('WOS:OLD')")
    c.commit()
    return c


def test_old_database_with_records_must_be_rebuilt():
    c = old_database(with_document=True)
    with pytest.raises(SchemaVersionError, match="re-import"):
        init_db(c)
    assert rows(c, "SELECT ut FROM Document") == [("WOS:OLD",)]
    c.close()


def test_old_empty_database_is_upgraded_and_keeps_its_log():
    c = old_database(with_document=False)
    init_db(c)
    init_db(c)  # idempotent
    assert rows(c, "SELECT question FROM QueryLog") == [("kept",)]
    assert ingest_file(c, wos("WOS:A", extra=("TC 3",)), "a.txt") == 1
    assert rows(c, "PRAGMA user_version") == [(3,)]
    c.close()


def test_new_database_reports_current_version(conn):
    assert rows(conn, "PRAGMA user_version") == [(3,)]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO Authorship (document_id, author_id, author_seq, "
            "raw_author_string, match_method) VALUES (1, 1, 1, 'x', 'name_key')")
