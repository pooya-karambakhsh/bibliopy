from __future__ import annotations
import os
from pathlib import Path
from typing import Any

import streamlit as st

from agent.audit import ask_with_audit, export_csv, list_queries
from agent.sql_guard import MAX_ROW_LIMIT
from normalise import (
    IngestSummary,
    SchemaVersionError,
    get_db_connection,
    init_db,
    ingest_file,
)

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "bibliopy.db"


def get_app_connection() -> object:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_db_connection(str(DB_PATH))
    init_db(conn)
    return conn


def ingest_uploaded_wos(conn: Any, filename: str, content: bytes) -> IngestSummary:
    result = ingest_file(
        conn,
        content.decode("utf-8-sig"),
        filename,
        return_summary=True,
    )
    if not isinstance(result, IngestSummary):
        raise RuntimeError("WoS ingestion did not return a summary.")
    return result


def get_ai_settings() -> tuple[str, str | None, str]:
    provider = st.sidebar.selectbox(
        "AI provider",
        ["Google Gemini", "OpenAI", "Custom OpenAI-compatible"],
    )
    api_key = st.sidebar.text_input(
        "AI API key",
        value=os.getenv("OPENAI_API_KEY") or os.getenv("GEMINI_API_KEY") or "",
        type="password",
    )

    if provider == "Google Gemini":
        base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        default_model = os.getenv("GEMINI_MODEL", "")
    elif provider == "OpenAI":
        base_url = "https://api.openai.com/v1"
        default_model = os.getenv("OPENAI_MODEL", "")
    else:
        base_url = st.sidebar.text_input(
            "OpenAI-compatible base URL",
            value=os.getenv("OPENAI_BASE_URL", ""),
            placeholder="https://api.example.com/v1",
        ).strip() or None
        default_model = os.getenv("OPENAI_MODEL", "")

    model = st.sidebar.text_input("Model", value=default_model).strip()
    return api_key.strip(), base_url, model


def main() -> None:
    st.set_page_config(page_title="Bibliopy", page_icon="📚")
    st.title("Bibliopy")
    st.caption("Ask a plain-English question and get an auditable SQL result.")

    try:
        conn = get_app_connection()
    except SchemaVersionError as exc:
        st.error(f"{exc} Database file: {DB_PATH}")
        st.stop()
    api_key, base_url, model = get_ai_settings()
    row_limit = int(st.sidebar.number_input(
        "Maximum rows", min_value=1, max_value=MAX_ROW_LIMIT, value=100,
    ))

    st.subheader("Import WoS export")
    uploaded_file = st.file_uploader("Web of Science plain-text export", type=["txt"])
    if uploaded_file is not None and st.button("Import export"):
        try:
            summary = ingest_uploaded_wos(conn, uploaded_file.name, uploaded_file.getvalue())
            if summary.already_imported:
                st.info(
                    f"This file's content was already imported "
                    f"({summary.rows_read} records). Nothing was changed."
                )
            else:
                st.success(
                    f"Read {summary.rows_read} records: added {summary.added}, "
                    f"updated {summary.updated}, duplicates merged {summary.duplicates_merged}, "
                    f"skipped {summary.skipped} (no UT), flagged {summary.flagged}."
                )
        except (UnicodeDecodeError, ValueError) as exc:
            st.error(f"Could not import this WoS export: {exc}")

    available_views = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='view' AND name LIKE 'analysis_%' ORDER BY name"
    ).fetchall()
    if available_views:
        st.write("Analysis views available:", ", ".join(v[0] for v in available_views))
    else:
        st.warning("No analysis views were found. The database may still be initialising.")

    question = st.text_area(
        "Question",
        value="How many documents are there by type?",
        height=80,
    )

    if st.button("Run query"):
        if not api_key:
            st.warning("Enter an AI API key in the sidebar before running a query.")
        elif not model:
            st.warning(
                "Enter a model name in the sidebar, from your provider's "
                "current model list."
            )
        else:
            try:
                with st.spinner("Generating SQL and running the query..."):
                    answer = ask_with_audit(
                        conn, question, api_key=api_key, base_url=base_url,
                        model=model or None, row_limit=row_limit,
                    )
                sql, result = answer.sql, answer.result

                st.subheader("Generated SQL")
                st.code(sql, language="sql")

                st.subheader("Result")
                if not result.rows:
                    st.info("No rows returned.")
                else:
                    st.dataframe(
                        [dict(zip(result.columns, row)) for row in result.rows]
                    )
                    if result.truncated:
                        st.warning(
                            f"Showing the first {len(result.rows)} rows; the "
                            "query returned more. Raise 'Maximum rows' in the "
                            "sidebar to see more."
                        )
            except Exception as exc:  # pragma: no cover - user-facing app
                st.error(f"Query failed: {exc}")

    with st.expander("Flagged records"):
        flagged = [dict(r) for r in conn.execute(
            "SELECT ut, reason, filename FROM FlaggedRecord ORDER BY id DESC"
        )]
        if flagged:
            st.dataframe(flagged)
        else:
            st.caption("No records have been flagged.")

    with st.expander("Query history"):
        history = list_queries(conn, limit=20)
        if history:
            st.dataframe(history)
        else:
            st.caption("No queries have been run yet.")
        st.download_button(
            "Download full query log (CSV)",
            data=export_csv(conn),
            file_name="bibliopy_query_log.csv",
            mime="text/csv",
        )

if __name__ == "__main__":
    main()
