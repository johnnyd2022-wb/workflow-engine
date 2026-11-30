"""Workload runner inside the isolated single-host Compose project."""

import argparse
import json
import os
import platform
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import partial
from pathlib import Path

import psycopg2
import redis
import sqlalchemy
from sqlalchemy import event, text

from app.core.cache import generations, metrics
from app.core.cache.settings import load
from app.core.cache.store import get_store
from app.core.db import SessionLocal, engine
from app.features.crm.services.home_sales import home_sales_figures
from app.utils.backend_transport import postgres_options
from app.utils.config_loader import config
from scripts import perf_cache_load
from scripts.backend_transport_probe import verify
from scripts.perf_cache_baseline import _guard, pct, seed
from scripts.transport_benchmark_resources import snapshot


def command_counts(store):
    return {key.removeprefix("cmdstat_"): value["calls"] for key, value in store._client.info("commandstats").items()}


def command_delta(before, after):
    # INFO is the measurement itself.
    return {
        key: after[key] - before.get(key, 0)
        for key in sorted(after)
        if key != "info" and after[key] != before.get(key, 0)
    }


def small_query():
    with engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar_one() == 1


def token_read(org):
    with SessionLocal() as session:
        generations.current(session, org, home_sales_figures.cache_spec.depends_on)


def cached_read(org):
    with SessionLocal() as session:
        home_sales_figures(session, org, today=date.today())


def postgres_connect():
    _, kwargs = engine.dialect.create_connect_args(engine.url)
    connection = psycopg2.connect(**(kwargs | postgres_options(config)))
    connection.close()


def valkey_connect(store):
    conn = store._pool.connection_class(**store._pool.connection_kwargs)
    try:
        conn.connect()
    finally:
        conn.disconnect()


def component(name, operation, concurrency, seconds, warmup, store, window):
    statements = 0
    lock = threading.Lock()

    def count(*_):
        nonlocal statements
        with lock:
            statements += 1

    ready = threading.Barrier(concurrency + 1)
    go = threading.Event()

    def worker():
        deadline = time.perf_counter() + warmup
        operation()
        while time.perf_counter() < deadline:
            operation()
        ready.wait(120)
        go.wait(120)
        latencies = []
        while time.perf_counter() < stop:
            start = time.perf_counter_ns()
            operation()
            latencies.append((time.perf_counter_ns() - start) / 1e6)
        return latencies

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker) for _ in range(concurrency)]
        ready.wait(120)
        before = command_counts(store)
        metrics.reset()
        event.listen(engine, "before_cursor_execute", count)
        window("start")
        start = time.perf_counter()
        stop = start + seconds
        go.set()
        try:
            samples = [sample for future in futures for sample in future.result()]
        finally:
            event.remove(engine, "before_cursor_execute", count)
        elapsed = time.perf_counter() - start
        window("end")
    if not samples:
        raise RuntimeError(f"Empty component window: {name}")
    if name == "token_and_hit" and sum(
        value for key, value in metrics.snapshot().items() if key.endswith(".hit")
    ) != len(samples):
        raise RuntimeError("Component cache hit sequence missed or fell back")
    return {
        "scenario": name,
        "concurrency": concurrency,
        "requests": len(samples),
        "errors": 0,
        "throughput_rps": len(samples) / elapsed,
        "elapsed_seconds": elapsed,
        "sql_statements": statements,
        "valkey_commands": command_delta(before, command_counts(store)),
        "latency_ms": {key: pct(samples, p) for key, p in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))},
    }


