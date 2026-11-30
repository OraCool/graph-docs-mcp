import pytest

from graph_docs_mcp.errors import DocsError, error_json
from graph_docs_mcp.paths import is_protected, join_root, normalize_rel_path


@pytest.mark.parametrize("bad", ["/a", "a/../b", "a//b", "./a", "a/b.", "a/b ", "a:b", "a|b", "a\\b", "", "a\nb", "x" * 401,
                                 "a/ b", "a/\u3000b", "a/b\u3000", "a/\u200bb", "a/b\u200b", "a/b\u0085c", "a/b\u202ec", "a/b\u2028c"])
def test_rejects(bad):
    with pytest.raises(DocsError) as e:
        normalize_rel_path(bad)
    assert e.value.kind == "invalid_path"


def test_accepts_cyrillic_and_specials():
    assert normalize_rel_path("Папка/Подпапка/2026/Группа 1/20261120-02 Иванова — копия #2 & 50%.pdf").endswith("& 50%.pdf")


def test_segment_too_long_rejected():
    with pytest.raises(DocsError):
        normalize_rel_path("a/" + "x" * 256)


def test_join_root():
    assert join_root("", "a/b") == "a/b" and join_root("R/S", "a") == "R/S/a"


def test_is_protected_by_file_name_only():
    assert is_protected("x/_T plan.docx", ("_T",)) and not is_protected("_T/x.docx", ("_T",))


def test_is_protected_no_prefixes():
    assert not is_protected("x/a.docx", ())


def test_error_json_shape():
    import json

    assert json.loads(error_json("not_found", "nope")) == {"error": "not_found", "message": "nope"}
    e = DocsError("locked", "m")
    assert (e.kind, e.message) == ("locked", "m")


def test_returns_nfc():
    nfd = "Cafe\u0301/\u0439.pdf"
    assert normalize_rel_path(nfd) == "Caf\u00e9/\u0439.pdf"


def test_is_protected_case_insensitive():
    assert is_protected("x/_t plan.docx", ("_T",))
    assert is_protected("x/\u0428\u0430\u0431.docx", ("\u0448\u0430\u0431",))


def test_is_protected_nfd_vs_nfc():
    assert is_protected("x/_Caf\u0065\u0301.docx", ("_Caf\u00e9",))
    assert is_protected("x/_Caf\u00e9.docx", ("_Caf\u0065\u0301",))
