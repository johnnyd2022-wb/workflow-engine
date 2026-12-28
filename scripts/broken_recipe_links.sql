-- Recipes whose steps have a broken link: an input that uses an output nobody makes any more, or one made by a later
-- step or by the step itself. For outputs that share one id, see shared_output_ids.sql.
-- Read-only: it changes nothing. Rule: app/core/domain/recipe_links.py.
--   psql "$DATABASE_URL" -f scripts/broken_recipe_links.sql
-- To mend one, open the step, remove the input, pick it again under "Outputs from previous steps" and save.
WITH outputs AS (
  SELECT s.org_id, s.process_id, s.id AS step_id, s.name AS step, s.position, regexp_replace(lower(o.row->>'id'), 'urn:|uuid:|[{}-]', '', 'g') AS output_id, o.row->>'name' AS output
  FROM steps s
  CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(s.outputs) = 'array' THEN s.outputs ELSE '[]' END) AS o(row)
  WHERE jsonb_typeof(o.row) = 'object' AND o.row->>'id' <> ''
), made AS (
  SELECT DISTINCT ON (process_id, output_id) * FROM outputs ORDER BY process_id, output_id, position
), used AS (
  SELECT s.org_id, s.process_id, s.id AS step_id, s.name AS step, s.position, i.row->>'name' AS input, regexp_replace(lower(i.row->>'source_output_id'), 'urn:|uuid:|[{}-]', '', 'g') AS output_id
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
ORDER BY recipe, step, input;
