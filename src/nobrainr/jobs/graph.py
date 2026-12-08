"""Knowledge-graph maintenance jobs: entity merge/enrichment/pruning, communities, links, edge invalidation."""

import logging
from datetime import datetime
from uuid import UUID

import numpy as np

from nobrainr.config import settings
from nobrainr.db import queries
from nobrainr.db.pool import get_pool
from nobrainr.embeddings.ollama import embed_text
from nobrainr.extraction.llm import ollama_chat
from nobrainr.jobs._common import _yield_to_live_requests

logger = logging.getLogger("nobrainr")

COOCCURRENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "has_relationship": {
            "type": "boolean",
            "description": "Whether a meaningful relationship exists between the two entities",
        },
        "relationship_type": {
            "type": "string",
            "enum": [
                "uses", "depends_on", "fixes", "part_of", "created_by",
                "deployed_on", "configured_with", "replaces", "conflicts_with",
                "runs_on", "implements",
            ],
            "description": "The relationship type if has_relationship is true",
        },
        "direction": {
            "type": "string",
            "enum": ["a_to_b", "b_to_a"],
            "description": "Direction: a_to_b means A->B, b_to_a means B->A",
        },
        "confidence": {
            "type": "number",
            "description": "Confidence in the relationship (0.5-1.0)",
        },
        "reason": {
            "type": "string",
            "description": "Brief explanation of why this relationship exists",
        },
    },
    "required": ["has_relationship"],
}

ENTITY_DESC_SCHEMA = {
    "type": "object",
    "properties": {
        "description": {
            "type": "string",
            "description": "A 2-sentence description of the entity based on its context",
        },
    },
    "required": ["description"],
}

ENTITY_MERGE_SCHEMA = {
    "type": "object",
    "properties": {
        "should_merge": {
            "type": "boolean",
            "description": "Whether these two entities refer to the same real-world thing",
        },
        "winner_name": {
            "type": "string",
            "description": "The best canonical name to keep (most specific and commonly used)",
        },
        "winner_type": {
            "type": "string",
            "description": "The correct entity type for the merged entity",
            "enum": [
                "person", "project", "technology", "concept", "file", "config",
                "error", "location", "organization", "service", "database",
                "command", "port", "container",
            ],
        },
        "reason": {
            "type": "string",
            "description": "Brief reason for the decision",
        },
    },
    "required": ["should_merge", "winner_name", "winner_type", "reason"],
}

