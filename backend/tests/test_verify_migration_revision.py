from pathlib import Path

import pytest

from scripts.derive_migration_head import find_head, revision_graph
from scripts.verify_migration_revision import extract_revisions, self_test, verify


def test_extract_revisions_supports_alphanumeric_and_underscore_ids():
    output = (
        "INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.\n"
        "INFO  [alembic.runtime.migration] Will assume transactional DDL.\n"
        "20261129_03_bk_rem (head)\n"
    )
    assert extract_revisions(output) == ["20261129_03_bk_rem"]


def test_verify_accepts_current_repo_head_revision():
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    head = find_head(revision_graph(versions.glob("*.py")))
    ok, detail = verify(f"INFO  Context\n{head} (head)\n", head)
    assert ok is True
    assert head in detail


@pytest.mark.parametrize(
    ("raw_output", "expected", "should_pass"),
    [
        ("20261129_03_bk_rem (head)\n", "20261129_03_bk_rem", True),
        ("\x1b[32m20261129_01_email_bc\x1b[0m (head)\n", "20261129_01_email_bc", True),
        ("20261129_02_wh_fx (head)\n", "20261129_03_bk_rem", False),
        ("INFO Connecting postgresql://user:pw@host/db\n_bad_123\n", "20261129_03_bk_rem", False),
        ("", "20261129_03_bk_rem", False),
    ],
)
def test_verify_revision_cases(raw_output: str, expected: str, should_pass: bool):
    ok, _ = verify(raw_output, expected)
    assert ok is should_pass


def test_script_self_test_passes():
    assert self_test() == 0
