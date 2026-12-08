"""Knowledge distillation jobs: synthesis, insights, fact extraction, ChatGPT/procedural distillation."""

import logging
from datetime import datetime
from uuid import UUID

from nobrainr.config import settings
from nobrainr.db import queries
from nobrainr.db.pool import get_pool
from nobrainr.embeddings.ollama import embed_text
from nobrainr.extraction.llm import ollama_chat
from nobrainr.jobs._common import _hostname, _yield_to_live_requests

logger = logging.getLogger("nobrainr")

SYNTHESIS_SCHEMA = {
    "type": "object",
    "properties": {
        "insight": {
            "type": "string",
            "description": "A higher-level insight synthesized from the memories",
        },
        "confidence": {
            "type": "number",
            "description": "Confidence in the insight (0-1)",
        },
    },
    "required": ["insight", "confidence"],
}

INSIGHT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_useful": {
            "type": "boolean",
            "description": "Whether a reusable learning can be extracted",
        },
        "learning": {
            "type": "string",
            "description": "The reusable learning or insight (empty if not useful)",
        },
        "category": {
            "type": "string",
            "description": "Category: debugging, architecture, tooling, infrastructure, patterns",
        },
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Relevant tags for the learning",
        },
    },
    "required": ["is_useful", "learning", "category", "tags"],
}

async def synthesis() -> dict:
    """Synthesize higher-level insights from entity-linked memory clusters."""
    model = settings.scheduler_llm_model
    candidates = await queries.get_synthesis_candidates(settings.synthesis_batch_size)
    if not candidates:
        return {"synthesized": 0, "ran_at": datetime.now().isoformat()}

    count = 0
    for cand in candidates:
        try:
            # Limit memory content to avoid blowing context
            contents = cand.get("memory_contents", [])
            truncated = [c[:500] for c in contents[:5]]
            memories_text = "\n---\n".join(truncated)

            result = await ollama_chat(
                system=(
                    "You are a knowledge synthesizer. Given multiple memories about an entity, "
                    "produce a single higher-level insight that captures the key pattern or lesson."
                ),
                user=(
                    f"Entity: {cand['entity_name']} ({cand['entity_type']})\n\n"
                    f"Related memories:\n{memories_text}\n\n"
                    "Synthesize a higher-level insight from these memories."
                ),
                schema=SYNTHESIS_SCHEMA,
                model=model,
                timeout=120.0,
            )

            insight = result.get("insight", "").strip()
            if insight and result.get("confidence", 0) >= 0.4:
                embedding = await embed_text(insight)
                await queries.store_memory(
                    content=insight,
                    embedding=embedding,
                    summary=f"Synthesis: {cand['entity_name']}",
                    source_type="synthesis",
                    source_machine=settings.source_machine or _hostname(),
                    category="insight",
                    tags=["synthesized", cand["entity_type"]],
                    confidence=result.get("confidence", 0.7),
                    metadata={"source_entity": cand["entity_name"]},
                )
                # Log synthesis event for cooldown tracking
                await queries.log_agent_event(
                    event_type="synthesis",
                    description=f"Synthesized insight for {cand['entity_name']}",
                    agent_id="scheduler",
                    category="system",
                    metadata={"entity_id": cand["entity_id"]},
                )
                count += 1
        except Exception:
            logger.exception("synthesis failed for entity %s", cand["entity_name"])
        await _yield_to_live_requests()

    return {"synthesized": count, "candidates": len(candidates), "ran_at": datetime.now().isoformat()}

