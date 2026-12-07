# The host deploys by itself

The operator, 2026-12-07: "deploy automatically". Since then nobody types a
deploy command. A timer on the host (`helixona-autodeploy.timer`, every 3
minutes) runs `auto_deploy.sh`, which looks at the branch on GitHub and, when
it carries a commit the host does not run:

1. **waits while any bot is working** (`data/run_status/*.json` says
   `running`) — a deploy restarts the bots, and a run is never cut for one;
2. **runs the whole test suite on the new code**, in a copy, with the host's
   own Python. A failing suite changes nothing: the running code stays, and
   that commit is not tried again;
3. copies the code in, installs the unit files, restarts the seven bots and
   the dashboard. The dashboard's footer shows the commit that is live.

| | |
|---|---|
| What it did | `journalctl -u helixona-autodeploy -n 40 --no-pager` |
| Deploy now, without waiting for the timer | `sudo systemctl start helixona-autodeploy` |
| Pause | `touch /opt/helixona-agent/data/.deploy_pause` (remove the file to resume) |
| Last result | `/opt/helixona-agent/data/auto_deploy.json` |

## One-time setup

```
sudo bash /opt/helixona-agent/setup_auto_deploy.sh
```

Run it twice. The first run makes an SSH key for the host and prints it: add
it in GitHub under the repository's **Settings → Deploy keys**, with *Allow
write access* off — the key can read this one repository and nothing else.
The second run fetches the code into `/opt/helixona-src` and starts the timer.

`deploy_code.sh` from a laptop still works and does the same thing by hand.

## What to keep in mind

Whatever is pushed to the branch goes live within minutes, with the tests as
the only gate. A change that should wait for a person — a first real post in
eCW, a first send to patients — is still gated where it always was: by the
confirmation on its run card, not by the deploy.
