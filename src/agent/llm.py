from __future__ import annotations

import os
import re
from typing import Any

from openai import APIConnectionError, InternalServerError, OpenAI, RateLimitError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from .sql_guard import ANALYSIS_PREFIX, QueryResult, execute_read_only_sql, validate_select_sql


class LLMQueryRunner:
    def __init__(self, conn: Any, model: str | None = None):
        self.conn = conn
        self.model = model

    def generate_sql(self, question: str) -> str:
        return generate_sql(question, self.conn, model=self.model)

    def run_question(self, question: str, row_limit: int = 20) -> QueryResult:
        return run_question(question, self.conn, model=self.model, row_limit=row_limit)


def get_client(api_key: str | None = None, base_url: str | None = None) -> OpenAI:
    api_key = api_key or os.getenv("OPENAI_API_KEY") or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("An AI API key is required.")
    base_url = base_url or os.getenv("OPENAI_BASE_URL") or (
        "https://generativelanguage.googleapis.com/v1beta/openai"
        if os.getenv("GEMINI_API_KEY")
        else None
    )
    return OpenAI(api_key=api_key, base_url=base_url)


# What each view holds and how to count with it. Sent to the AI provider.
VIEW_NOTES = {
    "analysis_documents": (
        "One row per document. times_cited is the WoS Core Collection count "
        "(TC) at export time; times_cited_all_db is the all-databases count "
        "(Z9). year comes from PY, or from the early access date when PY is "
        "missing (see year_source). doc_type is the content type; "
        "is_book_chapter, is_proceedings_paper and is_retracted are 0/1 flags "
        "(a chapter can be an article, review or editorial)."
    ),
    "analysis_authorships": (
        "One row per author of a document. Identify authors by author_id and "
        "label them with display_name; never group on raw_author_string. "
        "Count documents with COUNT(DISTINCT document_id)."
    ),
    "analysis_document_keywords": (
        "One row per keyword of a document. keyword_type 'DE' is author "
        "keywords, 'ID' is Keywords Plus; a keyword can appear under both for "
        "the same document, so count documents with "
        "COUNT(DISTINCT document_id). Group on keyword_norm."
    ),
    "analysis_affiliations": (
        "One row per author-address link from C1. author_id is NULL when the "
        "address could not be tied to one author. country is as WoS writes it "
        "(e.g. 'USA', 'Peoples R China', 'England'). Count documents with "
        "COUNT(DISTINCT document_id)."
    ),
    "analysis_document_categories": (
        "One row per category of a document. category_type 'WC' is WoS "
        "subject category, 'SC' is research area."
    ),
    "analysis_cited_references": (
        "One row per reference a document cites (CR). document_id, ut and "
        "year describe the citing document; cited_* describe the cited work. "
        "Identify a cited work by cited_doi when present, otherwise by "
        "reference_raw."
    ),
}

# Low-cardinality columns whose most common values are listed for the model.
CATEGORICAL_COLUMNS = {
    "analysis_documents": ("doc_type", "language"),
    "analysis_authorships": ("match_method",),
    "analysis_document_keywords": ("keyword_type",),
    "analysis_affiliations": ("country",),
    "analysis_document_categories": ("category_type",),
}
MAX_LISTED_VALUES = 40


def _common_values(conn: Any, view: str, column: str) -> list[str]:
    rows = conn.execute(
        f'SELECT "{column}" FROM "{view}" WHERE "{column}" IS NOT NULL '
        f"GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT {MAX_LISTED_VALUES}"
    ).fetchall()
    return [str(r[0]) for r in rows]


def build_schema_context(conn: Any) -> str:
    view_rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='view' AND name LIKE 'analysis_%' ORDER BY name"
    ).fetchall()
    if not view_rows:
        return "No analysis views are present."

    sections: list[str] = []
    for (view_name,) in view_rows:
        cols = conn.execute(f"PRAGMA table_info('{view_name}')").fetchall()
        column_names = ", ".join(str(col[1]) for col in cols)
        section = [f"VIEW {view_name}({column_names})"]
        if view_name in VIEW_NOTES:
            section.append(f"  -- {VIEW_NOTES[view_name]}")
        for column in CATEGORICAL_COLUMNS.get(view_name, ()):
            values = _common_values(conn, view_name, column)
            if values:
                section.append(f"  -- {column} values: {', '.join(values)}")
        sections.append("\n".join(section))
    return "\n".join(sections)


_FENCED_SQL = re.compile(r"```(?:sql)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


def extract_sql(content: str | None) -> str:
    """The SQL in a model reply, with or without a fenced block or prose."""
    text = (content or "").strip()
    match = _FENCED_SQL.search(text)
    if match:
        return match.group(1).strip()
    if text.startswith("```"):
        text = text.strip("` ")
        if text.lower().startswith("sql"):
            text = text[3:].strip()
    return text


# Only failures that a second attempt can fix are retried. Bad keys, unknown
# models and invalid SQL fail at once with their own message.
@retry(
    retry=retry_if_exception_type(
        (APIConnectionError, RateLimitError, InternalServerError)
    ),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    stop=stop_after_attempt(3),
    reraise=True,
)
def _complete(client: OpenAI, model: str, messages: list[dict[str, str]]) -> Any:
    return client.chat.completions.create(
        model=model, messages=messages, temperature=0
    )


def generate_sql(
    question: str,
    conn: Any,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> str:
    # No built-in default: a hard-coded model name goes stale when the
    # provider retires it.
    model_name = model or os.getenv("OPENAI_MODEL") or os.getenv("GEMINI_MODEL")
    if not model_name:
        raise ValueError("A model name is required (set it in the sidebar).")
    client = get_client(api_key=api_key, base_url=base_url)
    schema_context = build_schema_context(conn)

    system_prompt = (
        "You are a careful SQL generator for SQLite. "
        "Answer with a single valid SQLite SELECT statement only. "
        "Use only the analysis_* views and do not invent tables. "
        "Do not name a CTE starting with analysis_. "
        "Follow the notes given with each view. "
        "Never write UPDATE, INSERT, DELETE, ALTER, DROP, or PRAGMA."
    )
    user_prompt = (
        f"Question: {question}\n\nAvailable schema:\n{schema_context}\n\n"
        "Return only the SQL statement and nothing else."
    )

    response = _complete(
        client,
        model_name,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    content = extract_sql(response.choices[0].message.content)
    return validate_select_sql(content, ANALYSIS_PREFIX)


def run_question(question: str, conn: Any, model: str | None = None, row_limit: int = 20) -> QueryResult:
    sql = generate_sql(question, conn, model=model)
    return execute_read_only_sql(conn, sql, row_limit=row_limit)
