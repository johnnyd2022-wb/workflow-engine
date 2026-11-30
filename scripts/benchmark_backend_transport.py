#!/usr/bin/env python3
"""Run the transport experiment in a new, disposable Docker Compose project."""

import argparse
import json
import os
import platform
import secrets
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

from transport_benchmark_resources import delta, docker_samplers

ROOT = Path(__file__).resolve().parents[1]


def comparisons(rows):
    values = {}
    for row in rows:
        if row["kind"] == "metadata":
            continue
        mode = row["verification"]["mode"]
        prefix = (row["kind"], row["scenario"], row.get("concurrency", 0))
        metrics = {"rps": row["throughput_rps"]}
        if row["kind"] == "component":
            metrics.update(row["latency_ms"])
        else:
            metrics["app_cpu_ms_per_request"] = row["app_cpu_ms_per_request"]
            for endpoint, latencies in row["latency_ms"].items():
                metrics.update({f"{endpoint}_{key}_ms": latencies[key] for key in ("p50", "p95", "p99")})
        for service, usage in row.get("resources", {}).items():
            metrics[f"{service}_cpu_cores_mean"] = usage["cpu_cores_mean"]
            metrics[f"{service}_memory_end_bytes"] = usage["memory_end_bytes"]
        for metric, value in metrics.items():
            values.setdefault((*prefix, metric), {}).setdefault(mode, []).append(value)

    for (kind, case, concurrency, metric), modes in sorted(values.items()):
        if set(modes) != {"tcp", "unix"}:
            continue
        tcp, unix = (statistics.median(modes[mode]) for mode in ("tcp", "unix"))
        yield {
            "kind": kind,
            "case": case,
            "concurrency": concurrency,
            "metric": metric,
            "tcp": tcp,
            "unix": unix,
            "absolute_delta": unix - tcp,
            "percent_delta": 100 * (unix - tcp) / tcp if tcp else None,
            "tcp_range": [min(modes["tcp"]), max(modes["tcp"])],
            "unix_range": [min(modes["unix"]), max(modes["unix"])],
            "runs": {mode: len(samples) for mode, samples in modes.items()},
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=3)
    parser.add_argument("--image", help="reuse application dependencies from this image; mount checkout source")
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--secondary-seconds", type=int)
    parser.add_argument("--component-seconds", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=8)
    parser.add_argument("--procs", type=int, default=4)
    parser.add_argument("--client-rps", type=int, default=10)
    parser.add_argument("--tenants", type=int, default=6)
    parser.add_argument("--scale", type=int, default=3)
    parser.add_argument("--large-scale", type=int, default=10)
    parser.add_argument("--cases", default="on,off,cold,matched,large,high")
    parser.add_argument("--components", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    for key in (
        "pairs",
        "seconds",
        "component_seconds",
        "warmup",
        "procs",
        "client_rps",
        "tenants",
        "scale",
        "large_scale",
    ):
        if getattr(args, key) < 1:
            parser.error(f"--{key.replace('_', '-')} must be positive")
    if args.secondary_seconds is not None and args.secondary_seconds < 1:
        parser.error("--secondary-seconds must be positive")
    if args.cases and not set(args.cases.split(",")) <= {"on", "off", "cold", "matched", "large", "high"}:
        parser.error("--cases must be a list drawn from on,off,cold,matched,large,high")
    if not (args.cases or args.components):
        parser.error("select application cases or components")
    args.out.mkdir(parents=True, exist_ok=False)
    project = "be-transport-bench-" + secrets.token_hex(5)
    compose = [
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        project,
        "-f",
        "docker-compose.backend-transport.yml",
    ]
    env = {
        **os.environ,
        "BE_STACK_DATABASE": "workflow-engine-test_transport",
        "BE_STACK_ENVIRONMENT": "test",
        "BE_STACK_WORKER": "transport",
        "BIZE_CACHE_ENABLED": "1",
        "BE_BACKEND_TRANSPORT": "tcp",
        "GOOGLE_CLIENT_ID": "benchmark.apps.googleusercontent.com",
        "GOOGLE_CLIENT_SECRET": "benchmark-placeholder",
    }
    for secret in ("POSTGRES_PASSWORD", "BE_CACHE_PASSWORD", "VALKEY_PASSWORD", "FLASK_SECRET_KEY"):
        env[secret] = secrets.token_urlsafe(32)
    env["BE_APP_IMAGE"] = args.image or "be-transport-app:local"
    run = ["run", "--rm", "--no-deps", "-T"]
    if args.image:
        for path in ("app", "scripts", "alembic.ini"):
            run += ["-v", f"{ROOT / path}:/app/{path}:ro"]

    def call(*command, capture=False):
        return subprocess.run(
            [*compose, *command],
            cwd=ROOT,
            env=env,
            check=True,
            text=True,
            stdout=subprocess.PIPE if capture else sys.stderr,
        ).stdout

    host = {
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "cpu_model": next(
            (
                line.partition(":")[2].strip()
                for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name")
            ),
            None,
        ),
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "tracked_changes": bool(
            subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, text=True)
        ),
        "docker": subprocess.check_output(["docker", "version", "--format", "{{.Server.Version}}"], text=True).strip(),
        "compose": call("version", "--short", capture=True).strip(),
        "parameters": {key: value for key, value in vars(args).items() if key != "out"},
        "limits": {
            "be-cache_memory_bytes": 134217728,
            "app_cpu": None,
            "db_cpu": None,
            "app_memory": None,
            "db_memory": None,
        },
    }
    (args.out / "host.json").write_text(json.dumps(host, indent=2) + "\n")
    rows = []
    try:
        if not args.image:
            call("build", "app")
        call("up", "-d", "--wait", "db", "be-cache", "rate-limit")
        call(*run, "runner", "/app/.venv/bin/alembic", "upgrade", "head")
        with (
            tempfile.TemporaryDirectory(prefix=project) as temp,
            (args.out / "runs.jsonl").open("w") as raw,
            docker_samplers(compose, env, ROOT) as sample,
        ):
            # The host keeps this inside a private temporary directory. Its bind
            # mount must be writable by the app's fixed non-root uid.
            state = Path(temp) / "state"
            state.mkdir()
            state.chmod(0o777)
            for pair in range(args.pairs):
                for mode in ("tcp", "unix") if pair % 2 == 0 else ("unix", "tcp"):
                    env["BE_BACKEND_TRANSPORT"] = mode
                    command = [
                        *compose,
                        *run,
                        "-v",
                        f"{state}:/bench-state",
                        "runner",
                        "/app/.venv/bin/python",
                        "-m",
                        "scripts.perf_backend_transport",
                        "--round",
                        str(pair + 1),
                        "--seed-file",
                        "/bench-state/tenants.json",
                        "--coordinate",
                    ]
                    for key in (
                        "seconds",
                        "component_seconds",
                        "warmup",
                        "procs",
                        "client_rps",
                        "tenants",
                        "scale",
                        "large_scale",
                        "cases",
                    ):
                        command += ["--" + key.replace("_", "-"), str(getattr(args, key))]
                    if args.secondary_seconds is not None:
                        command += ["--secondary-seconds", str(args.secondary_seconds)]
                    if not args.components:
                        command.append("--no-components")
                    resources = {}
                    with subprocess.Popen(
                        command, cwd=ROOT, env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE
                    ) as child:
                        for line in child.stdout:
                            if line.startswith("BENCH_WINDOW "):
                                phase = line.removeprefix("BENCH_WINDOW ").strip()
                                resources[phase] = sample()
                                child.stdin.write(phase + "\n")
                                child.stdin.flush()
                            elif line.startswith("BENCH "):
                                record = json.loads(line.removeprefix("BENCH "))
                                if record["kind"] != "metadata":
                                    app = record.pop("app_resources")
                                    for phase in ("start", "end"):
                                        resources[phase]["app"] = app[phase]
                                    record["resources"] = delta(
                                        resources["start"], resources["end"], record["elapsed_seconds"]
                                    )
                                rows.append(record)
                                raw.write(json.dumps(record) + "\n")
                                raw.flush()
                                print(
                                    f"{mode} pair {pair + 1} {record.get('scenario', record['kind'])}", file=sys.stderr
                                )
                        if child.wait():
                            raise RuntimeError(f"{mode} pair {pair + 1} failed")
    finally:
        (args.out / "comparison.json").write_text(json.dumps(list(comparisons(rows)), indent=2) + "\n")
        call("down", "--volumes")


if __name__ == "__main__":
    main()