async def entity_merging() -> dict:
    """Find and merge duplicate entities (same name different type, or high embedding similarity)."""
    model = settings.scheduler_llm_model
    pairs = await queries.get_duplicate_entities(limit=settings.entity_merging_batch_size)
    if not pairs:
        return {"merged": 0, "checked": 0, "ran_at": datetime.now().isoformat()}

    merged = 0
    checked = 0
    for pair in pairs:
        try:
            result = await ollama_chat(
                system=(
                    "You are a knowledge graph curator. Determine if two entities refer to "
                    "the same real-world thing and should be merged. Consider: same software, "
                    "same person, same concept just typed differently. If merging, pick the best "
                    "name and most accurate type."
                ),
                user=(
                    f"Entity A: \"{pair['name_a']}\" (type: {pair['type_a']}, "
                    f"linked to {pair['mem_count_a']} memories, {pair['mentions_a']} mentions)\n"
                    f"Entity B: \"{pair['name_b']}\" (type: {pair['type_b']}, "
                    f"linked to {pair['mem_count_b']} memories, {pair['mentions_b']} mentions)\n"
                    f"Embedding similarity: {pair.get('similarity', 0):.3f}\n\n"
                    "Are these the same thing? If so, which name and type to keep?"
                ),
                schema=ENTITY_MERGE_SCHEMA,
                model=model,
                timeout=600.0,
                think=False,
            )

            id_a = str(pair["id_a"])
            id_b = str(pair["id_b"])

            if result.get("should_merge"):
                # Pick winner: the one with more memory links, or the one matching the LLM's preferred name
                a_is_winner = pair["mem_count_a"] >= pair["mem_count_b"]
                winner_id = id_a if a_is_winner else id_b
                loser_id = id_b if a_is_winner else id_a

                await queries.merge_entities(winner_id, loser_id)

                # Update winner's type if LLM suggested a better one
                winner_type = result.get("winner_type")
                winner_name = result.get("winner_name")
                if winner_type or winner_name:
                    pool = await get_pool()
                    async with pool.acquire() as conn:
                        if winner_type:
                            await conn.execute(
                                "UPDATE entities SET entity_type = $1 WHERE id = $2",
                                winner_type, UUID(winner_id),
                            )
                        if winner_name:
                            await conn.execute(
                                "UPDATE entities SET name = $1, canonical_name = $2 WHERE id = $3",
                                winner_name, winner_name.lower().strip(), UUID(winner_id),
                            )

                merged += 1
                logger.info(
                    "Merged entity '%s' (%s) into '%s' (%s)",
                    pair["name_b"] if a_is_winner else pair["name_a"],
                    pair["type_b"] if a_is_winner else pair["type_a"],
                    pair["name_a"] if a_is_winner else pair["name_b"],
                    pair["type_a"] if a_is_winner else pair["type_b"],
                )
            else:
                await queries.mark_entity_merge_checked(id_a, id_b)

            checked += 1
        except Exception:
            logger.exception("entity_merging failed for pair %s/%s", pair["name_a"], pair["name_b"])
        await _yield_to_live_requests()

    return {"merged": merged, "checked": checked, "ran_at": datetime.now().isoformat()}

async def entity_enrichment() -> dict:
    """Generate descriptions for entities that lack them."""
    model = settings.scheduler_llm_model
    entities = await queries.get_underdescribed_entities(settings.entity_enrichment_batch_size)
    if not entities:
        return {"enriched": 0, "ran_at": datetime.now().isoformat()}

    count = 0
    for ent in entities:
        try:
            contents = ent.get("memory_contents", [])
            context_text = "\n---\n".join(c[:300] for c in contents[:5])

            result = await ollama_chat(
                system=(
                    "You are a knowledge graph curator. Write a concise 2-sentence description "
                    "for the given entity based on the context from related memories."
                ),
                user=(
                    f"Entity: {ent['name']} (type: {ent['entity_type']})\n\n"
                    f"Context from related memories:\n{context_text}\n\n"
                    "Write a 2-sentence description."
                ),
                schema=ENTITY_DESC_SCHEMA,
                model=model,
                timeout=600.0,
                think=False,
            )

            desc = result.get("description", "").strip()
            if desc and len(desc) > 10:
                await queries.update_entity_description(ent["id"], desc)
                # Re-embed the entity with its new description
                embedding = await embed_text(f"{ent['name']}: {desc}")
                pool = await get_pool()
                async with pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE entities SET embedding = $1 WHERE id = $2",
                        np.array(embedding, dtype=np.float32),
                        UUID(ent["id"]),
                    )
                count += 1
        except Exception:
            logger.exception("entity_enrichment failed for %s", ent["name"])
        await _yield_to_live_requests()

    return {"enriched": count, "candidates": len(entities), "ran_at": datetime.now().isoformat()}

async def entity_pruning() -> dict:
    """Prune low-value noise entities (<=1 memory link, older than 72h)."""
    result = await queries.prune_noise_entities(min_age_hours=72)  # 3 days for cross-session knowledge
    return {
        "entities_pruned": result["entities_pruned"],
        "orphan_relations_removed": result["orphan_relations_removed"],
        "ran_at": datetime.now().isoformat(),
    }

# ──────────────────────────────────────────────
# Community detection (GraphRAG)
# ──────────────────────────────────────────────

