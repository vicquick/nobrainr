"""Jobs must not run DDL on live tables.

``ALTER TABLE ... ADD COLUMN IF NOT EXISTS`` takes ACCESS EXCLUSIVE even when the
column exists. On 2026-12-13 the community job waited for that lock behind a long
specificity UPDATE, and every read of ``entities`` queued behind the job: search,
messages and the health check hung for minutes. Schema changes belong in db/schema.py.
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "nobrainr"
# schema.py runs once at start, cli.py only by hand.
ALLOWED = {"db/schema.py", "cli.py"}
DDL = re.compile(
    r"\b(ALTER\s+TABLE|CREATE\s+(UNIQUE\s+)?INDEX)\b", re.IGNORECASE
)


def test_no_table_ddl_outside_schema_and_cli():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in ALLOWED:
            continue
        for no, line in enumerate(path.read_text().splitlines(), 1):
            if DDL.search(line.split("#", 1)[0]):
                found.append(f"{rel}:{no}: {line.strip()}")
    assert not found, "DDL on live tables at runtime:\n" + "\n".join(found)


def test_schema_creates_the_columns_the_jobs_need():
    schema = (SRC / "db" / "schema.py").read_text()
    for needed in (
        "ALTER TABLE entities ADD COLUMN IF NOT EXISTS specificity float",
        "ALTER TABLE entities ADD COLUMN IF NOT EXISTS community_id integer",
        "idx_entities_specificity",
        "idx_facts_memory",
    ):
        assert needed in schema, needed
