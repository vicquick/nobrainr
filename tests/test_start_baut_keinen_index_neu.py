"""Startup must not rebuild an index that already exists.

On 2026-12-24 a restart dropped and recreated idx_memories_content_fts inside
the schema transaction. memories stayed exclusively locked for the whole build
and the fleet had no memory and no messages until it finished.
"""

import re

from nobrainr.db.schema import SCHEMA_SQL

_SQL = re.sub(r"--[^\n]*", "", SCHEMA_SQL)


def test_no_index_is_dropped_unconditionally_and_created_again():
    outside_do = re.sub(r"DO \$\$.*?END \$\$;", "", _SQL, flags=re.S)
    dropped = set(re.findall(r"DROP INDEX (?:IF EXISTS )?(\w+)", outside_do))
    created = set(re.findall(r"CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?(\w+)", _SQL))
    assert "idx_memories_content_fts" in created
    assert dropped & created == set()


def test_old_fts_index_without_fts_context_is_still_replaced():
    block = next(b for b in re.findall(r"DO \$\$.*?END \$\$;", _SQL, flags=re.S) if "idx_memories_content_fts" in b)
    assert "position('fts_context' IN indexdef) = 0" in block
    assert _SQL.index(block) < _SQL.index("CREATE INDEX IF NOT EXISTS idx_memories_content_fts")
