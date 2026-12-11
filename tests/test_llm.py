from types import SimpleNamespace

import pytest

from agent.llm import generate_sql, get_client


def test_generate_sql_handles_valid_select(monkeypatch):
    class FakeCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="```sql\nSELECT title FROM analysis_documents LIMIT 5\n```"
                        )
                    )
                ]
            )

    class FakeClient:
        chat = SimpleNamespace(completions=FakeCompletions())

    class FakeConnection:
        def execute(self, query):
            rows = [("analysis_documents",)] if "sqlite_master" in query else [(0, "title")]
            return SimpleNamespace(fetchall=lambda: rows)

    monkeypatch.setattr("agent.llm.get_client", lambda **kwargs: FakeClient())

    sql = generate_sql(
        "Show me the first five document titles", FakeConnection(), model="test-model"
    )

    assert sql == "SELECT title FROM analysis_documents LIMIT 5"


def test_get_client_uses_provided_key_and_base_url(monkeypatch):
    client_options = {}
    monkeypatch.setattr("agent.llm.OpenAI", lambda **kwargs: client_options.update(kwargs))

    get_client(api_key="user-secret", base_url="https://ai.example/v1")

    assert client_options == {"api_key": "user-secret", "base_url": "https://ai.example/v1"}


def test_get_client_requires_a_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with pytest.raises(ValueError, match="API key is required"):
        get_client()


def test_generate_sql_requires_a_model(monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setattr("agent.llm.get_client", lambda **kwargs: None)
    with pytest.raises(ValueError, match="model name is required"):
        generate_sql("anything", conn=None, api_key="k")