def get_value(store, size):
    assert len(store.get(f"transport-bench:{size}")) == size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed-file", type=Path, required=True)
    parser.add_argument("--round", type=int, required=True)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--secondary-seconds", type=int, help="shorter timed window outside the primary on case")
    parser.add_argument("--coordinate", action="store_true")
    parser.add_argument("--component-seconds", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=8)
    parser.add_argument("--procs", type=int, default=4)
    parser.add_argument("--client-rps", type=int, default=10, help="offered requests per client process")
    parser.add_argument("--write-ms", type=int, default=200)
    parser.add_argument("--tenants", type=int, default=6)
    parser.add_argument("--scale", type=int, default=3)
    parser.add_argument("--large-scale", type=int, default=10)
    parser.add_argument("--components", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--cases", default="on,off,cold,matched,large,high")
    args = parser.parse_args()
    _guard()
    if os.getenv("BE_POSTGRES_HOST") != "db" or config.db_name != "workflow-engine-test_transport":
        parser.error("Use the dedicated Compose benchmark database")
    if args.seed_file.exists():
        tenants = [(uuid.UUID(org), email) for org, email in json.loads(args.seed_file.read_text())]
    else:
        tenants = [seed(args.scale) for _ in range(args.tenants)] + [seed(args.large_scale)]
        args.seed_file.write_text(json.dumps([(str(org), email) for org, email in tenants]))

    app_resources = {}
    command_samples = {}

    def window(phase):
        if phase == "end":
            app_resources[phase] = snapshot(Path("/sys/fs/cgroup"))
        if args.coordinate:
            print("BENCH_WINDOW " + phase, flush=True)
            if sys.stdin.readline().strip() != phase:
                raise RuntimeError("Benchmark coordinator failed to acknowledge the window boundary")
        if phase == "start":
            app_resources[phase] = snapshot(Path("/sys/fs/cgroup"))
        command_samples[phase] = command_counts(store)

    settings = load()
    store = get_store(settings)
    metadata = {
        "round": args.round,
        "verification": verify(store),
        "python": platform.python_version(),
        "sqlalchemy": sqlalchemy.__version__,
        "psycopg2": psycopg2.__version__,
        "redis_py": redis.__version__,
        "postgres_pool": {"size": engine.pool.size(), "max_overflow": config.getint("database", "max_overflow", 10)},
        "cache_pool_max_connections": settings.pool_max_connections,
        "shape": {"tenants": args.tenants, "scale": args.scale, "large_scale": args.large_scale},
    }
    print("BENCH " + json.dumps({**metadata, "kind": "metadata"}), flush=True)
    if args.components:
        for size in (256, 8192):
            store.set(f"transport-bench:{size}", b"x" * size, 3600)
        org = tenants[-1][0]
        operations = {
            "get_256b": partial(get_value, store, 256),
            "get_8kib": partial(get_value, store, 8192),
            "postgres_select_1": small_query,
            "postgres_token": partial(token_read, org),
            "token_and_hit": partial(cached_read, org),
            "postgres_connect": postgres_connect,
            "valkey_connect": partial(valkey_connect, store),
        }
        cached_read(org)
        for name, operation in operations.items():
            for concurrency in [1] if name.endswith("_connect") else [1, args.procs]:
                result = component(
                    name, operation, concurrency, args.component_seconds, min(args.warmup, 3), store, window
                )
                print(
                    "BENCH " + json.dumps({**metadata, "kind": "component", **result, "app_resources": app_resources}),
                    flush=True,
                )

    primary_seconds = args.seconds
    for case in filter(None, args.cases.split(",")):
        args.seconds = (args.secondary_seconds or primary_seconds) if case != "on" else primary_seconds
        args.rps = {"matched": args.client_rps, "high": 3 * args.client_rps}.get(case, 0)
        scenario = case if case in {"cold", "off"} else "on"
        group = tenants[-1:] if case == "large" else tenants[:-1]
        result = perf_cache_load.run_scenario(scenario, group, args, settings.url, paired=True, window=window)
        result["valkey_commands"] = command_delta(command_samples["start"], command_samples["end"])
        result["valkey_connected_clients"] = store._client.info("clients")["connected_clients"]
        result["app_resources"] = app_resources
        print("BENCH " + json.dumps({**metadata, "kind": "application", **result, "scenario": case}), flush=True)
        if any(status != "200" for status in result["statuses"]) or any(
            value
            for key, value in result["cache"].items()
            if (
                key.endswith((".fallback", ".generation_error"))
                or key.startswith("_store.")
                or (case != "off" and key.endswith(".bypass"))
            )
        ):
            raise RuntimeError(f"Invalid benchmark window: {case}")


if __name__ == "__main__":
    main()
