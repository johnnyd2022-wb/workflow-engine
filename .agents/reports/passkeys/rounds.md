# passkeys — rounds

- spec-critic round 1: gaps-found (2 high, 5 medium, 3 low). All resolved as ASSUMPTION lines + AC18-AC21.
- spec-critic round 2: all 10 resolved; one new medium (methods key vs exact-body asserts) and one low (stale
  re-auth wording). Fixed by direct edit: `methods` omitted for users without a passkey; wording aligned with M5.
  Not re-run a third time (circuit breaker: two rounds); the edits are mechanical and named in the critic's own report.