async def community_detection() -> dict:
    """Detect entity communities using Louvain and generate summaries."""
    from nobrainr.services.communities import detect_communities, generate_community_summaries

    import time
    # Leave 15 min of the 180 min job timeout as headroom: GPU-yield parks
    # make the summary loop's length unpredictable, and hitting the hard
    # timeout marks the whole run failed even though work was saved.
    deadline = time.monotonic() + 165 * 60
    result = await detect_communities(min_community_size=3, resolution=1.5)
    if result["communities"] > 0:
        # 2026-10-07: cut 500->150. Each of up to 500 sequential ollama_chat
        # calls can individually park up to gpu_yield_max_wait_s (1800s)
        # behind live GPU use — this loop is why community_summaries never
        # got written in any of the last 5 runs (the DB write only happens
        # after the whole loop finishes). The existing accumulate-don't-
        # DELETE UPSERT (biggest communities first) already makes a lower
        # cap safe: remaining communities get covered over the next 2-3
        # weekly cycles instead of one, no data loss.
        summary_result = await generate_community_summaries(
            max_communities=150, deadline=deadline,
        )
        result["summaries"] = summary_result

    # Invalidate graph layout cache — communities changed, layout needs recomputation
    import os
    _cache = "/tmp/nobrainr_graph_cache.json"
    if os.path.exists(_cache):
        os.remove(_cache)
        logger.info("Graph cache invalidated after community detection")

    result["ran_at"] = datetime.now().isoformat()
    return result

# ──────────────────────────────────────────────
# Co-occurrence relationship inference
# ──────────────────────────────────────────────

async def cooccurrence_linking() -> dict:
    """Find entity pairs co-occurring in 3+ memories without edges, use LLM to classify."""
    model = settings.scheduler_llm_model
    # Was hardcoded to 30 while settings.cooccurrence_batch_size sat unused.
    # Batch size matters here: the candidate backlog was ~77k pairs, so at
    # 30/run x ~9 runs/day it would take ~285 days to work through even once
    # the rejection-memo below stops the job re-judging the same top-30.
    pairs = await queries.get_unlinked_cooccurrences(
        min_shared=3, limit=settings.cooccurrence_batch_size
    )
    if not pairs:
        return {"status": "no_pairs", "ran_at": datetime.now().isoformat()}

    created = 0
    skipped = 0        # LLM judged them unrelated — memoized, never re-asked
    no_context = 0     # transient: sample memories had no usable content
    errors = 0

    for pair in pairs:
        await _yield_to_live_requests()

        # Build context from sample memories
        context_snippets = "\n---\n".join(
            snippet for snippet in pair["sample_contents"] if snippet
        )
        if not context_snippets:
            # Deliberately NOT memoized: an empty snippet is missing data,
            # not a verdict. If the content appears later the pair should be
            # judged on its merits rather than being permanently excluded.
            no_context += 1
            continue

        prompt = (
            f"Entity A: {pair['entity_a_name']} (type: {pair['entity_a_type']})\n"
            f"Entity B: {pair['entity_b_name']} (type: {pair['entity_b_type']})\n"
            f"These two entities co-occur in {pair['shared_count']} memories.\n\n"
            f"Sample memories where both appear:\n{context_snippets}\n\n"
            f"Based on the evidence above, determine if a meaningful, specific "
            f"relationship exists between Entity A and Entity B. "
            f"Only say yes if the evidence clearly supports it."
        )

        try:
            result = await ollama_chat(
                system=(
                    "You classify relationships between entities in a knowledge graph. "
                    "Given two entities and sample memories where both appear, determine if "
                    "a specific relationship exists. Be precise — only confirm relationships "
                    "that the evidence clearly supports. Choose the most specific relationship "
                    "type that fits."
                ),
                user=prompt,
                schema=COOCCURRENCE_SCHEMA,
                model=model,
                think=False,
            )

            if result.get("has_relationship") and result.get("relationship_type"):
                rel_type = result["relationship_type"]
                confidence = min(max(result.get("confidence", 0.7), 0.5), 1.0)
                direction = result.get("direction", "a_to_b")

                if direction == "b_to_a":
                    source_id = pair["entity_b_id"]
                    target_id = pair["entity_a_id"]
                else:
                    source_id = pair["entity_a_id"]
                    target_id = pair["entity_b_id"]

                await queries.store_entity_relation(
                    source_id,
                    target_id,
                    rel_type,
                    confidence=confidence,
                    properties={
                        "source": "cooccurrence_inference",
                        "shared_memories": pair["shared_count"],
                        "reason": result.get("reason", ""),
                    },
                )
                created += 1
                logger.info(
                    "Co-occurrence link: %s -[%s]-> %s (confidence=%.2f, shared=%d)",
                    pair["entity_a_name"] if direction == "a_to_b" else pair["entity_b_name"],
                    rel_type,
                    pair["entity_b_name"] if direction == "a_to_b" else pair["entity_a_name"],
                    confidence,
                    pair["shared_count"],
                )
            else:
                # Record the "no" so this pair is never re-judged. Before
                # this, a rejection left no trace and the same top-30 by
                # shared_count returned every run, making the ~77k pairs
                # behind them unreachable.
                await queries.store_entity_pair_rejection(
                    pair["entity_a_id"],
                    pair["entity_b_id"],
                    reason=result.get("reason") or None,
                    shared_count=pair.get("shared_count"),
                    model=model,
                )
                skipped += 1

        except Exception:
            logger.exception(
                "Co-occurrence classification failed for %s / %s",
                pair["entity_a_name"], pair["entity_b_name"],
            )
            errors += 1

    return {
        "status": "completed",
        "pairs_evaluated": len(pairs),
        "relationships_created": created,
        "skipped": skipped,
        "no_context": no_context,
        "errors": errors,
        "ran_at": datetime.now().isoformat(),
    }