async def insight_extraction() -> dict:
    """Extract reusable learnings from agent events."""
    model = settings.scheduler_llm_model
    events = await queries.get_unprocessed_events(settings.insight_extraction_batch_size)
    if not events:
        return {"extracted": 0, "processed": 0, "ran_at": datetime.now().isoformat()}

    extracted = 0
    processed = 0
    for event in events:
        try:
            desc = event.get("description", "")
            meta = event.get("metadata", {})
            event_text = f"Event type: {event['event_type']}\n"
            event_text += f"Description: {desc}\n"
            if meta:
                # Include relevant metadata fields
                for key in ("files_edited", "edit_count", "machine", "error", "task"):
                    if key in meta:
                        event_text += f"{key}: {meta[key]}\n"

            result = await ollama_chat(
                system=(
                    "You are a learning extractor. Given an agent activity event, determine if "
                    "there's a reusable learning or insight worth remembering. Be selective — "
                    "only extract genuinely useful patterns, not routine activities."
                ),
                user=(
                    f"Analyze this agent event for reusable learnings:\n\n{event_text}\n\n"
                    "Return is_useful=false if this is routine or not noteworthy."
                ),
                schema=INSIGHT_SCHEMA,
                model=model,
                timeout=600.0,
                think=False,
            )

            if result.get("is_useful") and result.get("learning"):
                learning = result["learning"].strip()
                embedding = await embed_text(learning)
                tags = result.get("tags", [])
                tags.append("auto-extracted")
                await queries.store_memory(
                    content=learning,
                    embedding=embedding,
                    source_type="insight",
                    source_machine=settings.source_machine or _hostname(),
                    category=result.get("category", "learned-pattern"),
                    tags=tags,
                    confidence=0.7,
                    metadata={"source_event_id": event["id"]},
                )
                extracted += 1

            await queries.mark_event_processed(event["id"])
            processed += 1
        except Exception:
            logger.exception("insight_extraction failed for event %s", event["id"][:8])
        await _yield_to_live_requests()

    return {
        "extracted": extracted,
        "processed": processed,
        "ran_at": datetime.now().isoformat(),
    }

CROSS_MACHINE_SCHEMA = {
    "type": "object",
    "properties": {
        "has_insight": {
            "type": "boolean",
            "description": "Whether a meaningful cross-machine pattern exists",
        },
        "insight": {
            "type": "string",
            "description": "The cross-machine insight or pattern discovered",
        },
        "machines_involved": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Which machines contributed to this insight",
        },
    },
    "required": ["has_insight", "insight", "machines_involved"],
}

EXTRACTION_QUALITY_SCHEMA = {
    "type": "object",
    "properties": {
        "is_valid": {
            "type": "boolean",
            "description": "Whether the entity was correctly extracted from the memory",
        },
        "correct_type": {
            "type": "string",
            "enum": [
                "person", "project", "technology", "concept", "file", "config",
                "error", "location", "organization", "service", "database",
                "command", "port", "container",
            ],
            "description": "The correct entity type if mistyped, or same if correct",
        },
        "confidence": {
            "type": "number",
            "description": "Confidence that this entity belongs to this memory (0-1)",
        },
    },
    "required": ["is_valid", "correct_type", "confidence"],
}

async def cross_machine_insights() -> dict:
    """Discover patterns that span multiple machines/agents."""
    model = settings.scheduler_llm_model
    clusters = await queries.get_cross_machine_clusters(
        settings.cross_machine_batch_size
    )
    if not clusters:
        return {"insights": 0, "checked": 0, "ran_at": datetime.now().isoformat()}

    count = 0
    for cluster in clusters:
        try:
            machines = cluster.get("machines", [])
            contents = cluster.get("memory_contents", [])
            memories_text = "\n---\n".join(c[:300] for c in contents[:6])

            result = await ollama_chat(
                system=(
                    "You are a cross-system analyst. Given memories about the same entity from "
                    "different machines/agents, identify patterns, discrepancies, or insights that "
                    "only become visible when comparing across sources. Focus on actionable findings."
                ),
                user=(
                    f"Entity: {cluster['entity_name']} ({cluster['entity_type']})\n"
                    f"Seen on machines: {', '.join(str(m) for m in machines)}\n\n"
                    f"Memories:\n{memories_text}\n\n"
                    "What cross-machine patterns or insights emerge?"
                ),
                schema=CROSS_MACHINE_SCHEMA,
                model=model,
                timeout=120.0,
            )

            if result.get("has_insight") and result.get("insight"):
                insight = result["insight"].strip()
                embedding = await embed_text(insight)
                await queries.store_memory(
                    content=insight,
                    embedding=embedding,
                    summary=f"Cross-machine: {cluster['entity_name']}",
                    source_type="cross_machine_insight",
                    source_machine=settings.source_machine or _hostname(),
                    category="insight",
                    tags=["cross-machine", cluster["entity_type"]] + [str(m) for m in machines],
                    confidence=0.75,
                    metadata={
                        "entity_id": str(cluster["entity_id"]),
                        "machines": [str(m) for m in machines],
                    },
                )
                count += 1
        except Exception:
            logger.exception("cross_machine_insights failed for %s", cluster["entity_name"])
        await _yield_to_live_requests()

    return {"insights": count, "checked": len(clusters), "ran_at": datetime.now().isoformat()}

