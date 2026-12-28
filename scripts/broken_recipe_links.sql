-- Recipes whose steps have a broken link: an input that uses an output nobody makes any more, or one made by a later
-- step or by the step itself. Also outputs that share one id, so a link to it can't say which it means.
-- Read-only: it changes nothing. Rule: app/core/domain/recipe_links.py.
--   psql "$DATABASE_URL" -f scripts/broken_recipe_links.sql
-- To mend one, open the step, remove the input, pick it again under "Outputs from previous steps" and save.
-- For outputs that share an id, open the step of the one that shouldn't have it, remove that output, add it again and save.
WITH outputs AS (
  SELECT s.org_id, s.process_id, s.id AS step_id, s.name AS step, s.position, o.row->>'id' AS output_id, o.row->>'name' AS output
  FROM steps s
  CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(s.outputs) = 'array' THEN s.outputs ELSE '[]' END) AS o(row)
  WHERE jsonb_typeof(o.row) = 'object' AND o.row->>'id' <> ''
), made AS (
  SELECT DISTINCT ON (process_id, output_id) * FROM outputs ORDER BY process_id, output_id, position
), shared AS (
  SELECT o.org_id, o.output_id, string_agg(o.output || ' in ' || o.step || ' (' || p.name || ')', ', ' ORDER BY p.name, o.position, o.output) AS by
  FROM outputs o
  JOIN processes p ON p.id = o.process_id
  GROUP BY o.org_id, o.output_id
  HAVING count(*) > 1
), used AS (
  SELECT s.org_id, s.process_id, s.id AS step_id, s.name AS step, s.position, i.row->>'name' AS input, i.row->>'source_output_id' AS output_id
  FROM steps s
  CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(s.inputs) = 'array' THEN s.inputs ELSE '[]' END) AS i(row)
  WHERE jsonb_typeof(i.row) = 'object' AND i.row->>'source_output_id' <> ''
)
SELECT u.org_id, u.process_id, p.name AS recipe, p.is_draft, u.step, u.input,
       CASE WHEN here.step_id IS NULL THEN 'nothing makes it'
            WHEN here.step_id = u.step_id THEN 'the step makes it itself'
            ELSE 'made later, by ' || here.step END AS problem
FROM used u
JOIN processes p ON p.id = u.process_id
LEFT JOIN made here ON here.process_id = u.process_id AND here.output_id = u.output_id
WHERE (here.step_id IS NOT NULL AND here.position >= u.position)
   OR (here.step_id IS NULL
       AND NOT EXISTS (SELECT 1 FROM made other WHERE other.org_id = u.org_id AND other.output_id = u.output_id))
UNION ALL
SELECT o.org_id, o.process_id, p.name, p.is_draft, o.step, o.output, 'shares its id: ' || shared.by
FROM shared
JOIN outputs o ON o.org_id = shared.org_id AND o.output_id = shared.output_id
JOIN processes p ON p.id = o.process_id
ORDER BY recipe, step, input;
