import sqlite3
import re
import logging
import unicodedata
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

assert sqlite3.sqlite_version_info >= (3, 37, 0), f"SQLite 3.37+ required, found {sqlite3.sqlite_version}"

def get_db_connection(db_path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


DB_DIR = Path(__file__).parent.resolve() / "db"

def _drop_unique_filename_constraint(conn: sqlite3.Connection) -> None:
    """Rebuild IngestFile if an older database still has UNIQUE(filename).

    That constraint made a re-export with the same filename but new content
    (WoS defaults to savedrecs.txt) silently fail to record its hash.
    """
    has_unique_filename = False
    for index in conn.execute("PRAGMA index_list('IngestFile')").fetchall():
        if index[2]:  # unique
            columns = [c[2] for c in conn.execute(f"PRAGMA index_info('{index[1]}')").fetchall()]
            if columns == ["filename"]:
                has_unique_filename = True
    if not has_unique_filename:
        return
    conn.executescript("""
        BEGIN;
        CREATE TABLE IngestFile_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            file_hash TEXT UNIQUE,
            export_date TEXT
        ) STRICT;
        INSERT INTO IngestFile_new (id, filename, file_hash, export_date)
            SELECT id, filename, file_hash, export_date FROM IngestFile;
        DROP TABLE IngestFile;
        ALTER TABLE IngestFile_new RENAME TO IngestFile;
        COMMIT;
    """)


# Bump when ingestion output changes in a way that existing rows can't be
# migrated. v2: citations, categories, references. v3: author identity by
# ORCID, then full name plus organisation; document-type flags.
SCHEMA_VERSION = 3

# Child tables first so foreign keys never block the drop.
_INGEST_TABLES = (
    "CitedReference", "DocumentCategory", "DocumentKeyword", "Keyword",
    "DocumentAffiliation", "Authorship", "Author", "DocumentSourceRecord",
    "Document", "Source", "FlaggedRecord",
)


class SchemaVersionError(RuntimeError):
    """The database holds records ingested under an older schema."""


def _prepare_schema_upgrade(conn: sqlite3.Connection) -> None:
    """Refuse to mix old and new ingestion output.

    An older database with documents must be rebuilt by re-importing the
    exports, because author keys from the old rule can't be converted. An
    older database with no documents has its ingestion tables recreated.
    QueryLog and IngestFile are never touched.
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    has_document_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'Document'"
    ).fetchone()
    if not has_document_table:
        return
    if conn.execute("SELECT COUNT(*) FROM Document").fetchone()[0]:
        raise SchemaVersionError(
            "This database was built with an older Bibliopy schema and its "
            "records can't be upgraded in place. Move or rename the database "
            "file (it keeps its QueryLog) and re-import your WoS exports."
        )
    views = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'view'"
    ).fetchall()
    for (view,) in views:
        conn.execute(f'DROP VIEW IF EXISTS "{view}"')
    for table in _INGEST_TABLES:
        conn.execute(f'DROP TABLE IF EXISTS "{table}"')
    conn.commit()


def init_db(
    conn: sqlite3.Connection,
    schema_path: str | Path = DB_DIR / "schema.sql",
    views_path: str | Path = DB_DIR / "views.sql"
) -> None:
    conn.execute("PRAGMA foreign_keys = ON;")

    schema_file = Path(schema_path)
    views_file = Path(views_path)

    if not schema_file.exists():
        raise FileNotFoundError(f"Schema file not found at {schema_file.absolute()}")

    _prepare_schema_upgrade(conn)

    with open(schema_file, "r", encoding="utf-8") as f:
        conn.executescript(f.read())
            
    if views_file.exists():
        with open(views_file, "r", encoding="utf-8") as f:
            conn.executescript(f.read())

    try:
        conn.execute("ALTER TABLE IngestFile ADD COLUMN file_hash TEXT")
    except sqlite3.OperationalError:
        pass
    _drop_unique_filename_constraint(conn)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ingestfile_file_hash ON IngestFile(file_hash)")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    conn.commit()

# Content types, in precedence order. Each "; "-separated part of DT is
# matched by prefix, so "Book Review" never matches "review".
CONTENT_TYPE_MAP = [
    ("book review", "book_review"),
    ("article", "article"),
    ("review", "review"),
    ("editorial material", "editorial"),
    ("editorial", "editorial"),
    ("letter", "letter"),
    ("correction", "correction"),
    ("retraction", "retraction"),
]

# "Book Chapter" and "Proceedings Paper" say where a work appeared, and
# "Retracted Publication" says what happened to it; WoS pairs them with a
# content type such as Article. They become flags, and only name the type
# when DT has no content type at all.
CONTAINER_TYPE_MAP = [
    ("book chapter", "book_chapter"),
    ("proceedings paper", "proceedings_paper"),
]


def doc_type_parts(doc_type_raw: str) -> List[str]:
    return [p.strip().casefold() for p in doc_type_raw.split(";") if p.strip()]


def has_doc_type_part(doc_type_raw: str, part: str) -> bool:
    return any(p.startswith(part) for p in doc_type_parts(doc_type_raw))


def parse_doc_type(doc_type_raw: str) -> str:
    parts = doc_type_parts(doc_type_raw)
    for type_map in (CONTENT_TYPE_MAP, CONTAINER_TYPE_MAP):
        for pattern, mapped in type_map:
            if any(p.startswith(pattern) for p in parts):
                return mapped
    return "other"

def normalise_text(text: str) -> str:
    nfkd = unicodedata.normalize('NFKD', text)
    ascii_text = nfkd.encode('ASCII', 'ignore').decode('utf-8')
    return ascii_text.casefold().strip()

def _non_latin_tokens(name: str) -> List[str]:
    """Tokens written entirely in a non-Latin script.

    normalise_text keeps ASCII only, so such tokens vanish and a name like
    "王, 伟" would reduce to an empty key shared by every such author. Tokens
    that normalise_text already handles (including accented Latin) are not
    returned, so names in Latin script produce exactly the keys they did before.
    """
    folded = unicodedata.normalize("NFKC", name).casefold()
    return [
        t for t in re.split(r"[\s.,\-]+", folded)
        if t and any(ch.isalpha() for ch in t) and not normalise_text(t)
    ]

def tokenise_name(name: str) -> List[str]:
    cleaned = normalise_text(name)
    cleaned = re.sub(r'\b(prof|professor|dr|doctor)\b', '', cleaned)
    cleaned = re.sub(r'[\.,\-]', ' ', cleaned)
    return [t for t in cleaned.split() if t] + _non_latin_tokens(name)

def generate_name_key_from_au(au_str: str) -> str:
    tokens = tokenise_name(au_str)
    return ' '.join(tokens).upper()

def extract_year(value: str) -> Optional[int]:
    """Extract the first four-digit year from a supported WoS year field."""
    match = re.search(r'\b(19|20)\d{2}\b', value or '')
    return int(match.group(0)) if match else None

@dataclass(frozen=True)
class CanonicalAuthor:
    author_seq: int
    au_raw: str
    raw_author_string: str
    name_key: str

@dataclass(frozen=True)
class CanonicalDocument:
    ut: str
    title: str
    doc_type_raw: str
    year: Optional[int]
    year_source: Optional[str]
    early_access_year: Optional[int]

@dataclass(frozen=True)
class IngestSummary:
    rows_read: int
    added: int
    duplicates_merged: int
    flagged: int
    updated: int = 0
    skipped: int = 0
    already_imported: bool = False

ORCID_PATTERN = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")


def orcid_key(orcid: Optional[str]) -> Optional[str]:
    """Author key for a well-formed ORCID iD, otherwise None."""
    value = (orcid or "").strip().upper()
    return f"ORCID:{value}" if ORCID_PATTERN.match(value) else None


def canonicalise_authors(au_lines: List[str], af_lines: List[str]) -> List[CanonicalAuthor]:
    """Name key from the full AF name, or the AU name when AF is absent.

    This is only the name part of an author's identity; resolve_authors
    decides who is the same person.
    """
    authors = []
    for seq, au_raw in enumerate(au_lines, start=1):
        af_raw = af_lines[seq - 1] if seq - 1 < len(af_lines) else au_raw
        name_key = generate_name_key_from_au(af_raw)
        authors.append(CanonicalAuthor(seq, au_raw, af_raw, name_key))
    return authors


def normalise_org(org: str) -> str:
    return " ".join(org.split()).casefold()


class _AuthorGroups:
    """Union-find over authorships that never joins two different ORCIDs
    or two authorships of the same document."""

    def __init__(self, items: List[Dict[str, Any]]):
        self.parent = list(range(len(items)))
        self.orcid = [i["orcid_key"] for i in items]
        self.docs = [{i["document_id"]} for i in items]

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a: int, b: int) -> bool:
        ra, rb = sorted((self.find(a), self.find(b)))
        if ra == rb:
            return True
        oa, ob = self.orcid[ra], self.orcid[rb]
        if (oa and ob and oa != ob) or (self.docs[ra] & self.docs[rb]):
            return False
        self.parent[rb] = ra
        self.orcid[ra] = oa or ob
        self.docs[ra] |= self.docs[rb]
        return True


def resolve_authors(conn: sqlite3.Connection) -> None:
    """Decide which authorships belong to the same person, across the database.

    1. The same well-formed ORCID is the same person.
    2. Otherwise, the same full name and at least one shared organisation
       (first C1 segment) is the same person. Organisations chain: a record
       listing two organisations links records at either.
    3. A record with neither an ORCID nor an organisation joins the only
       person with that full name, if exactly one exists. If none exists,
       such records with the same name are grouped; if several exist, the
       record stays on its own.

    Two different ORCIDs, or two authors of the same document, are never
    merged. Everything is recomputed from all authorships in a fixed order,
    so the result doesn't depend on the order files were imported.
    """
    items = [dict(r) for r in conn.execute("""
        SELECT a.id, a.document_id, a.author_seq, a.full_name_key, a.orcid,
               a.raw_author_string, d.ut
        FROM Authorship a JOIN Document d ON d.id = a.document_id
        ORDER BY d.ut, a.author_seq
    """)]
    if not items:
        conn.execute("DELETE FROM Author")
        return
    orgs: Dict[int, set] = {}
    for authorship_id, org in conn.execute(
        "SELECT authorship_id, organisation FROM DocumentAffiliation "
        "WHERE authorship_id IS NOT NULL AND organisation IS NOT NULL"
    ):
        orgs.setdefault(authorship_id, set()).add(normalise_org(org))
    for item in items:
        item["orcid_key"] = orcid_key(item["orcid"])
        item["orgs"] = orgs.get(item["id"], set())

    groups = _AuthorGroups(items)

    def join_each(indexes: List[int]) -> None:
        for i in indexes[1:]:
            groups.union(indexes[0], i)

    by_orcid: Dict[str, List[int]] = {}
    by_name_org: Dict[Tuple[str, str], List[int]] = {}
    by_name: Dict[str, List[int]] = {}
    for i, item in enumerate(items):
        if item["orcid_key"]:
            by_orcid.setdefault(item["orcid_key"], []).append(i)
        for org in item["orgs"]:
            by_name_org.setdefault((item["full_name_key"], org), []).append(i)
        by_name.setdefault(item["full_name_key"], []).append(i)

    for key in sorted(by_orcid):
        join_each(by_orcid[key])
    for key in sorted(by_name_org):
        join_each(by_name_org[key])
    for name in sorted(by_name):
        members = by_name[name]
        loose = [i for i in members
                 if not items[i]["orcid_key"] and not items[i]["orgs"]]
        anchors = sorted({groups.find(i) for i in members
                          if items[i]["orcid_key"] or items[i]["orgs"]})
        if len(anchors) == 1:
            for i in loose:
                groups.union(anchors[0], i)
        elif not anchors:
            join_each(loose)

    components: Dict[int, List[int]] = {}
    for i in range(len(items)):
        components.setdefault(groups.find(i), []).append(i)

    used_keys: set = set()
    cursor = conn.cursor()
    for root in sorted(components):
        members = components[root]
        first = items[members[0]]
        names = sorted(items[i]["full_name_key"] for i in members)
        name = max(names, key=names.count)  # most common, then first
        member_orgs = set().union(*(items[i]["orgs"] for i in members))
        if groups.orcid[root]:
            key = groups.orcid[root]
        elif member_orgs:
            key = f"{name} @ {min(member_orgs)}"
        else:
            key = name
        if key in used_keys:
            key = f"{key} [{first['ut']} #{first['author_seq']}]"
        used_keys.add(key)

        cursor.execute("SELECT id FROM Author WHERE name_key = ?", (key,))
        row = cursor.fetchone()
        if row:
            author_id = row[0]
            cursor.execute("UPDATE Author SET display_name = ? WHERE id = ?",
                           (first["raw_author_string"], author_id))
        else:
            cursor.execute(
                "INSERT INTO Author (name_key, display_name) VALUES (?, ?)",
                (key, first["raw_author_string"]))
            author_id = cursor.lastrowid
        for i in members:
            item = items[i]
            method = ("orcid" if item["orcid_key"]
                      else "name_org" if item["orgs"] else "name_only")
            cursor.execute(
                "UPDATE Authorship SET author_id = ?, match_method = ? "
                "WHERE id = ?", (author_id, method, item["id"]))
    cursor.execute(
        "DELETE FROM Author WHERE id NOT IN (SELECT author_id FROM Authorship)")

def canonicalise_document(rec: Dict[str, List[str]]) -> CanonicalDocument:
    ut = " ".join(rec.get("UT", [])).strip()
    title = " ".join(rec.get("TI", [])).strip() or "Untitled"
    doc_type_raw = "; ".join(rec.get("DT", [])).strip()
    early_access_year = extract_year(" ".join(rec.get("EA", [])))
    py_year = extract_year(" ".join(rec.get("PY", [])))
    if py_year is not None:
        year, year_source = py_year, "PY"
    elif early_access_year is not None:
        year, year_source = early_access_year, "EA"
    else:
        year, year_source = None, None
    return CanonicalDocument(ut, title, doc_type_raw, year, year_source, early_access_year)

def normalise_keyword(raw_kw: str) -> str:
    lowered = raw_kw.casefold().replace('-', ' ')
    tokens = [t for t in lowered.split() if t]
    return ' '.join(tokens)

def matches_token_rules(tokens_a: List[str], tokens_b: List[str]) -> bool:
    if not tokens_a or not tokens_b:
        return False
        
    for ta in tokens_a:
        matched = False
        for tb in tokens_b:
            if ta == tb or (len(ta) == 1 and tb.startswith(ta)) or (len(tb) == 1 and ta.startswith(tb)):
                matched = True
                break
        if not matched:
            return False
    return True

def find_matching_author_seq(name: str, authors: List[Dict[str, Any]]) -> Optional[int]:
    target_tokens = tokenise_name(name)
    matches = []
    
    for auth in authors:
        auth_tokens = tokenise_name(auth['raw_author_string'])
        if matches_token_rules(target_tokens, auth_tokens) or matches_token_rules(auth_tokens, target_tokens):
            matches.append(auth['author_seq'])
            
    if len(matches) == 1:
        return matches[0]
        
    return None

def parse_wos_plaintext(file_content: str) -> List[Dict[str, List[str]]]:
    records = []
    current_record: Dict[str, List[str]] = {}
    current_tag: Optional[str] = None
    
    lines = file_content.splitlines()
    for line in lines:
        if line.startswith("FN ") or line.startswith("VR ") or line.startswith("EF"):
            continue
        if line.startswith("ER"):
            if current_record:
                records.append(current_record)
                current_record = {}
                current_tag = None
            continue
            
        if len(line) >= 2 and (len(line) == 2 or line[2] == ' '):
            tag = line[:2]
            val = line[3:] if len(line) > 3 else ""
            if tag != "  ":
                current_tag = tag
                if current_tag not in current_record:
                    current_record[current_tag] = []
                if val:
                    current_record[current_tag].append(val)
            else:
                if current_tag and current_tag in current_record:
                    current_record[current_tag].append(line[3:] if len(line) > 3 else line.strip())
        elif line.strip() == "":
            continue
        else:
            if current_tag and current_tag in current_record:
                current_record[current_tag].append(line.strip())
                
    if current_record:
        records.append(current_record)
        
    return records

def parse_orcid_field(oi_lines: List[str]) -> List[Tuple[str, str]]:
    full_str = " ".join(oi_lines)
    entries = full_str.split(";")
    res = []
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        if "/" in entry:
            parts = entry.rsplit("/", 1)
            name_part = parts[0].strip()
            orcid_part = parts[1].strip()
            if name_part and orcid_part:
                res.append((name_part, orcid_part))
    return res

def parse_c1_field(c1_lines: List[str], authors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    full_c1 = "\n".join(c1_lines)
    has_brackets = '[' in full_c1
    affiliations = []
    
    if has_brackets:
        entries = []
        current_entry = ""
        for line in c1_lines:
            if line.startswith('[') and current_entry:
                entries.append(current_entry)
                current_entry = line
            else:
                if current_entry:
                    current_entry += " " + line
                else:
                    current_entry = line
        if current_entry:
            entries.append(current_entry)
            
        address_pos = 1
        for entry in entries:
            match = re.match(r'^\s*\[(.*?)\]\s*(.*)$', entry, re.DOTALL)
            if match:
                names_str, addr_str = match.groups()
                addr_clean = ' '.join(addr_str.split())
                name_list = [n.strip() for n in names_str.split(';') if n.strip()]
                organisation, country = split_address(addr_clean)
                for name in name_list:
                    target_seq = find_matching_author_seq(name, authors)
                    affiliations.append({
                        "author_seq": target_seq,
                        "address_raw": addr_clean,
                        "address_position": address_pos,
                        "organisation": organisation,
                        "country": country,
                    })
                address_pos += 1
    else:
        addr_clean = ' '.join(full_c1.split())
        # Several unbracketed lines are joined into one row, so only a
        # single-line C1 has an unambiguous organisation and country.
        organisation, country = (
            split_address(addr_clean) if len(c1_lines) == 1 else (None, None)
        )
        affiliations.append({
            "author_seq": 1 if len(authors) == 1 else None,
            "address_raw": addr_clean,
            "address_position": 1 if len(authors) == 1 else None,
            "organisation": organisation,
            "country": country,
        })

    return affiliations


def split_address(address: str) -> Tuple[Optional[str], Optional[str]]:
    """Organisation (first segment) and country (last segment) of a C1 address.

    WoS ends US addresses with "STATE ZIP USA", so any last segment ending in
    USA is reported as USA. Other countries are kept as WoS writes them
    (e.g. "Peoples R China", "England").
    """
    parts = [p.strip() for p in address.strip().rstrip(".").split(",")]
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return (parts[0] if parts else None), None
    country = parts[-1]
    if re.search(r"\bUSA$", country):
        country = "USA"
    return parts[0], country


_CR_DOI = re.compile(r"\bDOI\s+\[?\s*(10\.[^\s,\]]+)", re.IGNORECASE)


def parse_cited_reference(ref: str) -> Dict[str, Any]:
    """Split one CR line: "AUTHOR, YEAR, SOURCE, Vn, Pn, DOI x"."""
    parts = [p.strip() for p in ref.split(",")]
    first_author = parts[0] or None if parts else None
    year = None
    source = None
    if len(parts) > 1 and re.fullmatch(r"(19|20)\d{2}", parts[1]):
        year = int(parts[1])
        source = parts[2] if len(parts) > 2 and parts[2] else None
    doi_match = _CR_DOI.search(ref)
    return {
        "reference_raw": ref.strip(),
        "cited_first_author": first_author,
        "cited_year": year,
        "cited_source": source,
        "cited_doi": doi_match.group(1).casefold() if doi_match else None,
    }


def split_semicolon_list(lines: List[str]) -> List[str]:
    """Unique, order-preserving items of a "; "-separated WoS field."""
    items = (i.strip() for i in " ".join(lines).split(";"))
    return list(dict.fromkeys(i for i in items if i))


def parse_count(lines: List[str]) -> Optional[int]:
    match = re.search(r"\d+", " ".join(lines))
    return int(match.group(0)) if match else None


def _flag(cursor: sqlite3.Cursor, ut: str, reason: str, filename: str) -> None:
    """Record a flag once per (ut, reason), so re-exports don't repeat it."""
    cursor.execute(
        "SELECT 1 FROM FlaggedRecord WHERE ut = ? AND reason = ?", (ut, reason)
    )
    if not cursor.fetchone():
        cursor.execute(
            "INSERT INTO FlaggedRecord (ut, reason, filename) VALUES (?, ?, ?)",
            (ut, reason, filename),
        )


def _reject_unrecognised(file_content: str) -> None:
    first_line = file_content.lstrip("﻿").split("\n", 1)[0]
    if "\t" in first_line:
        raise ValueError(
            "This looks like a tab-delimited export. In Web of Science, "
            "export as 'Plain text file' instead."
        )
    raise ValueError(
        "No Web of Science records were found. Check the file is a WoS "
        "plain-text export."
    )


def ingest_file(
    conn: sqlite3.Connection,
    file_content: str,
    filename: str,
    return_summary: bool = False,
) -> int | IngestSummary:
    """Import one WoS plain-text export in a single transaction.

    Raises ValueError if the file has no WoS records. Any failure rolls the
    whole file back, so a partial import is never recorded as done.
    """
    try:
        summary = _ingest(conn, file_content, filename)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return summary if return_summary else summary.added + summary.updated


def _ingest(
    conn: sqlite3.Connection, file_content: str, filename: str
) -> IngestSummary:
    records = parse_wos_plaintext(file_content)
    if not records:
        _reject_unrecognised(file_content)
    cursor = conn.cursor()
    file_hash = hashlib.sha256(file_content.encode("utf-8")).hexdigest()
    cursor.execute("SELECT id FROM IngestFile WHERE file_hash = ?", (file_hash,))
    if cursor.fetchone():
        return IngestSummary(
            len(records), 0, len(records), 0, already_imported=True
        )

    export_dates = [
        " ".join(r.get("DA", [])).strip() for r in records if r.get("DA")
    ]
    cursor.execute("""
        INSERT INTO IngestFile (filename, file_hash, export_date)
        VALUES (?, ?, ?)
    """, (filename, file_hash, max(export_dates) if export_dates else None))


    added_count = 0
    updated_count = 0
    duplicate_count = 0
    skipped_count = 0
    flagged_count = 0
    
    for rec in records:
        canonical_doc = canonicalise_document(rec)
        ut = canonical_doc.ut
        if not ut:
            _flag(cursor, "(missing)", f"Missing UT: {canonical_doc.title[:80]}", filename)
            flagged_count += 1
            skipped_count += 1
            continue
            
        da = " ".join(rec.get("DA", [])).strip() or None
        title = canonical_doc.title
        source_name = " ".join(rec.get("SO", [])).strip() or "Unknown Source"
        pub_type = " ".join(rec.get("PT", [])).strip() or None
        
        cursor.execute("SELECT id FROM Source WHERE name = ?", (source_name,))
        row = cursor.fetchone()
        if row:
            source_id = row["id"]
        else:
            cursor.execute("INSERT INTO Source (name, publication_type) VALUES (?, ?)", (source_name, pub_type))
            source_id = cursor.lastrowid
            
        doc_type_raw = canonical_doc.doc_type_raw
        # Ensure raw case matches expected uppercase string format
        doc_type = parse_doc_type(doc_type_raw)
        
        early_access_year = canonical_doc.early_access_year
        is_early_access = 1 if 'early access' in doc_type_raw.lower() else 0
        is_book_chapter = int(has_doc_type_part(doc_type_raw, "book chapter"))
        is_proceedings_paper = int(has_doc_type_part(doc_type_raw, "proceedings paper"))
        is_retracted = int(has_doc_type_part(doc_type_raw, "retracted publication"))
        
        year = canonical_doc.year
        year_source = canonical_doc.year_source
            
        if year is None:
            _flag(cursor, ut, "Missing year", filename)
            flagged_count += 1
            
        publisher = " ".join(rec.get("PU", [])).strip() or None
        volume = " ".join(rec.get("VL", [])).strip() or None
        issue = " ".join(rec.get("IS", [])).strip() or None
        bp = " ".join(rec.get("BP", [])).strip()
        ep = " ".join(rec.get("EP", [])).strip()
        pages = f"{bp}-{ep}" if bp and ep else (bp or ep or None)
        doi = " ".join(rec.get("DI", [])).strip() or None
        abstract = " ".join(rec.get("AB", [])).strip() or None
        language = " ".join(rec.get("LA", [])).strip() or None
        times_cited = parse_count(rec.get("TC", []))
        times_cited_all_db = parse_count(rec.get("Z9", []))

        cursor.execute("SELECT document_id FROM DocumentSourceRecord WHERE source_record_id = ?", (ut,))
        existing_dsr = cursor.fetchone()
        
        if existing_dsr:
            doc_id = existing_dsr["document_id"]
            cursor.execute("SELECT export_date FROM Document WHERE id = ?", (doc_id,))
            doc_row = cursor.fetchone()
            existing_da = doc_row["export_date"] if doc_row else None
            
            should_update = da and (existing_da is None or da > existing_da)
                
            if should_update:
                cursor.execute("""
                    UPDATE Document SET
                        title = ?, doc_type = ?, doc_type_raw = ?, year = ?, year_source = ?,
                        is_early_access = ?, early_access_year = ?, source_id = ?, publisher = ?,
                        volume = ?, issue = ?, pages = ?, doi = ?, abstract = ?, language = ?, export_date = ?,
                        times_cited = ?, times_cited_all_db = ?,
                        is_book_chapter = ?, is_proceedings_paper = ?, is_retracted = ?
                    WHERE id = ?
                """, (title, doc_type, doc_type_raw, year, year_source, is_early_access,
                      early_access_year, source_id, publisher, volume, issue, pages, doi,
                      abstract, language, da, times_cited, times_cited_all_db,
                      is_book_chapter, is_proceedings_paper, is_retracted, doc_id))

                for child in ("DocumentAffiliation", "Authorship", "DocumentKeyword",
                              "DocumentCategory", "CitedReference"):
                    cursor.execute(f"DELETE FROM {child} WHERE document_id = ?", (doc_id,))
                updated_count += 1
            
            cursor.execute("""
                INSERT INTO DocumentSourceRecord (document_id, source_record_id, filename, export_date)
                VALUES (?, ?, ?, ?)
            """, (doc_id, ut, filename, da))
            
            if not should_update:
                duplicate_count += 1
                continue
        else:
            cursor.execute("""
                INSERT INTO Document (
                    ut, title, doc_type, doc_type_raw, year, year_source, is_early_access,
                    early_access_year, source_id, publisher, volume, issue, pages, doi,
                    abstract, language, export_date, times_cited, times_cited_all_db,
                    is_book_chapter, is_proceedings_paper, is_retracted
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (ut, title, doc_type, doc_type_raw, year, year_source, is_early_access,
                  early_access_year, source_id, publisher, volume, issue, pages, doi,
                  abstract, language, da, times_cited, times_cited_all_db,
                  is_book_chapter, is_proceedings_paper, is_retracted))
            doc_id = cursor.lastrowid
            added_count += 1
            
            cursor.execute("""
                INSERT INTO DocumentSourceRecord (document_id, source_record_id, filename, export_date)
                VALUES (?, ?, ?, ?)
            """, (doc_id, ut, filename, da))
            
        au_lines = rec.get("AU", [])
        af_lines = rec.get("AF", [])
        
        authors_data = [
            {
                "author_seq": author.author_seq,
                "au_raw": author.au_raw,
                "raw_author_string": author.raw_author_string,
                "name_key": author.name_key,
                "orcid": None,
            }
            for author in canonicalise_authors(au_lines, af_lines)
        ]

        if "OI" in rec:
            orcid_entries = parse_orcid_field(rec["OI"])
            for name_part, orcid_val in orcid_entries:
                seq = find_matching_author_seq(name_part, authors_data)
                if seq is not None:
                    for auth in authors_data:
                        if auth["author_seq"] == seq:
                            auth["orcid"] = orcid_val
                else:
                    logging.warning(f"Unmatched ORCID entry '{name_part}' in UT '{ut}'")

        # Linked to a provisional author by name; resolve_authors, run once
        # the whole file is in, decides the final identity.
        authorship_id_map = {}
        for auth in authors_data:
            cursor.execute("SELECT id FROM Author WHERE name_key = ?", (auth["name_key"],))
            a_row = cursor.fetchone()
            if a_row:
                author_id = a_row["id"]
            else:
                cursor.execute("INSERT INTO Author (name_key, display_name) VALUES (?, ?)",
                               (auth["name_key"], auth["raw_author_string"]))
                author_id = cursor.lastrowid

            cursor.execute("""
                INSERT INTO Authorship (
                    document_id, author_id, author_seq, raw_author_string, orcid,
                    full_name_key, match_method
                ) VALUES (?, ?, ?, ?, ?, ?, 'name_only')
            """, (doc_id, author_id, auth["author_seq"], auth["raw_author_string"],
                  auth["orcid"], auth["name_key"]))
            authorship_id_map[auth["author_seq"]] = cursor.lastrowid

        if "C1" in rec:
            affiliations = parse_c1_field(rec["C1"], authors_data)
            for aff in affiliations:
                seq = aff["author_seq"]
                authorship_id = authorship_id_map.get(seq) if seq else None
                cursor.execute("""
                    INSERT INTO DocumentAffiliation (
                        document_id, authorship_id, address_raw, address_position,
                        organisation, country
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (doc_id, authorship_id, aff["address_raw"], aff["address_position"],
                      aff["organisation"], aff["country"]))

        for category_type in ("WC", "SC"):
            for category in split_semicolon_list(rec.get(category_type, [])):
                cursor.execute("""
                    INSERT INTO DocumentCategory (document_id, category, category_type)
                    VALUES (?, ?, ?)
                """, (doc_id, category, category_type))

        for ref_seq, ref_line in enumerate(
            (r for r in rec.get("CR", []) if r.strip()), start=1
        ):
            ref = parse_cited_reference(ref_line)
            cursor.execute("""
                INSERT INTO CitedReference (
                    document_id, ref_seq, reference_raw, cited_first_author,
                    cited_year, cited_source, cited_doi
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (doc_id, ref_seq, ref["reference_raw"], ref["cited_first_author"],
                  ref["cited_year"], ref["cited_source"], ref["cited_doi"]))

        kw_items = []
        for de_raw in " ".join(rec.get("DE", [])).split(";"):
            if de_raw.strip():
                kw_items.append((de_raw.strip(), "DE"))
        for id_raw in " ".join(rec.get("ID", [])).split(";"):
            if id_raw.strip():
                kw_items.append((id_raw.strip(), "ID"))

        seen_keywords = set()
        for k_raw, k_type in kw_items:
            k_norm = normalise_keyword(k_raw)
            # The same keyword twice in one field of one record is one keyword.
            if (k_norm, k_type) in seen_keywords:
                continue
            seen_keywords.add((k_norm, k_type))
            cursor.execute("SELECT id FROM Keyword WHERE keyword_norm = ?", (k_norm,))
            k_row = cursor.fetchone()
            if k_row:
                keyword_id = k_row["id"]
            else:
                cursor.execute("INSERT INTO Keyword (keyword_norm) VALUES (?)", (k_norm,))
                keyword_id = cursor.lastrowid
                
            cursor.execute("""
                INSERT INTO DocumentKeyword (document_id, keyword_id, keyword_raw, keyword_type)
                VALUES (?, ?, ?, ?)
            """, (doc_id, keyword_id, k_raw, k_type))
            
    if added_count or updated_count:
        resolve_authors(conn)
    return IngestSummary(
        rows_read=len(records),
        added=added_count,
        duplicates_merged=duplicate_count,
        flagged=flagged_count,
        updated=updated_count,
        skipped=skipped_count,
    )

