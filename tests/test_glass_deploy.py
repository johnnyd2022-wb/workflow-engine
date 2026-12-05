"""The prototype's test container is reachable through the host proxy."""

import os
import subprocess
from pathlib import Path


def test_glass_publishes_only_to_loopback(tmp_path, monkeypatch):
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = inspect ]; then\n'
        '  case "$2" in -f) [ "$4" = workflow-engine-test ] || echo true ;; *) exit 1 ;; esac\n'
        "fi\n"
        'if [ "$1" = run ]; then printf "%s\\n" "$@" > "$GLASS_TEST_ARGS"; fi\n'
    )
    docker.chmod(0o755)
    args = tmp_path / "args"
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GLASS_TEST_ARGS", str(args))
    monkeypatch.setenv("GLASS_PORT", "8123")
    monkeypatch.setenv("FLASK_SECRET_KEY", "fake-test-key-used-only-by-the-docker-stub")
    result = subprocess.run(
        ["bash", "scripts/deploy_test_glass.sh"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode()
    published = args.read_text().splitlines()
    assert published[published.index("-p") + 1] == "127.0.0.1:8123:8001"