# ──────────────────────────────────────────────
# Hub dampening (entity specificity scoring)
# ──────────────────────────────────────────────


async def hub_dampening() -> dict:
    """Compute IDF-like specificity scores for all entities.

    Entities appearing in many memories (Python, Docker) get low specificity.
    Niche entities (pgRouting, IfcOpenShell) get high specificity.
    Used by co-occurrence linking to skip hub-hub pairs and by graph search
    to weight results by specificity.
    """
    result = await queries.compute_entity_specificity()
    result["ran_at"] = datetime.now().isoformat()
    return result

# ──────────────────────────────────────────────
# Cross-community bridge detection
# ──────────────────────────────────────────────


async def bridge_detection() -> dict:
    """Find entities that bridge multiple communities in the knowledge graph.

    Bridge entities are the most valuable nodes — they connect different topic
    clusters and enable cross-domain knowledge discovery. Requires community_detection
    to have run at least once.
    """
    bridges = await queries.find_bridge_entities(min_communities=2, limit=200)
    return {
        "bridges_found": len(bridges),
        "top_bridges": [
            {"name": b["name"], "type": b["entity_type"], "communities": b["communities_bridged"]}
            for b in bridges[:10]
        ],
        "ran_at": datetime.now().isoformat(),
    }

# ──────────────────────────────────────────────
# Community assignment — incremental (2026-07-05)
# ──────────────────────────────────────────────
async def community_assign() -> dict:
    """Assign new entities to communities via label propagation (SQL-only)."""
    from nobrainr.services.communities import assign_new_entities_incremental

    result = await assign_new_entities_incremental()
    result["ran_at"] = datetime.now().isoformat()
    return result

# ──────────────────────────────────────────────
# edge_invalidation (P2 completion, 2026-08-14) — Graphiti-style temporal
# conflict resolution for graph edges. The closed predicate vocabulary
# (commit 3bf6003) and pair-constrained dedup already hold; what was
# missing is the third leg: when reality moves (nobrainr RUNS_ON docker →
# migrated hosts), BOTH edges stay valid forever and the graph serves
# stale truth. This job finds (source, contending-predicate) groups with
# multiple valid targets whose source memories are far apart in time and
# asks the LLM which edges reflect CURRENT reality. Losers get
# valid=false + verdict — never deleted, the graph keeps its history.
# ──────────────────────────────────────────────

