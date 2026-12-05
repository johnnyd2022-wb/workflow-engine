# test-evaluator: img_compliant
Verdict: valid

Run: 15 python/e2e pass, 5 JS pass. Tree restored (git status clean apart from the report dir).

Static: every test asserts concrete values (URL regex with process id, pixel value, PDF image dimensions/filter, "No photo" text). AC5 tests use a hostile org B with the same product name and check products API, excise API, NP3 JSON, PDF and the 404 on B's URL. AC2/AC11 check the stored snapshot before and after a read. No skips/xfails, no catch-all status asserts, no recomputation with the function under test. AC8 is deliberately narrowed (documented), and its regex genuinely scans the five Core modules.

Mutations (all restored):
1. Org id in workflow_image_versions replaced by a null UUID: test_ac1 red.
2. Org id in the PDF image read replaced: ac4 (photo PDF) and ac7 red.
3. with_image_urls mutating rows in place: test_ac2_returns_and_transfers... red (the "stored rows are copied" assertion).
4. JS lotGroupImage every -> some: 2 of 5 JS tests red.

Minor notes: no mutation was run that makes org A resolve org B's photo (the leak direction); ac5 asserts it, and the resolver-level test ac5_resolver_is_keyed... covers it, but I did not mutate it. AC10 rendered-row and AC6/AC9 are e2e and pass.

VERDICT: valid
