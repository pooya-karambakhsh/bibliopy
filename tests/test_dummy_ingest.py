"""Regression tests on the invented export in tests/fixtures/dummy_wos.txt.

Each record in the fixture exists for a case named in a comment below
(DUMMY0001 is written as 0001). Expected values were derived by hand from
the fixture, not copied from the code's output.
"""

import pytest

from normalise import get_db_connection, ingest_file, init_db


def rows(conn, sql, params=()):
    return [tuple(r) for r in conn.execute(sql, params)]


def scalar(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()[0]


def author_of(conn, ut, seq):
    return scalar(conn, "SELECT author_id FROM analysis_authorships "
                  "WHERE ut = ? AND author_seq = ?", (f"WOS:DUMMY{ut}", seq))


# --- import summary -------------------------------------------------------

def test_import_summary(dummy_text):
    conn = get_db_connection(":memory:")
    init_db(conn)
    s = ingest_file(conn, dummy_text, "dummy_wos.txt", return_summary=True)
    # 27 records: 25 unique UTs, a repeat of 0005, and one with no UT.
    assert (s.rows_read, s.added, s.duplicates_merged, s.skipped) == (
        27, 25, 1, 1)
    assert s.flagged == 2  # the missing UT, and 0025 (PD only, no year)
    assert ingest_file(conn, dummy_text, "renamed.txt",
                       return_summary=True).already_imported
    conn.close()


def test_flagged_records(dummy_conn):
    assert sorted(rows(dummy_conn, "SELECT ut, reason FROM FlaggedRecord")) \
        == [("(missing)", "Missing UT: A record without an accession number"),
            ("WOS:DUMMY0025", "Missing year")]


def test_counts(dummy_conn):
    assert scalar(dummy_conn, "SELECT COUNT(*) FROM Authorship") == 31
    assert scalar(dummy_conn, "SELECT COUNT(*) FROM Author") == 22
    # 0002, 0015, 0016, 0021 and 0022.
    assert scalar(dummy_conn, "SELECT SUM(is_co_authored) "
                  "FROM analysis_documents") == 5
    assert scalar(dummy_conn, "SELECT COUNT(*) FROM analysis_documents "
                  "WHERE total_authors = 3") == 1  # 0021


def raw_author_counts(text):
    """AU lines per UT, counted straight from the export text.

    Deliberately independent of normalise.parse_wos_plaintext, so the
    ingested author counts are checked against the file, not against the
    parser that produced them.
    """
    counts = {}
    for record in text.split("\nER\n"):
        lines = record.splitlines()
        ut = next((ln[3:].strip() for ln in lines if ln.startswith("UT ")), None)
        if not ut:
            continue
        n, in_au = 0, False
        for ln in lines:
            if ln.startswith("AU "):
                in_au, n = True, n + 1
            elif in_au and ln.startswith("   "):
                n += 1
            else:
                in_au = False
        counts[ut] = n
    return counts


def test_every_record_has_its_raw_author_count(dummy_conn, dummy_text):
    expected = raw_author_counts(dummy_text)
    stored = dict(rows(dummy_conn,
                       "SELECT ut, total_authors FROM analysis_documents"))
    assert len(stored) == 25
    assert stored == expected


# --- author identity ------------------------------------------------------

def test_orcid_links_spellings_and_bridges_a_record_without_one(dummy_conn):
    # 0001 has the ORCID; 0003 spells the name "Mira A." with the same
    # ORCID; 0002 has no ORCID but the same full name and organisation.
    alder = {author_of(dummy_conn, ut, 1) for ut in ("0001", "0002", "0003")}
    assert len(alder) == 1
    assert scalar(dummy_conn, "SELECT name_key FROM Author WHERE id = ?",
                  (alder.pop(),)) == "ORCID:0000-0001-0000-0001"


def test_same_initials_are_different_people(dummy_conn):
    # AU "Smith, J" is Jane at Univ Exemplar (0002, 0004) and John at
    # Inst Placeholder Res (0005).
    jane = author_of(dummy_conn, "0004", 1)
    assert author_of(dummy_conn, "0002", 2) == jane
    assert author_of(dummy_conn, "0005", 1) != jane


def test_same_full_name_at_different_organisations_is_two_people(dummy_conn):
    assert author_of(dummy_conn, "0006", 1) != author_of(dummy_conn, "0007", 1)


def test_organisations_chain_through_a_shared_record(dummy_conn):
    # Castellano is at Univ Placeholder (0008) and Univ Notional (0009);
    # 0010 lists both, which links all three.
    ids = {author_of(dummy_conn, ut, 1) for ut in ("0008", "0009", "0010")}
    assert len(ids) == 1


def test_different_orcids_with_one_name_stay_apart(dummy_conn):
    # Two Wang, Jians with different ORCIDs (0012, 0013). 0014 has no ORCID
    # and shares Univ Ficticia with 0013 only.
    assert author_of(dummy_conn, "0012", 1) != author_of(dummy_conn, "0013", 1)
    assert author_of(dummy_conn, "0014", 1) == author_of(dummy_conn, "0013", 1)


def test_two_authors_of_one_paper_are_never_merged(dummy_conn):
    assert author_of(dummy_conn, "0015", 1) != author_of(dummy_conn, "0015", 2)


@pytest.mark.parametrize("ut, joins", [
    ("0017", ("0016", 1)),  # only one Lee, Kim exists, so the review joins
    ("0018", None),         # two Brown, Alexes exist, so it stays apart
])
def test_records_without_orcid_or_organisation(dummy_conn, ut, joins):
    author = author_of(dummy_conn, ut, 1)
    if joins:
        assert author == author_of(dummy_conn, *joins)
    else:
        assert scalar(dummy_conn, "SELECT COUNT(*) FROM Authorship "
                      "WHERE author_id = ?", (author,)) == 1


def test_records_without_anchors_are_grouped_by_name(dummy_conn):
    # Nguyen, Thanh only appears without ORCID or address (0019, 0020).
    assert author_of(dummy_conn, "0019", 1) == author_of(dummy_conn, "0020", 1)


def test_accents_are_folded_and_scripts_kept(dummy_conn):
    # "Müller, Hans" (0016) and "Muller, Hans" (0021), same organisation.
    assert author_of(dummy_conn, "0016", 2) == author_of(dummy_conn, "0021", 2)
    keys = {r[0] for r in dummy_conn.execute("SELECT name_key FROM Author")}
    assert {"王 伟 @ univ ficticia", "OBRIEN PAT @ univ exemplar"} <= keys


def test_match_method_records_the_evidence(dummy_conn):
    methods = dict(rows(dummy_conn, """
        SELECT substr(ut, 10) || '#' || author_seq, match_method
        FROM analysis_authorships WHERE ut IN
        ('WOS:DUMMY0001', 'WOS:DUMMY0002', 'WOS:DUMMY0017', 'WOS:DUMMY0023')
    """))
    assert methods == {
        "0001#1": "orcid", "0002#1": "name_org", "0002#2": "name_org",
        "0017#1": "name_only",
        "0023#1": "name_org",  # malformed ORCID is kept but not used
    }
    assert scalar(dummy_conn, "SELECT orcid FROM Authorship a JOIN Document d "
                  "ON d.id = a.document_id WHERE d.ut = 'WOS:DUMMY0023'") \
        == "0000-0000-BAD"


def test_identity_does_not_depend_on_import_order(dummy_text):
    # The parser skips FN, VR and EF lines wherever they are, so reversing
    # whole records is enough.
    chunks = dummy_text.split("\nER\n")[:-1]
    reordered = "".join(c.strip("\n") + "\nER\n\n" for c in reversed(chunks))
    assert reordered.count("\nER\n") == 27

    def groups(text):
        conn = get_db_connection(":memory:")
        init_db(conn)
        ingest_file(conn, text, "x.txt")
        result = {frozenset(r[0].split(",")) for r in conn.execute(
            "SELECT group_concat(ut || '#' || author_seq) "
            "FROM analysis_authorships GROUP BY author_id")}
        conn.close()
        return result

    assert groups(dummy_text) == groups(reordered)


# --- document types -------------------------------------------------------

def test_document_types(dummy_conn):
    assert dict(rows(dummy_conn, "SELECT doc_type, COUNT(*) FROM Document "
                     "GROUP BY 1")) == {
        "article": 13, "review": 2, "book_review": 3, "editorial": 2,
        "letter": 1, "correction": 1, "retraction": 1,
        "proceedings_paper": 1,  # 0005: DT is only "Proceedings Paper"
        "other": 1,              # 0014: Meeting Abstract
    }


@pytest.mark.parametrize("ut, expected", [
    ("0004", ("article", 0, 1, 0)),     # Article; Proceedings Paper
    ("0006", ("article", 1, 0, 0)),     # Article; Book Chapter
    ("0007", ("editorial", 1, 0, 0)),   # Editorial Material; Book Chapter
    ("0008", ("article", 0, 0, 1)),     # Article; Retracted Publication
    ("0022", ("review", 1, 0, 0)),      # Review; Book Chapter
    ("0024", ("retraction", 0, 0, 0)),  # a retraction notice, not retracted
])
def test_document_type_flags(dummy_conn, ut, expected):
    assert rows(dummy_conn, "SELECT doc_type, is_book_chapter, "
                "is_proceedings_paper, is_retracted FROM analysis_documents "
                "WHERE ut = ?", (f"WOS:DUMMY{ut}",)) == [expected]


# --- years ----------------------------------------------------------------

@pytest.mark.parametrize("ut, expected", [
    ("0001", (2015, "PY", None, 0)),
    ("0011", (2023, "EA", 2023, 1)),  # early access, no PY
    ("0012", (2024, "PY", 2023, 0)),  # early access year differs from PY
    ("0025", (None, None, None, 0)),  # PD only is not a year source
])
def test_years(dummy_conn, ut, expected):
    assert rows(dummy_conn, "SELECT year, year_source, early_access_year, "
                "is_early_access FROM Document WHERE ut = ?",
                (f"WOS:DUMMY{ut}",)) == [expected]


# --- keywords, references, affiliations, categories -----------------------

def test_keywords(dummy_conn):
    counts = {r[0]: r[1:] for r in dummy_conn.execute(
        "SELECT keyword_norm, COUNT(*), COUNT(DISTINCT document_id) "
        "FROM analysis_document_keywords GROUP BY 1")}
    # "Profit rate" (DE and ID in 0001), "profit-rate" (0002), and
    # "Profit / Rate" wrapped over two lines (0003).
    assert counts["profit rate"] == (4, 3)
    assert counts["wage share"] == (2, 2)  # repeated in 0002, stored once
    assert counts["growth"] == (2, 2)


def test_cited_references(dummy_conn):
    counts = dict(rows(dummy_conn, "SELECT COALESCE(cited_doi, reference_raw)"
                       ", COUNT(*) FROM analysis_cited_references GROUP BY 1"))
    # 0001, 0002 (DOI in capitals), 0003 and 0016 cite the same work.
    assert counts["10.9999/jahs.2009.006"] == 4
    assert counts["10.9999/per.1998.004"] == 1  # first of a bracketed list
    assert counts["[Anonymous], 2010, Statistical Yearbook of Nowhere"] == 1


def test_affiliations_by_country(dummy_conn):
    counts = {r[0]: r[1:] for r in dummy_conn.execute(
        "SELECT country, COUNT(*), COUNT(DISTINCT document_id) "
        "FROM analysis_affiliations GROUP BY 1")}
    assert counts == {
        "Nowhere": (10, 7),
        "Peoples R China": (5, 4),
        "Faraway": (5, 5),
        "England": (3, 3),
        "Nolandia": (2, 2),
        "USA": (1, 1),  # "Springfield, IL 62701 USA"
        None: (1, 1),   # 0022: two unbracketed lines, kept as one row
    }


def test_bracketed_affiliations_link_to_their_author(dummy_conn):
    # 0010 lists two bracketed addresses for Castellano.
    assert rows(dummy_conn, "SELECT address_position, author_seq FROM "
                "analysis_affiliations WHERE ut = 'WOS:DUMMY0010' "
                "ORDER BY 1") == [(1, 1), (2, 1)]
    # 0002 has one bracket naming two authors: one address, two links.
    assert rows(dummy_conn, "SELECT address_position, author_seq FROM "
                "analysis_affiliations WHERE ut = 'WOS:DUMMY0002' "
                "ORDER BY 2") == [(1, 1), (1, 2)]


def test_orcids_are_matched_to_the_right_author(dummy_conn):
    assert rows(dummy_conn, "SELECT ut, author_seq, orcid FROM "
                "analysis_authorships WHERE orcid IS NOT NULL "
                "ORDER BY 1") == [
        ("WOS:DUMMY0001", 1, "0000-0001-0000-0001"),
        ("WOS:DUMMY0003", 1, "0000-0001-0000-0001"),
        ("WOS:DUMMY0012", 1, "0000-0002-0000-0001"),
        ("WOS:DUMMY0013", 1, "0000-0002-0000-0002"),
        ("WOS:DUMMY0023", 1, "0000-0000-BAD"),
    ]


def test_wrapped_address_lines_are_joined(dummy_conn):
    assert rows(dummy_conn, "SELECT DISTINCT address_raw FROM "
                "analysis_affiliations WHERE ut = 'WOS:DUMMY0002'") == [(
        "Univ Exemplar, Sch Social Sci, Exemplar City 10001, Nowhere.",)]


def test_citations_and_categories(dummy_conn):
    assert rows(dummy_conn, "SELECT ut, times_cited FROM analysis_documents "
                "ORDER BY times_cited DESC, ut LIMIT 2") == [
        ("WOS:DUMMY0003", 30), ("WOS:DUMMY0001", 14)]
    assert rows(dummy_conn, "SELECT category_type, category FROM "
                "analysis_document_categories WHERE ut = 'WOS:DUMMY0002' "
                "ORDER BY 1, 2") == [
        ("SC", "Business & Economics"), ("SC", "Government & Law"),
        ("WC", "Economics"), ("WC", "Political Science")]