async def extraction_quality() -> dict:
    """Validate extraction quality by sampling recent entities."""
    model = settings.scheduler_llm_model
    samples = await queries.get_extraction_samples(
        settings.quality_batch_size
    )
    if not samples:
        return {"validated": 0, "invalid": 0, "ran_at": datetime.now().isoformat()}

    validated = 0
    invalid = 0
    for sample in samples:
        try:
            result = await ollama_chat(
                system=(
                    "You are an extraction quality validator. Given a memory and an entity "
                    "extracted from it, verify if the extraction is correct. Check if the entity "
                    "name, type, and association are accurate."
                ),
                user=(
                    f"Memory content:\n{sample['memory_content'][:3000]}\n\n"
                    f"Extracted entity: {sample['entity_name']} (type: {sample['entity_type']})\n\n"
                    "Is this entity correctly extracted from this memory?"
                ),
                schema=EXTRACTION_QUALITY_SCHEMA,
                model=model,
                timeout=600.0,
                think=False,
            )

            confidence = result.get("confidence", 0.5)
            await queries.update_entity_confidence(
                str(sample["entity_id"]),
                str(sample["memory_id"]),
                confidence,
            )

            if not result.get("is_valid"):
                invalid += 1
                # If confidence is very low, remove the entity-memory link
                if confidence < 0.2:
                    pool = await get_pool()
                    async with pool.acquire() as conn:
                        await conn.execute(
                            "DELETE FROM entity_memories WHERE entity_id = $1 AND memory_id = $2",
                            UUID(str(sample["entity_id"])),
                            UUID(str(sample["memory_id"])),
                        )

            # Log validation
            await queries.log_agent_event(
                event_type="extraction_validated",
                description=f"Validated entity '{sample['entity_name']}' ({sample['entity_type']}): valid={result.get('is_valid')}, confidence={confidence:.2f}",
                agent_id="scheduler",
                category="system",
                metadata={
                    "entity_id": str(sample["entity_id"]),
                    "memory_id": str(sample["memory_id"]),
                    "is_valid": result.get("is_valid"),
                    "confidence": confidence,
                },
            )
            validated += 1
        except Exception:
            logger.exception("extraction_quality failed for entity %s", sample["entity_name"])
        await _yield_to_live_requests()

    return {"validated": validated, "invalid": invalid, "ran_at": datetime.now().isoformat()}

FACT_EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {"type": "string"},
            "description": "3-5 atomic, self-contained facts extracted from the text",
        },
    },
    "required": ["facts"],
}

FACT_SYSTEM_PROMPT = """\
You are a precise fact extractor. Given a text, extract 3-5 atomic facts.

Each fact MUST be:
- Self-contained (understandable without the original text)
- Specific (include names, versions, exact details)
- Actionable (useful for someone looking up this information)
- Outcome-focused (what happened or what IS, not what was planned or intended)
- Temporally anchored when dates are available (e.g. "As of March 2026, X uses Y")

Do NOT extract:
- Vague statements ("things went well", "it was discussed")
- Opinions or subjective assessments
- Plans or intentions that may not have been executed ("we should...", "planning to...")
- Facts that require the original context to understand
- Duplicate facts with slight rewording

If the text is too short or trivial for meaningful facts, return an empty array.
"""

