PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS Source (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    publication_type TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS Document (
    id INTEGER PRIMARY KEY,
    ut TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    doc_type_raw TEXT NOT NULL,
    year INTEGER,
    year_source TEXT,
    is_early_access INTEGER NOT NULL DEFAULT 0,
    early_access_year INTEGER,
    source_id INTEGER,
    publisher TEXT,
    volume TEXT,
    issue TEXT,
    pages TEXT,
    doi TEXT,
    abstract TEXT,
    language TEXT,
    export_date TEXT,
    times_cited INTEGER,
    times_cited_all_db INTEGER,
    is_book_chapter INTEGER NOT NULL DEFAULT 0,
    is_proceedings_paper INTEGER NOT NULL DEFAULT 0,
    is_retracted INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (source_id) REFERENCES Source(id)
) STRICT;

CREATE TABLE IF NOT EXISTS DocumentSourceRecord (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL,
    source_record_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    export_date TEXT,
    FOREIGN KEY (document_id) REFERENCES Document(id) ON DELETE CASCADE
) STRICT;

CREATE INDEX IF NOT EXISTS idx_dsr_source_record_id ON DocumentSourceRecord(source_record_id);

CREATE TABLE IF NOT EXISTS Author (
    id INTEGER PRIMARY KEY,
    name_key TEXT UNIQUE NOT NULL,
    display_name TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS Authorship (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    author_seq INTEGER NOT NULL,
    raw_author_string TEXT NOT NULL,
    orcid TEXT,
    -- Normalised full name (AF, or AU when AF is missing).
    full_name_key TEXT NOT NULL,
    -- Evidence this authorship carries: a valid ORCID, an organisation
    -- linked to this author in C1, or the name only (see resolve_authors).
    match_method TEXT NOT NULL
        CHECK (match_method IN ('orcid', 'name_org', 'name_only')),
    FOREIGN KEY (document_id) REFERENCES Document(id) ON DELETE CASCADE,
    FOREIGN KEY (author_id) REFERENCES Author(id)
) STRICT;

CREATE TABLE IF NOT EXISTS DocumentAffiliation (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL,
    authorship_id INTEGER,
    address_raw TEXT NOT NULL,
    address_position INTEGER,
    organisation TEXT,
    country TEXT,
    FOREIGN KEY (document_id) REFERENCES Document(id) ON DELETE CASCADE,
    FOREIGN KEY (authorship_id) REFERENCES Authorship(id) ON DELETE CASCADE
) STRICT;

-- WoS subject categories (WC) and research areas (SC).
CREATE TABLE IF NOT EXISTS DocumentCategory (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL,
    category TEXT NOT NULL,
    category_type TEXT NOT NULL CHECK (category_type IN ('WC', 'SC')),
    FOREIGN KEY (document_id) REFERENCES Document(id) ON DELETE CASCADE
) STRICT;

-- One row per cited reference (CR line) of a document.
CREATE TABLE IF NOT EXISTS CitedReference (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL,
    ref_seq INTEGER NOT NULL,
    reference_raw TEXT NOT NULL,
    cited_first_author TEXT,
    cited_year INTEGER,
    cited_source TEXT,
    cited_doi TEXT,
    FOREIGN KEY (document_id) REFERENCES Document(id) ON DELETE CASCADE
) STRICT;

CREATE TABLE IF NOT EXISTS Keyword (
    id INTEGER PRIMARY KEY,
    keyword_norm TEXT UNIQUE NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS DocumentKeyword (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL,
    keyword_id INTEGER NOT NULL,
    keyword_raw TEXT NOT NULL,
    keyword_type TEXT NOT NULL,
    FOREIGN KEY (document_id) REFERENCES Document(id) ON DELETE CASCADE,
    FOREIGN KEY (keyword_id) REFERENCES Keyword(id)
) STRICT;

CREATE TABLE IF NOT EXISTS FlaggedRecord (
    id INTEGER PRIMARY KEY,
    ut TEXT NOT NULL,
    reason TEXT NOT NULL,
    filename TEXT NOT NULL
) STRICT;

-- filename is deliberately not UNIQUE: WoS exports default to the same name
-- (savedrecs.txt), so identity comes from file_hash instead.
CREATE TABLE IF NOT EXISTS IngestFile (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    file_hash TEXT UNIQUE,
    export_date TEXT
) STRICT;

-- Append-only record of every natural-language query (see src/agent/audit.py).
CREATE TABLE IF NOT EXISTS QueryLog (
    id INTEGER PRIMARY KEY,
    asked_at TEXT NOT NULL,
    question TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'error')),
    generated_sql TEXT,
    error TEXT,
    row_count INTEGER,
    row_limit INTEGER,
    duration_ms INTEGER,
    model TEXT,
    provider_host TEXT,
    schema_hash TEXT NOT NULL,
    data_fingerprint TEXT NOT NULL
) STRICT;

CREATE TRIGGER IF NOT EXISTS querylog_no_update
BEFORE UPDATE ON QueryLog
BEGIN
    SELECT RAISE(ABORT, 'QueryLog is append-only');
END;

CREATE TRIGGER IF NOT EXISTS querylog_no_delete
BEFORE DELETE ON QueryLog
BEGIN
    SELECT RAISE(ABORT, 'QueryLog is append-only');
END;
