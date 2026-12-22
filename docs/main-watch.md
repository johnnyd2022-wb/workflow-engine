# Main watch: setup

`scripts/main_watch.py` runs every five minutes. It reads main's newest finished pipeline and
sends Johnny a push notification when main goes red, every four hours while it stays red, and once
when it is green again. Nothing can merge while main is red, and before this the two longest red
spells since November went on for 25 and 38 hours.

It also files a `SEC-<advisory>` task on the WB board for each security advisory that `uv_audit`
let through on main because no release fixes it yet (`docs/supply-chain-security.md`).

It costs nothing while there is nothing to say. A notification starts one short `claude -p` run,
because only a Claude session can send one. The red spell is kept in
`~/.local/state/workflow-engine/main-watch.json`.

## Install

`~/.config/systemd/user/main-watch.service`:

```ini
[Unit]
Description=Tell Johnny when main goes red or recovers
Documentation=file:///home/johnny/workflow-engine/docs/main-watch.md
ConditionPathExists=/home/johnny/workflow-engine/scripts/main_watch.py

[Service]
Type=oneshot
WorkingDirectory=/home/johnny/workflow-engine
Environment=PATH=/home/johnny/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
ExecStart=/home/johnny/.local/bin/python3 scripts/main_watch.py
TimeoutStartSec=240
```

`~/.config/systemd/user/main-watch.timer`:

```ini
[Unit]
Description=Check main's pipeline every five minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
```

Then:

```bash
systemctl --user daemon-reload && systemctl --user enable --now main-watch.timer
python3 scripts/main_watch.py --dry-run   # what it would say now
```
