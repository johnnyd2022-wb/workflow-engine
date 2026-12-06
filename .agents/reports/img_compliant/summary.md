# img_compliant: run summary (2026-12-01)

| Stage | Verdict | Report / evidence |
|---|---|---|
| preflight | subagents mode, Claude graders | `scripts/preflight.py --json` |
| spec-first | approved-unattended → built | `.agents/specs/img_compliant.md` |
| spec-critic | gaps-found → sound (round 2) | `spec-critic.md` |
| build + unit | 11/11 `tests/test_img_compliant.py`, 5/5 JS | private DB `workflow-engine-test_imgc` |
| old-code proof | 12 of the 15 Python/e2e tests fail on origin/main code | see the MR |
| migration-safety | skipped: no data model changes | spec `changes: none` |
| page-design / UI | screenshots at desktop, laptop and phone in light and dark; 2 fix rounds | `scenarios.py`, the screenshots in the MR |
| security-audit + tenant hunt | clean | `security-audit.md` |
| e2e-playwright | 4/4, run 3 times, no flakes | `tests/e2e/compliant-platform/test_compliant_product_images.py` |
| perf-guardrails | skipped: the touched endpoints have no budget in `.agents/perf/budgets.json`; each read adds a fixed 2–3 queries, none per row | — |
| observability | nothing added: read-only display, no state change to log | — |
| test-evaluator | valid (4 mutations caught) + a leak-direction mutation caught by both AC5 tests | `test-evaluator.md` |
| related suites | 696 passed (compliant, excise, go-live, NP3, product images, stocktake, openapi) | `related-tests.log` (not committed) |

## PDF size (AC7)
- Sample UI-shots pack (2 products, 1 with a photo): 21,568 B / 13 pages before → 26,677 B / 14 pages after (+5.1 KB).
- Worst case in `test_ac7`: 3 incompressible photos, 18,143 B → 37,081 B (+18.9 KB; the limit is 150 KB).
