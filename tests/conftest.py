import os
import tempfile
from pathlib import Path

import pytest

from normalise import get_db_connection, init_db, ingest_file

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture
def temp_db_path():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    yield path
    if os.path.exists(path):
        os.remove(path)


@pytest.fixture(scope="session")
def dummy_text():
    """Larger invented export covering identity and document-type cases
    (tests/fixtures/dummy_wos.txt). Every name, place and number is made up."""
    return (FIXTURES_DIR / "dummy_wos.txt").read_text(encoding="utf-8-sig")


@pytest.fixture
def dummy_conn(dummy_text):
    conn = get_db_connection(":memory:")
    init_db(conn)
    ingest_file(conn, dummy_text, "dummy_wos.txt")
    yield conn
    conn.close()


@pytest.fixture
def ingest_file_func():
    return ingest_file
