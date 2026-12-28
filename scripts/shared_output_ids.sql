-- Outputs of workflow steps whose id can't say which output a lot is. Run it before a production deploy. No rows is
-- what we want: no save can make one any more (ProcessRepository._refuse_copied_outputs), so a row is from before.
-- Read-only: it changes nothing. Ids are compared as UUIDs, however they were typed.
--   psql "$DATABASE_URL" -f scripts/shared_output_ids.sql
-- "shared": more than one output has the id. Its steps can't be recorded, and the output can't be removed, until it is
-- put right by hand: work out which output each lot is, give one of the two a new id, and move its lots to that id.
-- It can't list an output whose id is another output's library stock id (app/core/domain/library_stock.py), because
-- that one is worked out in the app. Recording either is refused all the same.
-- "reused": one output has the id, but stock under it was made by another step.
WITH outputs AS (
  SELECT s.org_id, p.name AS workflow, s.id AS step_id, s.name AS step, o.row->>'name' AS output,
         CASE WHEN bare.id ~ '^[0-9a-f]{32}$' THEN CAST(bare.id AS uuid) END AS output_id,
         coalesce(CASE WHEN bare.id ~ '^[0-9a-f]{32}$' THEN bare.id END, o.row->>'id') AS key
  FROM steps s
  JOIN processes p ON p.id = s.process_id
  CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(s.outputs) = 'array' THEN s.outputs ELSE '[]' END) AS o(row)
  CROSS JOIN LATERAL (SELECT regexp_replace(lower(o.row->>'id'), 'urn:|uuid:|[{}-]', '', 'g') AS id) AS bare
  WHERE jsonb_typeof(o.row) = 'object' AND o.row->>'id' <> ''
), made AS (
  SELECT org_id, key, output_id, count(*) AS outputs, array_agg(step_id) AS step_ids,
         string_agg(output || ' in ' || step || ' (' || workflow || ')', ', ' ORDER BY workflow, step, output) AS found_in
  FROM outputs
  GROUP BY org_id, key, output_id
), lots AS (
  SELECT i.org_id, i.source_output_id, count(*) AS lots,
         array_agg(DISTINCT es.step_id) FILTER (WHERE es.step_id IS NOT NULL) AS step_ids
  FROM inventory_items i
  LEFT JOIN execution_steps es ON es.id = i.source_execution_step_id
  WHERE i.source_output_id IS NOT NULL
  GROUP BY i.org_id, i.source_output_id
)
SELECT CASE WHEN m.outputs > 1 THEN 'shared' ELSE 'reused' END AS problem, m.org_id, m.key AS output_id, m.found_in,
       coalesce(l.lots, 0) AS lots
FROM made m
LEFT JOIN lots l ON l.org_id = m.org_id AND l.source_output_id = m.output_id
WHERE m.outputs > 1 OR NOT coalesce(l.step_ids, '{}') <@ m.step_ids
ORDER BY problem DESC, m.org_id, m.found_in;
