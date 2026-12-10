# Bibliopy v1 status

## Original intent

The project accepts bibliographic exports, ingests them into a deduplicated SQLite database, and lets a user ask natural-language questions against a restricted analysis layer. Generated SQL is displayed for inspection; every query is recorded in an append-only audit log.

## Current status

### Implemented

- SQLite schema with strict tables and analysis views
- WoS plain-text upload and ingestion through the Streamlit interface
- UTF-8-with-BOM decoding and an import summary (read, added, updated, duplicates, skipped, flagged)
- Idempotent file-content hash checking
- Author identity across the database: ORCID, else full name plus a shared
  organisation, else the only person with that name (see README)
- Document type as content type, with book chapter, proceedings paper and
  retracted flags
- Keyword normalisation, with repeats within one field stored once
- Times cited (TC, Z9), WoS categories (WC), research areas (SC), cited
  references (CR), and affiliation organisation and country
- Export date taken from the file's DA values
- Files with no WoS records (including tab-delimited exports) rejected
- Each import runs in one transaction; flags are not repeated on re-export
- Schema version check (`PRAGMA user_version`); older databases with records
  must be rebuilt by re-importing
- SELECT-only SQL validation and bounded result execution against analysis
  views, with CTE names that could impersonate a view rejected and a size
  limit on values a query can build
- Schema context for the AI with notes on each view and common categorical
  values; only transient provider errors are retried, other errors surface
  with their own message
- Streamlit query interface that displays generated SQL and results, a
  row-limit control with a truncation notice, and a flagged-records table
- Append-only `QueryLog` of every question, generated SQL and outcome, with schema and data fingerprints and CSV export
- Masked API-key entry for Gemini, OpenAI, and custom OpenAI-compatible providers
- AI credentials passed directly to the client rather than written into project
	files or process environment variables
- Local-only launch supported by binding Streamlit to 127.0.0.1
- Test suite: `python -m pytest` (130 passing, invented data only)

### Known limits

- Without an ORCID, someone who changes institution or whose name is spelt
  differently appears as two authors; two different people with the same
  full name at the same organisation are merged.
- An unbracketed C1 field with several lines is stored as one address with no
  organisation or country. It is not yet confirmed whether each line is
  always a separate address.

### Not yet implemented

- OpenAlex ingestion and a general multi-source YAML mapping pipeline
- Automatic provider/model fallback
- Authentication and deployment hardening for any network-accessible hosting
- Cross-validation of broader WoS datasets against an external bibliometrix
	baseline

## Current Usage

Run locally with:

```powershell
python -m streamlit run src/app.py --server.address 127.0.0.1 --server.port 8501
```

Upload a WoS `.txt` export and select **Import export** to add its records to
`data/bibliopy.db`. Enter the AI provider settings in the sidebar before running
a natural-language query. Do not expose the app publicly without adding
authentication and transport security.
