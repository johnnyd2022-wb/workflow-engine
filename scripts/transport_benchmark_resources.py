"""Per-window CPU and memory accounting on a local Linux Docker host (cgroup v2)."""

import subprocess
from contextlib import contextmanager


def snapshot(group):
    try:
        cpu = dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())
        return {"cpu_us": int(cpu["usage_usec"]), "memory_bytes": int((group / "memory.current").read_text())}
    except (OSError, KeyError, ValueError):
        return None


_SAMPLER = r"""
while IFS= read -r tick; do
    cpu= memory=
    if [ -r /sys/fs/cgroup/cpu.stat ] && [ -r /sys/fs/cgroup/memory.current ]; then
        while read -r name value; do
            if [ "$name" = usage_usec ]; then cpu=$value; break; fi
        done < /sys/fs/cgroup/cpu.stat
        read -r memory < /sys/fs/cgroup/memory.current
    fi
    printf '%s %s\n' "$cpu" "$memory"
done
"""


@contextmanager
def docker_samplers(compose, env, root):
    """Start samplers outside timed windows, including when Docker runs in a VM."""
    processes = {}
    try:
        for name in ("db", "be-cache", "rate-limit"):
            processes[name] = subprocess.Popen(
                [*compose, "exec", "-T", name, "sh", "-c", _SAMPLER],
                cwd=root,
                env=env,
                text=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )

        def sample():
            for child in processes.values():
                child.stdin.write("\n")
                child.stdin.flush()
            results = {}
            for name, child in processes.items():
                fields = child.stdout.readline().split()
                if len(fields) == 2:
                    results[name] = dict(zip(("cpu_us", "memory_bytes"), map(int, fields), strict=True))
            return results

        yield sample
    finally:
        for child in processes.values():
            child.stdin.close()
        for child in processes.values():
            child.wait(timeout=10)
            child.stdout.close()


def delta(before, after, elapsed):
    usage = {}
    for name, start in before.items():
        end = after.get(name)
        if start is None or end is None:
            continue
        seconds = (end["cpu_us"] - start["cpu_us"]) / 1e6
        usage[name] = {
            "cpu_seconds": seconds,
            "cpu_cores_mean": seconds / elapsed,
            "memory_start_bytes": start["memory_bytes"],
            "memory_end_bytes": end["memory_bytes"],
        }
    if {"app", "db", "be-cache", "rate-limit"} <= usage.keys():
        usage["stack"] = {
            key: sum(sample[key] for sample in usage.values())
            for key in ("cpu_seconds", "cpu_cores_mean", "memory_start_bytes", "memory_end_bytes")
        }
    return usage
