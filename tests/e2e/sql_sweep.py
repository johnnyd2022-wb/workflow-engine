"""SQL sweep, browser side (PERF-SQLPROF-SWEEP, spec .agents/specs/sql-sweep.md).

Opt-in with ``SQL_SWEEP=1``; ``scripts/sql_sweep.py`` (``uv run workflow perf sweep``) sets it. Each page visit
tags every same-origin request with its own ``X-Request-ID`` through a Playwright route handler, and a
``sql_profile.collector(keep_requests=True)`` in the app process records the profiler scope for that id. Joining
the two gives page -> request -> endpoint scope -> statements / SQL ms, from the run itself.

The ``api`` suite then replays every GET XHR the pages fired (one URL per endpoint + path, plus the GET entries of
``budgets.json`` ``measure.api``) ``API_SAMPLES`` times each, under a second collector, so the two suites are
separate runs. Non-GET XHRs are listed, never replayed: they write.

Results go to ``$SQL_SWEEP_OUT/<suite>.json``; the orchestrator writes them to ``bize_dev`` and the report.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

ENABLED = os.environ.get("SQL_SWEEP") == "1"
API_SAMPLES = int(os.environ.get("SQL_SWEEP_API_SAMPLES", "5"))
# Request types the sweep tags, awaits and counts as backend requests. scripts/sql_sweep.py imports this one list.
BACKEND_TYPES = ("document", "xhr", "fetch", "eventsource", "websocket")


def suites() -> set[str]:
    return {s.strip() for s in os.environ.get("SQL_SWEEP_SUITES", "pages,api").split(",") if s.strip()}


def request_id() -> str:
    return f"sweep-{uuid.uuid4().hex[:20]}"


class SweepState:
    """Collectors and client-side observations for one pytest module."""

    def __init__(self) -> None:
        self.pages: list[dict] = []
        self.api: list[dict] = []
        self.not_replayed: list[dict] = []
        self.dataset_rows: dict[str, int] = {}
        self.rules: list[str] = []
        self._stack = contextlib.ExitStack()
        self._collector = None
        self.results: dict[str, dict] = {}

    def start(self, suite: str) -> None:
        from app.observability import sql_profile

        self.finish()
        self._suite = suite
        self._collector = self._stack.enter_context(sql_profile.collector(keep_requests=True))
        if self._collector is None:
            raise RuntimeError("the SQL sweep needs the profiler on (BIZE_SQL_PROFILE=full)")

    def await_rows(self, request_ids: set[str], timeout: float = 3.0) -> set[str]:
        """Wait until the server has closed the scope of every id (teardown can trail the response).

        Returns the ids still missing after ``timeout``; the report lists those as "not joined".
        """
        if self._collector is None or not request_ids:
            return set(request_ids)
        deadline = time.monotonic() + timeout
        while True:
            missing = request_ids - {row["request_id"] for row in self._collector.request_rows()}
            if not missing or time.monotonic() > deadline:
                return missing
            time.sleep(0.05)

    def finish(self) -> None:
        if self._collector is None:
            return
        held, suite = self._collector, self._suite
        self.results[suite] = {"snapshot": held.snapshot(), "requests": held.request_rows()}
        self._stack.close()
        self._stack = contextlib.ExitStack()
        self._collector = None

    def write(self, out_dir: str | os.PathLike) -> list[Path]:
        self.finish()
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        written = []
        for suite, data in self.results.items():
            client = self.pages if suite == "pages" else self.api
            path = out / f"{suite}.json"
            extra = {"not_replayed": self.not_replayed} if suite == "api" else {}
            extra |= {"rules": self.rules} if suite == "pages" else {}
            payload = {"suite": suite, "dataset_rows": self.dataset_rows, "client": client, **extra, **data}
            path.write_text(json.dumps(payload, default=str) + "\n")
            written.append(path)
        return written


STATE = SweepState()


def _same_origin(url: str, origin: str) -> bool:
    a, b = urlsplit(url), urlsplit(origin)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


def sweep_page(browser, app_url: str, route: str, storage_state=None, *, label: str) -> dict:
    """Visit ``route`` once, tagging every same-origin request; returns the page record (also kept in STATE)."""
    record: dict = {"label": label, "url": route, "status": None, "error": None, "requests": []}
    STATE.pages.append(record)
    by_request: dict = {}
    with browser.new_context(
        base_url=app_url,
        ignore_https_errors=True,
        storage_state=storage_state,
        viewport={"width": 1440, "height": 900},
    ) as context:

        def tag(pw_route):
            req = pw_route.request
            if not _same_origin(req.url, app_url):
                pw_route.continue_()
                return
            rid = request_id()
            parts = urlsplit(req.url)
            row = {
                "request_id": rid,
                "method": req.method,
                "path": parts.path,
                "query": parts.query,
                "resource_type": req.resource_type,
                "status": None,
            }
            record["requests"].append(row)
            by_request[req] = row
            pw_route.continue_(headers={**req.headers, "x-request-id": rid})

        def responded(response):
            row = by_request.get(response.request)
            if row is not None:
                row["status"] = response.status

        def failed(req):
            row = by_request.get(req)
            if row is not None:
                row["status"] = f"failed: {req.failure}"

        context.route("**/*", tag)
        page = context.new_page()
        page.on("response", responded)
        page.on("requestfailed", failed)
        try:
            response = page.goto(route)
            record["status"] = response.status if response else None
            record["final_path"] = urlsplit(page.url).path
            page.wait_for_load_state("networkidle")
        except Exception as exc:  # recorded for the report; the caller still fails the test
            record["error"] = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            context.unroute("**/*")
    tagged = {row["request_id"] for row in record["requests"] if row["resource_type"] in BACKEND_TYPES}
    record["unjoined_after_wait"] = sorted(STATE.await_rows(tagged))
    return record


def discovered_api_urls(budget_gets: list[str]) -> tuple[list[str], list[dict]]:
    """(GET URLs to replay, non-GET requests observed) from the pages suite's client records.

    One URL per (path, query keys): the first one seen. ``budget_gets`` are added as given.
    """
    urls: dict[tuple[str, tuple[str, ...]], str] = {}
    writes: dict[tuple[str, str], dict] = {}
    for page in STATE.pages:
        for row in page["requests"]:
            if row["resource_type"] not in ("xhr", "fetch"):
                continue
            if row["method"] != "GET":
                writes.setdefault((row["method"], row["path"]), {**row, "page": page["label"]})
                continue
            if not isinstance(row["status"], int) or row["status"] >= 400:
                continue
            keys = tuple(sorted(k.split("=", 1)[0] for k in row["query"].split("&") if k))
            url = row["path"] + (f"?{row['query']}" if row["query"] else "")
            urls.setdefault((row["path"], keys), url)
    for route in budget_gets:
        path, _, query = route.partition("?")
        keys = tuple(sorted(k.split("=", 1)[0] for k in query.split("&") if k))
        urls.setdefault((path, keys), route)
    return sorted(urls.values()), sorted(writes.values(), key=lambda r: (r["path"], r["method"]))


def replay_api(context, urls: list[str]) -> None:
    """GET each URL ``API_SAMPLES`` times with the signed-in context, tagging each request."""
    for url in urls:
        entry = {"url": url, "samples": []}
        STATE.api.append(entry)
        for _ in range(API_SAMPLES):
            rid = request_id()
            response = context.request.get(url, headers={"X-Request-ID": rid}, max_redirects=0)
            entry["samples"].append({"request_id": rid, "status": response.status})
            response.dispose()
        STATE.await_rows({sample["request_id"] for sample in entry["samples"]})
