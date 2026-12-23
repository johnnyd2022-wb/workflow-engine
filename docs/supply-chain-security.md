# Supply-chain security: two layers, two different jobs

This repo runs two dependency-scanning CI jobs that look similar but catch different
things. Neither replaces the other.

## `uv_audit` — known-vulnerability scanning (reactive)

Checks the locked dependency tree (`uv.lock`) against the OSV vulnerability database for
**already-published** CVEs and advisories. This is the same category of tool pip-audit
was (uv_audit replaced it — see `.agents/plans/repo-modernisation-plan.md` §1): it can
only flag a vulnerability once someone has found it, reported it, and it's been entered
into a database. That lag between disclosure and database entry is typically days to
weeks — during which a known-bad package looks completely clean to this scan.

Blocking on `main`: an advisory with a fixed version stops the pipeline, and Event Factory
routes it to the **dependency-update** skill. One that no release fixes yet is a warning
(exit 3), because nobody can act on it: `scripts/main_watch.py` (`docs/main-watch.md`) files it
on the WB board as `SEC-<advisory>`, and `main` goes red once the database names a fixed
version. A few entries never do, so check that task now and then. On a merge request,
`scripts/uv_audit_gate.py` also audits the target branch's lockfile at the MR's diff base.
An advisory the MR introduces still blocks. One that is already on the target branch is a
warning (exit 3 again, the job's only allowed failure code): the MR didn't cause it and can't fix
it, so it shouldn't go red with every other open MR whenever a new advisory is published.
If the base can't be audited, every advisory blocks (fail closed).

## `socket_security` — supply-chain behaviour analysis (proactive)

Socket doesn't wait for a CVE. It inspects what a package's installed code *actually
does* — does a minor patch-version bump suddenly add network access, an install script,
obfuscated code, or telemetry that wasn't there before? That's the zero-day-relevant
signal: a compromised or malicious package is dangerous from the moment it's published,
not from the moment someone notices and files a CVE.

Runs on `main` only, after a merge, because its token is a protected variable that merge-request
pipelines can't read. It judges everything `uv.lock` pins on every run, not only what the merge added:
otherwise the next merge would deploy the package this one was stopped for. `scripts/socket_gate.sh`:

- **Blocks** (exit 1) when Socket's policy blocks a package. In Socket's default policy that is confirmed
  malware only; suspicious behaviour is shown in the log and on the dashboard and doesn't block. `main`
  goes red and nothing is deployed until the package is removed (`docs/main-repair.md`).
- **Warns** (exit 3) when the scan couldn't run. Socket being down doesn't stop a deploy.
- **Checks itself:** each run also scans a made-up project that pins two releases Socket classed as malware.
  Only their names are sent; they are never installed. If Socket doesn't block them, the job warns.

It blocks the deploy, not the merge, and the merge-request jobs have already installed the package by then.
If it ever fires, treat what those jobs could reach as exposed.

## Why both, not one

| | `uv_audit` | `socket_security` |
|---|---|---|
| Catches | Known, published CVEs | Behavioural red flags, incl. zero-days |
| Data source | OSV database (community-reported) | Static/dynamic analysis of the actual package code |
| Timing | Only after disclosure + database entry | At publish time |
| False-positive risk | Near zero (it's a database match) | Non-zero (behaviour can be legitimate) |

A supply-chain attack (a maintainer account takeover, a malicious dependency
confusion package, a compromised build step) is exactly the case where `uv_audit` stays
silent — there's no CVE yet — and Socket is the only one of the two with a chance of
catching it before it ships.

## Socket pricing (as of this write-up, 2026-07)

Running on the **Free tier**: 1,000 scans/month, all 70+ behavioural risk-detection
categories — this covers everything described above at $0. Paid tiers exist for
capabilities this repo doesn't need yet:

- **Team** (~$20-25/seat/mo): adds reachability analysis (fewer false positives) + Slack alerts.
- **Business** (~$40-50/seat/mo): adds **SBOM generation** and **SSO/SAML**.

Upgrade trigger, not a default: move to Business only when a customer or compliance
requirement actually asks for an SBOM or SSO, not preemptively.
