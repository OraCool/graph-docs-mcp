"""Privacy check: no private terms in tracked files or in the commit history.

Set PRIVATE_TERMS_FILE to a file outside the repo (one term per line, matched case-insensitively).
The tests are skipped when the variable is unset. Failures report file:line (or the commit short SHA)
and the term index only, never the term. Binary files are skipped (in the tree: files that are not
UTF-8; in the history: `git log -p` prints no content for binary diffs).
"""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_terms(path: str) -> list[str]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [ln.strip().casefold() for ln in lines if ln.strip()]


def test_tracked_files_contain_no_private_terms():
    terms_file = os.environ.get("PRIVATE_TERMS_FILE")
    if not terms_file:
        pytest.skip("PRIVATE_TERMS_FILE is not set")
    terms = _load_terms(terms_file)
    assert terms, "terms file is empty"
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True
    ).stdout.decode("utf-8").split("\0")
    hits: list[str] = []
    for name in filter(None, tracked):
        path = ROOT / name
        if not path.is_file():
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary
        for lineno, line in enumerate(text.splitlines(), 1):
            folded = line.casefold()
            for idx, term in enumerate(terms):
                if term in folded:
                    hits.append(f"{name}:{lineno} (term #{idx})")
    assert not hits, "private terms found:\n" + "\n".join(hits)


def test_commit_history_contains_no_private_terms():
    terms_file = os.environ.get("PRIVATE_TERMS_FILE")
    if not terms_file:
        pytest.skip("PRIVATE_TERMS_FILE is not set")
    inside = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], cwd=ROOT, capture_output=True, text=True
    )
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        pytest.skip("not a git repository")
    terms = _load_terms(terms_file)
    assert terms, "terms file is empty"
    log = subprocess.run(
        ["git", "log", "-p", "--all", "--format=commit %h%n%an <%ae>%n%cn <%ce>%n%B"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8", errors="replace")
    hits: set[str] = set()
    commit = "?"
    for line in log.splitlines():
        if line.startswith("commit ") and len(line.split()) == 2:
            commit = line.split()[1]
        folded = line.casefold()
        for idx, term in enumerate(terms):
            if term in folded:
                hits.add(f"{commit} (term #{idx})")
    assert not hits, "private terms found in history:\n" + "\n".join(sorted(hits))
