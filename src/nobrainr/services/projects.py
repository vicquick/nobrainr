"""Project registry: one place that maps a name, tag, source_machine or cwd to a project.

Memories carry ``project_id`` so search and session_brief can keep other
projects' knowledge out of a session's context. Everything that needs to know
"which project is this about?" goes through :func:`resolve` — the store path,
the backfill, the entity alias fold at extraction time and the search filter.

Resolution order (first hit wins):

1. an explicit project hint (alias, ``project:<name>``, or a path)
2. marked tags ``project:<name>`` / ``repo:<name>``
3. a working directory (``/opt/<repo>-wt-x/...``)
4. ``source_machine`` when it names a role of a project (``<project>-<role>``);
   a bare host name (``HOST_MACHINES``) is never a project
5. bare alias tags ("qgis", "stt") — last, because a bimavo memory may mention
   another project in a tag without being about it (cto 01a269d8)

For tags, most hits win and ties go to the tag that came first. Hints of the
wrong type (a number, a list) are ignored, never raised on.

Matching is on an alnum-folded key ("BIM-AVO" == "bimavo"). A path segment or
role name matches by its longest dash/underscore prefix ("nobrainr-wt-cli" ->
"nobrainr", "bimavo-cto-g" -> "bimavo"); tags and entity names must match an
alias exactly, so a tag like "bimavo-cto" is not read as the project.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

# Source machines that are hosts or import channels, not projects. A memory from
# host "bimavo" (GEX44) can be about anything; only "bimavo-<role>" says bimavo.
HOST_MACHINES = frozenset(
    {"bimavo", "workserver", "worklaptop", "vpn-host", "vpn", "personal-pc", "claude", "chatgpt", "xps-13"}
)

# Entity types that name a project when the name is a project alias. Not
# "organization"/"person": the extractor types fleet roles ("bimavo-platform",
# "bimavo-redteam") that way, and a role is not the project.
PROJECT_ENTITY_TYPES = frozenset({"project", "service", "product", "company"})

# Projects whose alias entities fold into one project node (extraction + the
# 2026-12-12 fold script). Not the others: "QGIS Server", "Remotion", "Dawarich"
# are upstream software vic deploys, not his project, and must stay their own node.
FOLD_PROJECTS = frozenset({"bimavo", "bim-costing"})

_SPLIT = re.compile(r"[-_]")
_PREFIXES = ("project:", "repo:")


def norm(value: str) -> str:
    """Alnum-folded, lower-case key: "BIM-AVO" -> "bimavo"."""
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


@dataclass(frozen=True)
class Project:
    id: str
    canonical: str
    aliases: tuple[str, ...] = ()
    repos: tuple[str, ...] = ()
    machines: tuple[str, ...] = ()
    status: str = "aktiv"
    predecessor_id: str | None = None


@dataclass
class Registry:
    projects: list[Project]
    _by_key: dict[str, Project] = field(default_factory=dict, init=False)
    _by_id: dict[str, Project] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        for p in self.projects:
            self._by_id[p.id] = p
            names = [p.canonical, *p.aliases, *(r.rsplit("/", 1)[-1] for r in p.repos)]
            for n in names:
                k = norm(n)
                if k:
                    self._by_key.setdefault(k, p)

    def get(self, project_id: str | None) -> Project | None:
        return self._by_id.get(str(project_id)) if project_id else None

    def exact(self, name: str) -> Project | None:
        """Exact alias match on the folded key (tags, entity names)."""
        name = (name or "").strip()
        for pre in _PREFIXES:
            if name.lower().startswith(pre):
                name = name[len(pre):]
                break
        return self._by_key.get(norm(name))

    def prefix(self, segment: str) -> Project | None:
        """Longest dash/underscore prefix that is an alias ("nobrainr-wt-cli" -> nobrainr)."""
        parts = [x for x in _SPLIT.split((segment or "").strip().lower()) if x]
        for n in range(len(parts), 0, -1):
            hit = self._by_key.get(norm("".join(parts[:n])))
            if hit:
                return hit
        return None

    def lineage(self, project: Project) -> list[str]:
        """The project id plus its predecessors (bimavo -> bim-costing), loop-safe."""
        out: list[str] = []
        cur: Project | None = project
        while cur and cur.id not in out:
            out.append(cur.id)
            cur = self.get(cur.predecessor_id)
        return out


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _best_tag(reg: Registry, tags: Iterable[Any], *, marked: bool) -> Project | None:
    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    for i, tag in enumerate(tags):
        if not isinstance(tag, str):
            continue
        if marked != tag.lower().startswith(_PREFIXES):
            continue
        hit = reg.exact(tag)
        if hit:
            counts[hit.id] = counts.get(hit.id, 0) + 1
            first.setdefault(hit.id, i)
    if not counts:
        return None
    return reg.get(min(counts, key=lambda pid: (-counts[pid], first[pid])))


def _from_path(reg: Registry, path: str) -> Project | None:
    # deepest segment first: /opt/bimavo-wt/nobrainr-x is about nobrainr
    for seg in reversed([s for s in path.split("/") if s]):
        hit = reg.prefix(seg)
        if hit:
            return hit
    return None


def resolve(
    reg: Registry,
    *,
    project: str | None = None,
    tags: Iterable[str] | None = None,
    source_machine: str | None = None,
    cwd: str | None = None,
) -> Project | None:
    """Map the given hints to a project, or None when nothing says which project."""
    hint = _text(project)
    if hint:
        if "/" in hint:
            return _from_path(reg, hint)
        return reg.exact(hint) or reg.prefix(hint)

    tag_list = list(tags) if isinstance(tags, (list, tuple)) else []
    hit = _best_tag(reg, tag_list, marked=True)
    if hit:
        return hit

    path = _text(cwd)
    if path:
        hit = _from_path(reg, path)
        if hit:
            return hit

    sm = (_text(source_machine) or "").lower()
    if sm and sm not in HOST_MACHINES and _SPLIT.search(sm):
        hit = reg.prefix(sm)
        if hit:
            return hit

    return _best_tag(reg, tag_list, marked=False)


def entity_project(reg: Registry, name: str, entity_type: str) -> Project | None:
    """Project an extracted entity stands for (exact alias, project-like type only)."""
    if (entity_type or "").lower() not in PROJECT_ENTITY_TYPES:
        return None
    hit = reg.exact(name)
    return hit if hit and hit.canonical in FOLD_PROJECTS else None


# ── seed + DB access ──────────────────────────────────────────────────────────
# canonical, aliases, repos, status, predecessor (canonical)
SEED: list[tuple[str, list[str], list[str], str, str | None]] = [
    ("bim-costing", ["bim_costing", "BIM Costing"], [], "abgeloest", None),
    ("bimavo", ["BIM-AVO", "bimavo-wt"], ["vicquick/bimavo"], "aktiv", "bim-costing"),
    ("nobrainr", [], ["vicquick/nobrainr"], "aktiv", None),
    ("fleet-ops", [], ["vicquick/fleet-ops"], "aktiv", None),
    ("aec-web", [], ["vicquick/aec-web"], "aktiv", None),
    ("qgis", ["qgis-web", "qgis-server", "qgis2web", "qgis-mcp", "qgis-mcp-sota", "qgis-idml-parser"],
     ["vicquick/qgis-web", "vicquick/QGIS"], "aktiv", None),
    ("immich", [], [], "aktiv", None),
    ("dawarich", ["dawarich-fork"], [], "aktiv", None),
    ("cairn", [], [], "aktiv", None),
    ("mailu", [], [], "aktiv", None),
    ("remotion", ["remotion-studio"], ["vicquick/remotion-studio"], "aktiv", None),
    ("gittree", [], ["vicquick/gittree"], "aktiv", None),
    ("stt", ["stt-web"], [], "aktiv", None),
]

_CACHE: tuple[float, Registry] | None = None
_TTL_S = 300.0


async def ensure_seed(conn: Any) -> None:
    """Insert missing seed projects and predecessor links (idempotent, never overwrites)."""
    for canonical, aliases, repos, status, _pred in SEED:
        await conn.execute(
            "INSERT INTO projects (canonical, aliases, repos, status) VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (canonical) DO NOTHING",
            canonical, aliases, repos, status,
        )
    for canonical, _a, _r, _s, pred in SEED:
        if pred:
            await conn.execute(
                "UPDATE projects p SET predecessor_id = q.id FROM projects q "
                "WHERE p.canonical = $1 AND q.canonical = $2 AND p.predecessor_id IS NULL",
                canonical, pred,
            )


async def load_registry(force: bool = False) -> Registry:
    global _CACHE
    now = time.monotonic()
    if not force and _CACHE and now - _CACHE[0] < _TTL_S:
        return _CACHE[1]
    from nobrainr.db.pool import get_pool

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, canonical, aliases, repos, machines, status, predecessor_id FROM projects"
        )
    reg = Registry([
        Project(
            id=str(r["id"]), canonical=r["canonical"], aliases=tuple(r["aliases"] or ()),
            repos=tuple(r["repos"] or ()), machines=tuple(r["machines"] or ()), status=r["status"],
            predecessor_id=str(r["predecessor_id"]) if r["predecessor_id"] else None,
        )
        for r in rows
    ])
    _CACHE = (now, reg)
    return reg


async def resolve_id(**hints: Any) -> str | None:
    """resolve() against the live registry; never raises (store path must not fail on this)."""
    try:
        hit = resolve(await load_registry(), **hints)
    except Exception:
        return None
    return hit.id if hit else None


async def filter_ids(project: str | None) -> list[str] | None:
    """Project ids a search for ``project`` may see (project + predecessors); None = no filter.

    An unknown project hint filters nothing rather than hiding everything.
    """
    if not _text(project):
        return None
    try:
        reg = await load_registry()
        hit = resolve(reg, project=project)
    except Exception:
        return None  # a broken registry must not break search: unfiltered
    return reg.lineage(hit) if hit else None


# ── backfill ──────────────────────────────────────────────────────────────────
async def _apply_chunk(conn: Any, chunk: list[tuple[str, str]], *, tries: int = 5) -> None:
    import asyncio

    import asyncpg

    ids = [c[0] for c in chunk]
    pids = [c[1] for c in chunk]
    for attempt in range(tries):
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await conn.execute(
                    "SELECT 1 FROM memories WHERE id = ANY($1::uuid[]) AND project_id IS NULL "
                    "ORDER BY id FOR UPDATE",
                    ids,
                )
                await conn.execute(
                    "INSERT INTO projects_bak_backfill (memory_id, old_project_id) "
                    "SELECT id, project_id FROM memories WHERE id = ANY($1::uuid[]) AND project_id IS NULL",
                    ids,
                )
                await conn.execute(
                    "UPDATE memories m SET project_id = u.pid FROM "
                    "unnest($1::uuid[], $2::uuid[]) AS u(mid, pid) "
                    "WHERE m.id = u.mid AND m.project_id IS NULL",
                    ids, pids,
                )
            return
        except (asyncpg.exceptions.DeadlockDetectedError,
                asyncpg.exceptions.LockNotAvailableError):
            if attempt == tries - 1:
                raise
            await asyncio.sleep(0.5 * (attempt + 1))


async def backfill(*, dry_run: bool = True, batch: int = 5000, chunk_size: int = 500) -> dict[str, Any]:
    """Set project_id on existing memories that have none, using resolve().

    Rows that already carry a project_id are never touched. Before writing, the
    ids that will change are copied to projects_bak_backfill (memory_id, old
    project_id, run_at) so the run can be undone with one UPDATE.
    Returns counts per project before/after (dry_run: the would-be counts).
    """
    from nobrainr.db.pool import get_pool

    reg = await load_registry(force=True)
    pool = await get_pool()
    async with pool.acquire() as conn:
        before = {
            (r["canonical"] or "-"): r["n"]
            for r in await conn.fetch(
                "SELECT p.canonical, count(*) AS n FROM memories m "
                "LEFT JOIN projects p ON p.id = m.project_id GROUP BY 1"
            )
        }
        planned: dict[str, int] = {}
        updates: list[tuple[str, str]] = []
        last = None
        while True:
            rows = await conn.fetch(
                "SELECT id, tags, source_machine, metadata->>'project' AS project, metadata->>'cwd' AS cwd "
                "FROM memories WHERE project_id IS NULL AND ($1::uuid IS NULL OR id > $1) ORDER BY id LIMIT $2",
                last, batch,
            )
            if not rows:
                break
            last = rows[-1]["id"]
            for r in rows:
                hit = resolve(reg, project=r["project"], tags=r["tags"] or (),
                              source_machine=r["source_machine"], cwd=r["cwd"])
                if hit:
                    updates.append((str(r["id"]), hit.id))
                    planned[hit.canonical] = planned.get(hit.canonical, 0) + 1
        if not dry_run and updates:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS projects_bak_backfill "
                "(memory_id uuid, old_project_id uuid, run_at timestamptz DEFAULT now())"
            )
            # Small transactions in id order, retried on deadlock: the live
            # scheduler writes memories at the same time (2026-12-12: one
            # 81k-row transaction deadlocked at once). Each chunk backs up and
            # updates its own rows; only rows still without project are touched.
            updates.sort()
            for i in range(0, len(updates), chunk_size):
                chunk = updates[i:i + chunk_size]
                await _apply_chunk(conn, chunk)
        after = {
            (r["canonical"] or "-"): r["n"]
            for r in await conn.fetch(
                "SELECT p.canonical, count(*) AS n FROM memories m "
                "LEFT JOIN projects p ON p.id = m.project_id GROUP BY 1"
            )
        }
    return {"dry_run": dry_run, "before": before, "planned": planned, "after": after,
            "updated": 0 if dry_run else len(updates)}


if __name__ == "__main__":  # python -m nobrainr.services.projects [--apply]
    import asyncio
    import json
    import sys

    print(json.dumps(asyncio.run(backfill(dry_run="--apply" not in sys.argv)), indent=1, sort_keys=True))
