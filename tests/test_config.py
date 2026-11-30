import pytest
from pydantic import ValidationError

from graph_docs_mcp.config import DocsSettings


def test_settings_requires_drive_id(monkeypatch):
    monkeypatch.delenv("DOCS_DRIVE_ID", raising=False)
    with pytest.raises(ValidationError):
        DocsSettings(_env_file=None)


def test_settings_defaults_and_prefixes(monkeypatch):
    monkeypatch.setenv("DOCS_DRIVE_ID", "d1")
    monkeypatch.setenv("DOCS_PROTECTED_PREFIXES", "_A, _B,,")
    s = DocsSettings(_env_file=None)
    assert s.docs_drive_id == "d1" and s.docs_root == ""
    assert s.protected_prefixes == ("_A", "_B")
    assert (s.max_file_bytes, s.max_text_chars, s.mcp_host, s.mcp_port, s.log_level) == (20_000_000, 200_000, "127.0.0.1", 8000, "WARNING")


def test_no_prefixes_by_default(monkeypatch):
    monkeypatch.setenv("DOCS_DRIVE_ID", "d1")
    monkeypatch.delenv("DOCS_PROTECTED_PREFIXES", raising=False)
    assert DocsSettings(_env_file=None).protected_prefixes == ()


@pytest.mark.parametrize("field", ["MAX_FILE_BYTES", "MAX_TEXT_CHARS", "MCP_PORT"])
def test_positive_bounds(monkeypatch, field):
    monkeypatch.setenv("DOCS_DRIVE_ID", "d1")
    monkeypatch.setenv(field, "0")
    with pytest.raises(ValidationError):
        DocsSettings(_env_file=None)


@pytest.mark.parametrize("value", ["_A,folder/_B", "dir\\_T", "/_T"])
def test_protected_prefixes_must_be_file_names(monkeypatch, value):
    monkeypatch.setenv("DOCS_DRIVE_ID", "d1")
    monkeypatch.setenv("DOCS_PROTECTED_PREFIXES", value)
    with pytest.raises(ValidationError, match="file-name prefixes, not paths"):
        DocsSettings(_env_file=None)
