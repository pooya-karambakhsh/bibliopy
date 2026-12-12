# Bibliopy

Bibliopy imports Web of Science (WoS) plain-text exports into a deduplicated
SQLite database and lets you ask analytical questions in plain English. The
app displays the generated SQL and its results.

Bibliopy is not related to [BiblioPy](https://github.com/Greenwicher/BiblioPy),
an earlier Python bibliometrics project.

## Requirements

- Python 3.11 or later

## Install

Bibliopy runs from a clone of this repository; it is not published to PyPI.
From the repository root, create and activate a virtual environment, then
install the project and its test dependencies.

On Windows (PowerShell):

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
```

On macOS or Linux:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
```

## Run Locally

Start Streamlit bound to this computer only:

```powershell
python -m streamlit run src/app.py --server.address 127.0.0.1 --server.port 8501
```

Open <http://127.0.0.1:8501> in a browser. The database is created at
`data/bibliopy.db`.

## Import WoS Data

1. Upload a WoS tagged plain-text `.txt` export.
2. Select **Import export** to ingest it.
3. Review the counts for records read, added, updated, merged as duplicates,
   skipped (no UT identifier), and flagged. Open **Flagged records** to see
   which records were skipped or need review, so nothing is dropped silently.

Importing the same file content again is skipped using its content hash, so
re-exporting with the same filename (Web of Science defaults to `savedrecs.txt`)
is safe. A file with no WoS records (including a tab-delimited export) is
rejected. Each file is imported in one transaction, so a failed import leaves
nothing behind. The app does not automatically import files from `data/raw/`.

### What is stored

- Documents with times cited (TC and Z9 at export time), subject categories
  (WC), research areas (SC) and cited references (CR).
- Affiliations from C1, with the organisation (first address segment) and
  country (last segment, as WoS writes it; US addresses become `USA`).
- Document type (`doc_type`) is the content type: article, review,
  book_review, editorial, letter, correction, retraction, or other. Book
  chapters, proceedings papers and retracted publications are flagged with
  `is_book_chapter`, `is_proceedings_paper` and `is_retracted`, so "Editorial
  Material; Book Chapter" is an editorial that is also a chapter.
- Authors are matched across the whole database after each import, in this
  order:
  1. The same well-formed ORCID is the same person.
  2. Otherwise, the same full name (AF, or AU when AF is missing) and at least
     one shared organisation (first segment of a C1 address linked to that
     author) is the same person. A record listing two organisations links
     records at either.
  3. A record with no ORCID and no organisation joins the only person with
     that full name, if exactly one exists. If none exists, such records are
     grouped by name; if several exist, the record stays on its own.

  Two different ORCIDs, or two authors of the same paper, are never merged,
  and the result does not depend on import order. `match_method` records the
  evidence each authorship carried (`orcid`, `name_org` or `name_only`).
  Known limits: someone who changes institution without an ORCID, or whose
  name is spelt differently, appears as two authors; two different people
  with the same full name at the same organisation are merged.

### Upgrading an older database

Databases built before this author rule can't be converted in place. If the
app reports an older schema, move or rename `data/bibliopy.db` (it keeps its
query log) and re-import your exports.

## Configure AI Queries

Choose Google Gemini, OpenAI, or a custom OpenAI-compatible provider in the
sidebar. Enter the provider API key in the masked field and a model name from
your provider's current model list; for a custom provider, also enter its base
URL. Bibliopy has no built-in default model, so it never points at one the
provider has retired. Existing `OPENAI_API_KEY` or `GEMINI_API_KEY`
environment variables can prefill the key field, and `GEMINI_MODEL` or
`OPENAI_MODEL` the model field.

The app does not write the entered key to project files or environment
variables. It is held in the active Streamlit session and sent to the selected
AI provider when a query is run. Keep the app bound to `127.0.0.1`; do not
expose it publicly without authentication and transport security.

To write SQL, the AI provider receives your question, the analysis view and
column names, a short note on each view, and the most common values of a few
categorical columns (document types, languages, keyword and category types,
author match methods and countries). No titles, abstracts or author names are
sent.

Generated SQL is validated as a read-only `SELECT` before execution. Results
are capped by **Maximum rows** in the sidebar (up to 1000), and the app says
when a result was cut off. The analysis views are `analysis_documents`,
`analysis_authorships`, `analysis_document_keywords`, `analysis_affiliations`,
`analysis_document_categories` and `analysis_cited_references`.

Requests that fail with a connection, rate-limit or server error are tried up
to three times in total. Other errors, such as a bad key or invalid SQL, are
shown at once with their own message.

## Query Log

Every question is recorded in the `QueryLog` table of `data/bibliopy.db`: the
time (UTC), question, generated SQL, outcome, row count, model, provider host,
a hash of the analysis-view definitions, and a fingerprint of the imported
files, so a result can be tied to the schema and data it was run on. The log is
append-only (updates and deletes are blocked by triggers), generated SQL cannot
read it, and the API key is never stored. Use **Query history** in the app to
view recent entries or download the full log as CSV.

The log holds the text of your questions, so treat `data/bibliopy.db` as
sensitive if questions might include identifying details. Database files are
gitignored.

## Tests

```powershell
python -m pytest
```

Tests use only invented data: `tests/fixtures/dummy_wos.txt`, which covers
the identity, document-type, year, keyword, reference and affiliation cases.
Each record's purpose is noted in `tests/test_dummy_ingest.py`. The same file
can be uploaded to try the app. Never commit real exports; `data/raw/` is
gitignored.

## Project Notes

- [Version 1 specification](docs/bibliopy_v1_spec.txt)
- [Version 1 implementation status](docs/bibliopy_v1_status.md)

OpenAlex ingestion and general multi-source mapping are not implemented yet.

## Licence

Bibliopy's code is released under the [MIT Licence](LICENSE). It does not
cover Web of Science exports or other third-party data and services, which
remain subject to their own terms.
