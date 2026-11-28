---
name: pause
description: Pause this machine's tribeira reports; running resume later undoes it.
disable-model-invocation: true
---

Pause this machine's reports. Run this one command with the Bash tool and show
its output exactly as it comes back:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/tribeira_connector.py" pause
```

Running `resume` later undoes it and reports start again.