# Predicates where multiple simultaneous targets are SUSPICIOUS (not
# impossible — the judge decides): a thing usually runs/deploys on one
# platform per epoch, and "replaces" chains go stale as successors land.
_CONTENDING_PREDICATES = ("runs_on", "deployed_on", "replaces", "configured_with")

_EDGE_VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "status": {"type": "string",
                               "enum": ["current", "outdated", "both_valid"]},
                },
                "required": ["i", "status"],
            },
        }
    },
    "required": ["verdicts"],
}

_EDGE_VERDICT_SYSTEM = (
    "You review knowledge-graph edges that share a source entity and "
    "predicate but point at different targets. Using each edge's evidence "
    "snippet and date, decide per edge: 'current' (still true), 'outdated' "
    "(was true, a newer edge supersedes it), or 'both_valid' (genuinely "
    "coexist, e.g. layered platforms). Be conservative: 'outdated' only "
    "when a newer edge clearly supersedes — dates alone do not prove "
    "supersession."
)

async def edge_invalidation() -> dict:
    pool = await get_pool()
    out = {"groups": 0, "reviewed": 0, "invalidated": 0,
           "ran_at": datetime.now().isoformat()}

    async with pool.acquire() as conn:
        groups = await conn.fetch(
            """
            SELECT er.source_entity_id, er.relationship_type,
                   count(*) AS n_targets
            FROM entity_relations er
            JOIN memories m ON m.id = er.source_memory
            WHERE er.valid
              AND er.llm_reviewed_at IS NULL
              AND er.relationship_type = ANY($1::text[])
            GROUP BY er.source_entity_id, er.relationship_type
            HAVING count(DISTINCT er.target_entity_id) >= 2
               AND max(m.created_at) - min(m.created_at) > interval '30 days'
            ORDER BY count(*) DESC
            LIMIT $2
            """,
            list(_CONTENDING_PREDICATES),
            settings.edge_invalidation_batch_size,
        )

    for g in groups:
        async with pool.acquire() as conn:
            edges = await conn.fetch(
                """
                SELECT er.id, er.relationship_type,
                       es.name AS source_name, et.name AS target_name,
                       m.created_at::date AS evidence_date,
                       left(COALESCE(m.summary, m.content, ''), 200) AS evidence
                FROM entity_relations er
                JOIN entities es ON es.id = er.source_entity_id
                JOIN entities et ON et.id = er.target_entity_id
                LEFT JOIN memories m ON m.id = er.source_memory
                WHERE er.source_entity_id = $1
                  AND er.relationship_type = $2
                  AND er.valid
                ORDER BY m.created_at ASC NULLS FIRST
                """,
                g["source_entity_id"], g["relationship_type"],
            )
        if len(edges) < 2:
            continue
        listing = "\n".join(
            f"[{i}] {e['source_name']} {e['relationship_type'].upper()} "
            f"{e['target_name']} (evidence {e['evidence_date']}): {e['evidence']}"
            for i, e in enumerate(edges)
        )
        await _yield_to_live_requests()
        try:
            resp = await ollama_chat(
                system=_EDGE_VERDICT_SYSTEM,
                user=f"Edges:\n{listing}",
                schema=_EDGE_VERDICT_SCHEMA,
                temperature=0.2,
            )
        except Exception:
            logger.exception("edge_invalidation LLM failed for group %s",
                             g["source_entity_id"])
            continue
        out["groups"] += 1
        by_idx = {v.get("i"): v.get("status") for v in resp.get("verdicts", [])}
        async with pool.acquire() as conn:
            for i, e in enumerate(edges):
                status = by_idx.get(i)
                if status not in ("current", "outdated", "both_valid"):
                    continue
                out["reviewed"] += 1
                if status == "outdated":
                    out["invalidated"] += 1
                await conn.execute(
                    """
                    UPDATE entity_relations
                    SET valid = ($2 != 'outdated'),
                        llm_verdict = $2,
                        llm_reviewed_at = now()
                    WHERE id = $1
                    """,
                    e["id"], status,
                )
    return out