async def fact_extraction() -> dict:
    """Extract atomic facts from memories that don't have facts yet (Mem0-style)."""
    from nobrainr.db.pool import get_pool
    from nobrainr.extraction.llm import ollama_chat
    from nobrainr.embeddings.ollama import embed_text

    pool = await get_pool()
    from nobrainr.extraction.llm import _in_night_window

    batch_size = (
        settings.fact_extraction_batch_size_night
        if _in_night_window()
        else settings.fact_extraction_batch_size
    )

    # Find memories without facts
    async with pool.acquire() as conn:
        # Auto-create table if not exists. Canonical schema lives in
        # db/schema.py — keep this DDL in sync (embedding_model added
        # 2026-04-09 so the embedding-safeguard works across re-embeds).
        await conn.execute(f"""
            CREATE TABLE IF NOT EXISTS memory_facts (
                id UUID PRIMARY KEY DEFAULT uuidv7(),
                memory_id UUID NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                content TEXT NOT NULL,
                embedding vector(1024),
                embedding_model text DEFAULT '{settings.embedding_model}',
                quality_score REAL,
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """)
        await conn.execute(
            f"""ALTER TABLE memory_facts
                ADD COLUMN IF NOT EXISTS embedding_model text
                DEFAULT '{settings.embedding_model}'"""
        )
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_facts_memory ON memory_facts(memory_id)")

        rows = await conn.fetch("""
            SELECT m.id, m.content, m.summary
            FROM memories m
            WHERE m.tier < 3
              -- Mirror the len<50 skip below in SQL: those rows got no
              -- marker, so they were re-selected forever and kept the
              -- extraction loop spinning ~13k no-op runs/day.
              AND length(m.content) >= 50
              AND NOT EXISTS (SELECT 1 FROM memory_facts f WHERE f.memory_id = m.id)
            ORDER BY m.importance DESC NULLS LAST, m.created_at DESC
            LIMIT $1
        """, batch_size)

    if not rows:
        return {"extracted": 0, "facts_created": 0, "ran_at": datetime.now().isoformat()}

    extracted = 0
    facts_created = 0

    for row in rows:
        content = row["content"]
        if len(content) < 50:  # too short for meaningful facts
            continue

        try:
            result = await ollama_chat(
                system=FACT_SYSTEM_PROMPT,
                user=content[:4000],
                schema=FACT_EXTRACTION_SCHEMA,
                num_ctx=8192,
                timeout=600.0,
                think=False,
            )
            facts = result.get("facts", [])
            if not facts:
                # Store empty marker so we don't re-process
                async with pool.acquire() as conn:
                    await conn.execute(
                        "INSERT INTO memory_facts (memory_id, content) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                        row["id"], "(no facts extracted)",
                    )
                extracted += 1
                continue

            async with pool.acquire() as conn:
                for fact_text in facts[:7]:  # max 7 facts per memory
                    if len(fact_text) < 10:
                        continue
                    try:
                        embedding = await embed_text(fact_text)
                        await conn.execute(
                            """INSERT INTO memory_facts (memory_id, content, embedding)
                               VALUES ($1, $2, $3) ON CONFLICT DO NOTHING""",
                            row["id"], fact_text, embedding,
                        )
                        facts_created += 1
                    except Exception:
                        logger.debug("Failed to store fact for memory %s", row["id"])

            extracted += 1
            await _yield_to_live_requests()

        except Exception:
            logger.debug("Fact extraction failed for memory %s", row["id"], exc_info=True)

    logger.info("Fact extraction: %d memories processed, %d facts created", extracted, facts_created)
    return {"extracted": extracted, "facts_created": facts_created, "ran_at": datetime.now().isoformat()}

async def chatgpt_distill() -> dict:
    """Distill raw ChatGPT conversations into memory learnings."""
    from nobrainr.importers.chatgpt import distill_conversations

    result = await distill_conversations(
        batch_size=settings.chatgpt_distill_batch_size,
        llm_model=settings.chatgpt_distill_model,
        concurrency=settings.chatgpt_distill_concurrency,
    )
    return {
        "distilled": result["distilled"],
        "processed": result["processed"],
        "skipped": result["skipped"],
        "ran_at": datetime.now().isoformat(),
    }

# ──────────────────────────────────────────────
# Procedural memory distillation (2026-07-05)
# ──────────────────────────────────────────────
# Memp (arxiv 2508.06433) + MS Foundry (Build 2026) pattern: distill
# lesson-like memories into structured procedures capturing "when to use"
# (task context, preconditions, signals) and "what to do" (ordered steps,
# required checks, tool usage). Procedures built by a strong model
# transfer their gains to weaker models — the strategic point of the
# whole exercise. Sources are flagged via metadata.procedural_reviewed
# so each memory is considered exactly once.
PROCEDURAL_SCHEMA = {
    "type": "object",
    "properties": {
        "procedures": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "when_to_use": {"type": "string"},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "checks": {"type": "array", "items": {"type": "string"}},
                    "source_index": {"type": "integer"},
                    "confidence": {"type": "number"},
                },
                "required": ["title", "when_to_use", "steps", "source_index", "confidence"],
            },
        }
    },
    "required": ["procedures"],
}

