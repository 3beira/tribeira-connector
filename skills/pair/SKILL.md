---
name: pair
description: Pair this machine with a tribeira account and show the short code the owner approves.
disable-model-invocation: true
---

Pair this machine so it can report its state. Ask the person for the address of
their tribeira server, then run this one command with the Bash tool and show its
output exactly as it comes back:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/tribeira_connector.py" pair --server <the address the person gives> --wait 110
```

The command prints a short code: the person types it on the Account screen and
approves it. The wait is 110 seconds, inside the Bash tool's two minutes.
