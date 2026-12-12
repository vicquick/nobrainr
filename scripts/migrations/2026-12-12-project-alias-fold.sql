-- Project alias fold (2026-12-12): entities that name a project under an alias
-- ("BIM-AVO" project, "Bimavo" service, "BIM Costing" project) are folded into
-- one node per project: name = canonical, type = project. Same posture as
-- twinfold (2026-07-08): full backups, memory links rewired, relations of the
-- losers re-pointed (dedup on uq_entity_relations), losers left unlinked for the
-- entity_pruning janitor instead of deleted here. Then the predecessor edge
-- (bim-costing -[predecessor_of]-> bimavo) is added.
--
-- Needs the projects table (created + seeded by init_schema at startup).
-- Only project-like types fold (project/service/product/company): fleet roles
-- are typed organization/person and must stay separate nodes. Only the projects
-- in services/projects.py FOLD_PROJECTS (bimavo, bim-costing) fold: "QGIS Server",
-- "Remotion", "Dawarich" are upstream software, not vic's project nodes.
-- Run (fleet): only as a registered FREI-LAUF with the sha256 of this file
-- (reader redteam) — it deletes rows in entity_memories/entity_relations.
-- Before it: pg_dump -t entities -t entity_relations -t entity_memories (the
-- backup tables below hold the folded nodes and the loser links, not the full
-- graph). A second run aborts: the backups would not be refreshed.

BEGIN;

DO $$
BEGIN
    IF to_regclass('public.projectfold_bak_entities') IS NOT NULL THEN
        RAISE EXCEPTION 'projectfold_bak_entities exists: fold already ran (restore or rename the backups first)';
    END IF;
END $$;

CREATE TEMP TABLE alias_key AS
SELECT p.id AS project_id, p.canonical, regexp_replace(lower(a), '[^a-z0-9]', '', 'g') AS k
FROM projects p, unnest(p.aliases || p.canonical) AS a
WHERE p.canonical IN ('bimavo', 'bim-costing');

CREATE TEMP TABLE fold_set AS
SELECT DISTINCT e.id, e.entity_type, e.mention_count, ak.project_id, ak.canonical
FROM entities e
JOIN alias_key ak ON regexp_replace(e.canonical_name, '[^a-z0-9]', '', 'g') = ak.k
WHERE e.entity_type IN ('project', 'service', 'product', 'company');

-- Only projects that actually have more than one node, or a node with the wrong name/type.
CREATE TEMP TABLE fold_winner AS
SELECT DISTINCT ON (fs.project_id) fs.project_id, fs.canonical, fs.id AS winner_id
FROM fold_set fs
JOIN entities e ON e.id = fs.id
ORDER BY fs.project_id,
         (e.entity_type = 'project' AND e.canonical_name = fs.canonical) DESC,
         coalesce(fs.mention_count, 0) DESC, fs.id;

CREATE TEMP TABLE fold_map AS
SELECT fs.id AS loser_id, fw.winner_id
FROM fold_set fs JOIN fold_winner fw USING (project_id)
WHERE fs.id <> fw.winner_id;

SELECT 'vorher' AS stand, fw.canonical, count(fs.id) AS knoten, sum(fs.mention_count) AS erwaehnungen
FROM fold_winner fw JOIN fold_set fs USING (project_id) GROUP BY fw.canonical ORDER BY 1, 2;

-- Backups (never dropped by this script)
CREATE TABLE projectfold_bak_entities AS
    SELECT e.* FROM entities e WHERE e.id IN (SELECT id FROM fold_set);
CREATE TABLE projectfold_bak_entity_memories AS
    SELECT em.* FROM entity_memories em JOIN fold_map m ON m.loser_id = em.entity_id;
CREATE TABLE projectfold_bak_relations AS
    SELECT r.* FROM entity_relations r
    JOIN fold_map m ON m.loser_id IN (r.source_entity_id, r.target_entity_id);

-- 1) memory links -> winner
INSERT INTO entity_memories (memory_id, entity_id, role, confidence)
SELECT em.memory_id, m.winner_id, em.role, max(em.confidence)
FROM entity_memories em JOIN fold_map m ON m.loser_id = em.entity_id
GROUP BY em.memory_id, m.winner_id, em.role
ON CONFLICT (memory_id, entity_id, role) DO NOTHING;
DELETE FROM entity_memories em USING fold_map m WHERE em.entity_id = m.loser_id;

-- 2) relations -> winner (skip self-loops and duplicates), then drop the loser rows
INSERT INTO entity_relations (source_entity_id, target_entity_id, relationship_type, confidence,
                              source_memory, properties, valid)
SELECT coalesce(ms.winner_id, r.source_entity_id), coalesce(mt.winner_id, r.target_entity_id),
       r.relationship_type, r.confidence, r.source_memory, r.properties, r.valid
FROM entity_relations r
LEFT JOIN fold_map ms ON ms.loser_id = r.source_entity_id
LEFT JOIN fold_map mt ON mt.loser_id = r.target_entity_id
WHERE (ms.loser_id IS NOT NULL OR mt.loser_id IS NOT NULL)
  AND coalesce(ms.winner_id, r.source_entity_id) <> coalesce(mt.winner_id, r.target_entity_id)
ON CONFLICT (source_entity_id, target_entity_id, relationship_type) DO NOTHING;
DELETE FROM entity_relations r USING fold_map m
WHERE m.loser_id IN (r.source_entity_id, r.target_entity_id);

-- 3) winner: mentions summed, name/type = project canonical, aliases in metadata
UPDATE entities w SET
    mention_count = coalesce(w.mention_count, 0) + coalesce(s.extra, 0),
    name = fw.canonical,
    canonical_name = fw.canonical,
    entity_type = 'project',
    metadata = coalesce(w.metadata, '{}'::jsonb)
               || jsonb_build_object('aliases', s.names, 'project_fold', '2026-12-12'),
    updated_at = now()
FROM fold_winner fw
LEFT JOIN (
    SELECT m.winner_id, sum(coalesce(e.mention_count, 0)) AS extra, jsonb_agg(DISTINCT e.name) AS names
    FROM fold_map m JOIN entities e ON e.id = m.loser_id GROUP BY m.winner_id
) s ON s.winner_id = fw.winner_id
WHERE w.id = fw.winner_id;

-- 4) losers: zero mentions, marked; the janitor removes unlinked zero-mention nodes
UPDATE entities e SET mention_count = 0,
    metadata = coalesce(e.metadata, '{}'::jsonb) || jsonb_build_object('folded_into', m.winner_id::text),
    updated_at = now()
FROM fold_map m WHERE e.id = m.loser_id;

-- 5) predecessor edges from the projects table
INSERT INTO entity_relations (source_entity_id, target_entity_id, relationship_type, confidence, valid)
SELECT pe.id, se.id, 'predecessor_of', 1.0, true
FROM projects s
JOIN projects p ON p.id = s.predecessor_id
JOIN entities se ON se.canonical_name = s.canonical AND se.entity_type = 'project'
JOIN entities pe ON pe.canonical_name = p.canonical AND pe.entity_type = 'project'
ON CONFLICT (source_entity_id, target_entity_id, relationship_type) DO NOTHING;

SELECT 'nachher' AS stand, e.name, e.entity_type, e.mention_count
FROM fold_winner fw JOIN entities e ON e.id = fw.winner_id ORDER BY 2;

COMMIT;
