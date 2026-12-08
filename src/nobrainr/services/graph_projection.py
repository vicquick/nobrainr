"""Knowledge-graph 2D layout and 3D galaxy projection service.

Owns server-side Louvain/spring graph layout caching (full + compact parallel-
array serialization), stale-while-revalidate background refresh, and the
embeddings -> PCA -> UMAP -> 3D galaxy projection cache.

Decoupled from Starlette/ASGI so startup warmers (``dashboard/app.py``) and
background refreshers call this service directly without fabricating fake
``starlette.requests.Request`` objects.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import time as _time
from collections import defaultdict

from nobrainr.db import queries
from nobrainr.db.pool import get_pool

log = logging.getLogger(__name__)

_GRAPH_CACHE_PATH = "/app/graph_cache/graph.json"
_GRAPH_KOMPAKT_FORMAT = "compact-1"
_graph_refresh_task: asyncio.Task | None = None

_GALAXY_CACHE_PATH = "/tmp/nobrainr_galaxy_cache.json"
_GALAXY_CACHE_GZ_PATH = "/tmp/nobrainr_galaxy_cache.json.gz"
_galaxy_recomputing = False


def _read_file_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def graph_kompakt(data: dict) -> dict:
    """Serialize the graph as parallel arrays instead of per-node/edge objects.

    Cuts wire size ~7x by replacing edge UUID triplets with integer node
    indices and rounding layout coordinates to 1 decimal place.
    """
    nodes = [n["data"] for n in data.get("nodes", [])]
    index = {n["id"]: i for i, n in enumerate(nodes)}
    labels: dict[str, int] = {}
    source: list[int] = []
    target: list[int] = []
    label: list[int] = []
    confidence: list[float | None] = []
    for edge in data.get("edges", []):
        d = edge["data"]
        s, t = index.get(d.get("source")), index.get(d.get("target"))
        if s is None or t is None:
            continue
        source.append(s)
        target.append(t)
        label.append(labels.setdefault(d.get("label") or "", len(labels)))
        c = d.get("confidence")
        confidence.append(round(c, 2) if isinstance(c, (int, float)) else None)

    def col(field: str, default=None) -> list:
        return [n.get(field, default) for n in nodes]

    def coord(field: str) -> list[float]:
        return [round(float(n.get(field) or 0.0), 1) for n in nodes]

    return {
        "format": _GRAPH_KOMPAKT_FORMAT,
        "nodes": {
            "id": col("id"),
            "label": col("label"),
            "type": col("type"),
            "description": col("description"),
            "mention_count": col("mention_count", 0),
            "x": coord("x"),
            "y": coord("y"),
            "community": col("community", -1),
        },
        "edges": {
            "source": source,
            "target": target,
            "label": label,
            "confidence": confidence,
        },
        "edge_labels": list(labels),
    }


def _graph_kompakt_bytes(path: str) -> bytes:
    """Compact form of the cached graph, kept in a sibling ``.compact`` file."""
    kompakt = path + ".compact"
    try:
        if os.path.getmtime(kompakt) >= os.path.getmtime(path):
            raw = _read_file_bytes(kompakt)
            if raw[:1] == b"{" and raw.rstrip()[-1:] == b"}":
                return raw
    except OSError:
        pass
    with open(path, "rb") as f:
        data = json.load(f)
    raw = json.dumps(graph_kompakt(data), separators=(",", ":"), ensure_ascii=False).encode()
    try:
        tmp = f"{kompakt}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, kompakt)
    except OSError:
        log.warning("Could not write %s; serving the compact graph uncached", kompakt, exc_info=True)
    return raw


async def compute_graph_layout_data(
    *,
    min_connections: int = 1,
    max_nodes: int = 3500,
    connected_only: bool = True,
    cache_path: str = _GRAPH_CACHE_PATH,
) -> dict:
    """Fetch entities, star-expand to ``max_nodes``, drop tiny components,
    compute Louvain + spring layout on a worker thread, and write cache."""
    import networkx as nx

    from nobrainr.layout import compute_graph_layout

    t0 = _time.monotonic()
    data = await queries.get_all_entities_for_graph(min_connections=min_connections)

    if len(data["nodes"]) > max_nodes:
        adj: dict = defaultdict(set)
        for e in data["edges"]:
            adj[e["data"]["source"]].add(e["data"]["target"])
            adj[e["data"]["target"]].add(e["data"]["source"])

        data["nodes"].sort(key=lambda n: n["data"].get("mention_count") or 0, reverse=True)
        all_node_map = {n["data"]["id"]: n for n in data["nodes"]}

        n_hubs = min(800, max_nodes // 4)
        hub_ids: set[str] = {n["data"]["id"] for n in data["nodes"][:n_hubs]}

        kept_ids: set[str] = set(hub_ids)
        for hub_id in hub_ids:
            if len(kept_ids) >= max_nodes:
                break
            for nbr in adj[hub_id]:
                if nbr in all_node_map:
                    kept_ids.add(nbr)
                    if len(kept_ids) >= max_nodes:
                        break

        if len(kept_ids) < max_nodes:
            for n in data["nodes"]:
                if n["data"]["id"] not in kept_ids:
                    kept_ids.add(n["data"]["id"])
                    if len(kept_ids) >= max_nodes:
                        break

        data["nodes"] = [n for n in data["nodes"] if n["data"]["id"] in kept_ids]
        data["edges"] = [
            e
            for e in data["edges"]
            if e["data"]["source"] in kept_ids and e["data"]["target"] in kept_ids
        ]

    if connected_only:
        node_ids_in_edges: set[str] = set()
        for edge in data["edges"]:
            node_ids_in_edges.add(edge["data"]["source"])
            node_ids_in_edges.add(edge["data"]["target"])
        data["nodes"] = [n for n in data["nodes"] if n["data"]["id"] in node_ids_in_edges]

    g = nx.Graph()
    node_set = {n["data"]["id"] for n in data["nodes"]}
    for n in data["nodes"]:
        g.add_node(n["data"]["id"])
    for e in data["edges"]:
        s, t = e["data"]["source"], e["data"]["target"]
        if s in node_set and t in node_set:
            g.add_edge(s, t)
    keep_ids: set[str] = set()
    for comp in nx.connected_components(g):
        if len(comp) >= 6:
            keep_ids |= comp
    if keep_ids:
        data["nodes"] = [n for n in data["nodes"] if n["data"]["id"] in keep_ids]
        data["edges"] = [
            e
            for e in data["edges"]
            if e["data"]["source"] in keep_ids and e["data"]["target"] in keep_ids
        ]

    layout = await asyncio.to_thread(compute_graph_layout, data["nodes"], data["edges"])

    for node in data["nodes"]:
        nid = node["data"]["id"]
        if nid in layout:
            node["data"]["x"] = layout[nid]["x"]
            node["data"]["y"] = layout[nid]["y"]
            node["data"]["community"] = layout[nid]["community"]
        else:
            node["data"]["x"] = 0.0
            node["data"]["y"] = 0.0
            node["data"]["community"] = -1

    elapsed = _time.monotonic() - t0
    log.info(
        "Graph layout computed in %.1fs (%d nodes, %d edges)",
        elapsed,
        len(data["nodes"]),
        len(data["edges"]),
    )

    try:
        with open(cache_path, "w") as f:
            json.dump(data, f)
        log.info("Graph cache saved to %s", cache_path)
    except Exception:
        log.warning("Failed to save graph cache", exc_info=True)

    return data


def schedule_graph_refresh(cache_path: str = _GRAPH_CACHE_PATH) -> None:
    """Recompute the graph layout in the background (at most one active task)."""
    global _graph_refresh_task
    if _graph_refresh_task is not None and not _graph_refresh_task.done():
        return

    async def _run() -> None:
        try:
            await compute_graph_layout_data(cache_path=cache_path)
        except Exception:
            log.warning("Background graph refresh failed; keeping the old cache", exc_info=True)

    _graph_refresh_task = asyncio.create_task(_run())


async def load_graph_cached_bytes(
    *,
    kompakt: bool = False,
    cache_path: str = _GRAPH_CACHE_PATH,
    stale_after_s: int = 86400,
    on_stale=None,
) -> tuple[bytes, int] | None:
    """Read cached graph bytes if present and valid, triggering SWR refresh if stale."""
    if not os.path.exists(cache_path):
        return None
    cache_age = _time.time() - os.path.getmtime(cache_path)
    try:
        raw = await asyncio.to_thread(
            _graph_kompakt_bytes if kompakt else _read_file_bytes,
            cache_path,
        )
        if raw[:1] == b"{" and raw.rstrip()[-1:] == b"}":
            if cache_age >= stale_after_s:
                if on_stale is not None:
                    on_stale()
                else:
                    schedule_graph_refresh(cache_path=cache_path)
            log.info("Serving graph from cache (%.0fs old, %d bytes)", cache_age, len(raw))
            return raw, int(cache_age)
    except Exception:
        pass
    return None


async def warm_graph_cache(cache_path: str = _GRAPH_CACHE_PATH) -> bool:
    """Pre-compute graph layout cache if missing. Returns True if computed."""
    if os.path.exists(cache_path):
        return False
    await compute_graph_layout_data(cache_path=cache_path)
    return True


def _galaxy_reduce(matrix, count: int, dim: int):
    """PCA -> 50d -> UMAP -> 3d, normalized to [-1, 1]. Blocking; call via thread."""
    import numpy as np
    from sklearn.decomposition import PCA as SkPCA

    log.info("Galaxy: reducing %d points from %dd to 3d...", count, dim)

    pca_dim = min(50, dim, count - 1)
    pca = SkPCA(n_components=pca_dim)
    pca50 = pca.fit_transform(matrix)
    log.info(
        "Galaxy: PCA %dd → %dd (%.1f%% variance)",
        dim,
        pca_dim,
        pca.explained_variance_ratio_.sum() * 100,
    )

    try:
        from umap import UMAP

        reducer = UMAP(
            n_components=3,
            n_neighbors=15,
            min_dist=0.1,
            metric="euclidean",
            random_state=42,
            n_epochs=200,
            n_jobs=-1,
            low_memory=True,
        )
        coords = reducer.fit_transform(pca50)
        log.info("Galaxy: UMAP → 3d complete")
    except ImportError:
        log.warning("Galaxy: umap-learn not installed, falling back to PCA-only 3d")
        coords = SkPCA(n_components=3).fit_transform(pca50)
    except Exception as exc:
        log.warning("Galaxy: UMAP failed (%s), falling back to PCA-only 3d", exc)
        coords = SkPCA(n_components=3).fit_transform(pca50)

    max_abs = np.abs(coords).max()
    if max_abs > 0:
        coords = (coords / max_abs).astype(np.float32)

    return coords


galaxy_reduce = _galaxy_reduce


async def _compute_galaxy(
    limit: int,
    *,
    cache_path: str = _GALAXY_CACHE_PATH,
    cache_gz_path: str = _GALAXY_CACHE_GZ_PATH,
) -> dict:
    """Run embeddings -> PCA -> UMAP pipeline and write plain + gzipped caches."""
    import numpy as np

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, embedding::float4[]::float8[] as emb, category, tier,
                   COALESCE(summary, LEFT(content, 80)) as summary,
                   source_type, importance
            FROM memories
            WHERE embedding IS NOT NULL
            ORDER BY COALESCE(importance, 0.5) DESC, created_at DESC
            LIMIT $1
            """,
            limit,
        )

    if not rows:
        return {"count": 0, "positions": [], "categories": [], "ids": []}

    count = len(rows)
    dim = len(rows[0]["emb"])
    matrix = np.zeros((count, dim), dtype=np.float32)
    categories = []
    tiers = []
    ids = []
    summaries = []
    importances = []

    for i, row in enumerate(rows):
        emb = row["emb"]
        if emb and len(emb) == dim:
            matrix[i] = emb
        categories.append(row["category"] or "other")
        tiers.append(row["tier"] if row["tier"] is not None else 2)
        ids.append(str(row["id"]))
        summaries.append(row["summary"] or "")
        importances.append(float(row["importance"]) if row["importance"] else 0.5)

    coords = await asyncio.to_thread(_galaxy_reduce, matrix, count, dim)
    positions = [round(float(v), 4) for v in coords.flatten()]

    result = {
        "count": count,
        "positions": positions,
        "categories": categories,
        "tiers": tiers,
        "ids": ids,
        "summaries": summaries,
        "importances": [round(v, 3) for v in importances],
    }

    def _write_cache() -> None:
        payload = json.dumps(result, separators=(",", ":")).encode()
        with open(cache_path, "wb") as f:
            f.write(payload)
        with open(cache_gz_path, "wb") as f:
            f.write(gzip.compress(payload, 6))

    try:
        await asyncio.to_thread(_write_cache)
    except Exception:
        pass

    return result


compute_galaxy = _compute_galaxy


def schedule_galaxy_refresh(limit: int = 10000) -> None:
    """Trigger a single-flight background galaxy recompute."""
    global _galaxy_recomputing
    if _galaxy_recomputing:
        return
    _galaxy_recomputing = True

    async def _refresh() -> None:
        global _galaxy_recomputing
        try:
            await _compute_galaxy(limit)
            log.info("Galaxy: background SWR refresh complete")
        except Exception:
            log.exception("Galaxy: background SWR refresh failed")
        finally:
            _galaxy_recomputing = False

    asyncio.create_task(_refresh())


async def warm_galaxy_cache(limit: int = 10000) -> dict:
    """Pre-warm the 3D galaxy projection cache without ASGI Request objects."""
    return await _compute_galaxy(limit)