_PROCEDURAL_SYSTEM = (
    "You review an engineer's memory notes and extract repeatable PROCEDURES "
    "— only when a note describes a multi-step way of doing something that "
    "will recur (deploys, recoveries, migrations, debugging recipes, config "
    "rituals). Most notes contain NO procedure; return them in no entry. "
    "Never invent steps not grounded in the note. Do not duplicate any "
    "EXISTING PROCEDURE title. steps are imperative commands/actions in "
    "execution order; checks are verifications that confirm success. "
    "confidence: 0.9 = note is explicit step-by-step, 0.5 = steps inferred."
)

async def procedural_distill() -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, content, summary, category, tags
            FROM memories
            WHERE tier < 3
              AND quality_score >= 0.5
              AND category IN ('debugging','infrastructure','ops','tooling',
                               'deployment','architecture','pattern')
              AND (metadata->>'procedural_reviewed') IS NULL
              AND length(content) BETWEEN 200 AND 6000
            ORDER BY inserted_at DESC
            LIMIT $1
            """,
            settings.procedural_distill_batch_size,
        )
        existing_titles = [
            r["title"] for r in await conn.fetch(
                "SELECT title FROM procedural_memories WHERE active AND title IS NOT NULL"
            )
        ]
    if not rows:
        return {"reviewed": 0, "created": 0, "ran_at": datetime.now().isoformat()}

    created = 0
    reviewed_ids: list = []
    pack_size = 5
    for start in range(0, len(rows), pack_size):
        pack = rows[start:start + pack_size]
        notes = "\n\n".join(
            f"[{i}] ({r['category']}) {(r['summary'] or '')[:200]}\n{r['content'][:1500]}"
            for i, r in enumerate(pack)
        )
        user = (
            f"EXISTING PROCEDURES (do not duplicate):\n"
            f"{chr(10).join('- ' + t for t in existing_titles[-80:]) or '(none)'}\n\n"
            f"MEMORY NOTES:\n{notes}\n\n"
            "Extract procedures. source_index = the [N] of the note each "
            "procedure came from."
        )
        try:
            await _yield_to_live_requests()
            resp = await ollama_chat(
                system=_PROCEDURAL_SYSTEM, user=user,
                schema=PROCEDURAL_SCHEMA, temperature=0.2,
            )
        except Exception:
            logger.exception("procedural_distill LLM call failed")
            continue
        reviewed_ids.extend(r["id"] for r in pack)
        for proc in (resp or {}).get("procedures", []):
            if created >= settings.procedural_distill_max_new:
                break
            title = (proc.get("title") or "").strip()[:200]
            steps = [s.strip() for s in proc.get("steps", []) if s.strip()]
            if not title or len(steps) < 2 or float(proc.get("confidence", 0)) < 0.5:
                continue
            if any(title.lower() == t.lower() for t in existing_titles):
                continue
            idx = int(proc.get("source_index", 0))
            src_id = str(pack[idx]["id"]) if 0 <= idx < len(pack) else None
            checks = [c.strip() for c in proc.get("checks", []) if c.strip()]
            content = (
                f"WHEN TO USE: {proc.get('when_to_use','').strip()}\n\n"
                "STEPS:\n" + "\n".join(f"{n}. {s}" for n, s in enumerate(steps, 1))
                + ("\n\nCHECKS:\n" + "\n".join(f"- {c}" for c in checks) if checks else "")
            )
            try:
                await queries.store_procedural_memory(
                    content, title=title, scope="global", priority=40,
                    tags=["auto-distilled", "procedure"],
                    metadata={
                        "source_memory_id": src_id,
                        "distill_confidence": proc.get("confidence"),
                        "distilled_by": "procedural_distill",
                    },
                )
                existing_titles.append(title)
                created += 1
            except Exception:
                logger.exception("procedural store failed for %r", title)

    if reviewed_ids:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE memories
                SET metadata = COALESCE(metadata,'{}'::jsonb)
                    || '{"procedural_reviewed": true}'::jsonb
                WHERE id = ANY($1::uuid[])
                """,
                reviewed_ids,
            )
    return {
        "reviewed": len(reviewed_ids), "created": created,
        "ran_at": datetime.now().isoformat(),
    }
