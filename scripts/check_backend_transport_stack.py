"""Drive operational checks against a dedicated, already migrated Compose benchmark stack."""

import argparse
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--image", help="reuse dependencies and mount the checkout source")
    args = parser.parse_args()
    if not args.project.startswith("be-transport-"):
        parser.error("Use a disposable be-transport-* project")
    compose = ["docker", "compose", "-p", args.project, "-f", "docker-compose.backend-transport.yml"]
    run = ["run", "--no-deps", "--rm", "-T"]
    env = os.environ.copy()
    if args.image:
        env["BE_APP_IMAGE"] = args.image
        for path in ("app", "scripts"):
            run += ["-v", f"{ROOT / path}:/app/{path}:ro"]

    def service(*command):
        subprocess.run([*compose, *command], cwd=ROOT, env=env, check=True, stdout=subprocess.DEVNULL)

    def socket_permissions():
        # Test the kernel's directory and socket permissions from each server
        # as an unrelated uid and gid. A healthy application group is tested below.
        for name, client in (
            ("db", "psql -h /run/be-postgres -U workflow_rw -d postgres -c 'SELECT 1'"),
            ("be-cache", "valkey-cli -s /run/be-cache/valkey.sock ping"),
        ):
            service(
                "exec", "-T", "--user", "65534:65534", name, "sh", "-c", f"{client} 2>&1 | grep -qi 'permission denied'"
            )

    results = {}
    for mode in ("tcp", "unix", "tcp"):
        env["BE_BACKEND_TRANSPORT"] = mode
        command = [*compose, *run, "runner", "/app/.venv/bin/python", "-m", "scripts.check_backend_transport"]
        with subprocess.Popen(
            command, cwd=ROOT, env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as child:

            def read_check(expected):
                for line in child.stdout:
                    if line.startswith("CHECK "):
                        result = line.removeprefix("CHECK ").strip()
                        if result != expected and not result.startswith(expected + " "):
                            raise RuntimeError(f"Expected {expected}, received {result}")
                        return result
                raise RuntimeError(f"No result received for {expected}")

            def probe(action):
                child.stdin.write(action + "\n")
                child.stdin.flush()
                read_check(action)

            verification = json.loads(read_check("ready").removeprefix("ready "))
            read_check("authentication")
            case = {"verification": verification, "invalid_credentials_rejected": True}
            if mode == "unix":
                read_check("missing-sockets")
                socket_permissions()
                case["missing_sockets_rejected"] = True
                case["unrelated_user_denied"] = True
            if mode not in results:
                for backend, action in (("db", "db"), ("be-cache", "cache")):
                    service("stop", backend)
                    try:
                        probe(f"{action}-down")
                    finally:
                        service("up", "-d", "--wait", backend)
                    probe(f"{action}-up")
                    case[backend + "_reconnected"] = True
                probe("verify")
            child.stdin.write("stop\n")
            child.stdin.flush()
            if child.wait(timeout=10):
                raise RuntimeError(f"{mode} operational check failed")
            results[mode if mode not in results else "rollback_tcp"] = case
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
