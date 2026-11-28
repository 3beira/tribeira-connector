"""Turn one Claude Code hook event into the four-field state report the butler reads.

The hook's input holds the prompt, the tool's arguments and results, the working
directory and the transcript path: none of it may leave the machine. This script
keeps only a salted, truncated hash of the session id and maps the event and the
tool name to words from fixed tables. Standard library only: it runs on a
customer's system Python, with nothing installed.

The same script pairs the machine with the customer's account. `pair` starts a
device sign-in, shows the short code the owner approves on the Account screen,
then keeps the machine token in connector.json, which no command prints.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# The hook events that say something about the session. Any other event is
# silence, not a report.
HOOK_EVENTS: tuple[str, ...] = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PermissionRequest",
    "Notification",
    "Stop",
    "StopFailure",
    "SessionEnd",
)

_TOOL_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure"})
_NOTIFICATIONS = {
    "permission_prompt": "waiting_for_owner",
    "elicitation_dialog": "waiting_for_owner",
    "elicitation_url_dialog": "waiting_for_owner",
    "idle_prompt": "idle",
}
# The seven names whose work kind is known, plus the tools that are reported
# as themselves without a kind.
_TOOL_KINDS = {
    "Read": "read",
    "Glob": "search",
    "Grep": "search",
    "WebSearch": "search",
    "Edit": "edit",
    "Write": "edit",
    "Bash": "test",
}
_NAMED_TOOLS = frozenset(_TOOL_KINDS) | {"WebFetch", "PowerShell", "Agent", "Workflow"}


def _event(payload: dict[str, Any]) -> str | None:
    """The state word for a hook event, or None when the event says nothing."""
    name = payload.get("hook_event_name")
    if name == "SessionStart":
        return "session_started"
    if name == "UserPromptSubmit":
        return "working"
    if name == "PreToolUse":
        tool = payload.get("tool_name")
        if tool == "AskUserQuestion":
            return "waiting_for_owner"
        if tool == "ExitPlanMode":
            return "plan_posted"
        return "working"
    if name in ("PostToolUse", "PostToolUseFailure"):
        return "working"
    if name == "PermissionRequest":
        return "waiting_for_owner"
    if name == "Notification":
        notification = payload.get("notification_type")
        return _NOTIFICATIONS.get(notification) if isinstance(notification, str) else None
    if name in ("Stop", "StopFailure"):
        return "idle"
    if name == "SessionEnd":
        return "session_ended"
    return None


def _tool_report(payload: dict[str, Any], report: dict[str, Any]) -> None:
    """Add kind and tool to a working report made from a tool event."""
    name = payload.get("tool_name")
    kind = _TOOL_KINDS.get(name) if isinstance(name, str) else None
    if kind is not None:
        report["kind"] = kind
    if isinstance(name, str) and name in _NAMED_TOOLS:
        report["tool"] = name
    elif isinstance(name, str) and name.startswith("mcp__"):
        report["tool"] = "mcp"
    else:
        report["tool"] = "other"


def session_hash(session_id: str, salt: str) -> str:
    """The first 32 hex characters of a salted SHA-256 of a session id."""
    digest = hashlib.sha256((salt + session_id).encode()).hexdigest()
    return digest[:32]


def from_hook(payload: Any, salt: str) -> dict[str, Any] | None:
    """The report for one hook payload, or None when it reports nothing.

    session is None when the payload carries no string session id; a payload
    that is no object at all answers None. No other value from the payload is
    copied: the event, kind and tool are chosen from the tables above.
    """
    if not isinstance(payload, dict):
        return None
    event = _event(payload)
    if event is None:
        return None
    session_id = payload.get("session_id")
    session = session_hash(session_id, salt) if isinstance(session_id, str) else None
    report: dict[str, Any] = {"session": session, "event": event}
    if event == "working" and payload.get("hook_event_name") in _TOOL_EVENTS:
        _tool_report(payload, report)
    return report


# The connector's own exit codes: nothing to do, a refusal or a wait that ran
# out, and this machine not paired.
DONE = 0
REFUSED = 1
NOT_PAIRED = 2

TIMEOUT = 3.0
# SessionEnd hooks get 1.5 seconds from Claude Code, so this one may not wait.
END_TIMEOUT = 1.0
# A working report that says the same thing is repeated at most this often.
REPEAT_SECONDS = 30.0
# A session's last report matters for a day; older entries leave state.json.
KEEP_SECONDS = 24 * 60 * 60.0
POLL = 3.0
DEFAULT_WAIT = 300.0
LOCAL_HOSTS = ("localhost", "127.0.0.1")


def config_dir() -> Path:
    """The folder that holds connector.json: $TRIBEIRA_HOME else the XDG one."""
    home = os.environ.get("TRIBEIRA_HOME")
    return Path(home) if home else Path.home() / ".config" / "tribeira"


def config_path() -> Path:
    return config_dir() / "connector.json"


def load() -> dict[str, Any] | None:
    """The saved config, or None when there is none or it cannot be read."""
    try:
        value = json.loads(config_path().read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: Any) -> None:
    """Write a file beside the config through a temporary name and a rename.

    Two hooks run at once, so a reader must never see half a file. The folder
    is the connector's own, 0700, and the file 0600: it holds a token (the
    config) or hashed session ids (the state).
    """
    folder = path.parent
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    # A unique temporary name: two hooks writing at once must not share one
    # partial file, or one could replace the other's half-written content.
    partial = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    handle = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump(value, stream)
    os.replace(partial, path)
    # The rename keeps the temporary file's mode, but a file that already
    # existed elsewhere must end 0600 too: chmod the final name.
    os.chmod(path, 0o600)


def save(config: dict[str, Any]) -> None:
    """Write the config, making its folder 0700 and the file 0600."""
    _write_json(config_path(), config)


def state_path() -> Path:
    return config_dir() / "state.json"


def load_state() -> dict[str, Any]:
    """The last report per session, or {} when there is none or it is unreadable."""
    try:
        value = json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_state(values: dict[str, Any], now: float) -> None:
    """Write the per-session last reports, dropping entries older than a day."""
    kept = {
        key: item for key, item in values.items()
        if isinstance(item, dict) and isinstance(item.get("time"), (int, float))
        and now - item["time"] <= KEEP_SECONDS
    }
    _write_json(state_path(), kept)


def send(method: str, path: str, body: dict[str, Any] | None,
         token: str | None, *, timeout: float = TIMEOUT) -> tuple[int, dict[str, Any]]:
    """One request to the server: (status, decoded answer).

    A path that is not a full URL is joined to the saved server. A server that
    cannot be reached answers 0; an error answer is not read, so no response
    body can reach a printed line. Every network command goes through this one
    function, so a test replaces it with the app itself.
    """
    config = load() or {}
    url = path
    if not path.startswith(("http://", "https://")):
        url = str(config.get("server", "")).rstrip("/") + path
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            raw = answer.read()
            status = answer.status
    except urllib.error.HTTPError as error:
        return error.code, {}
    except (urllib.error.URLError, OSError, ValueError):
        return 0, {}
    try:
        decoded = json.loads(raw or b"{}")
    except ValueError:
        return status, {}
    return status, decoded if isinstance(decoded, dict) else {}


def _send_state(config: dict[str, Any], body: dict[str, Any], timeout: float) -> int:
    """Send one state report, and unpair on a 401 so later hooks stay silent."""
    status, _answer = send(
        "POST", "/api/local/states", body, config.get("token"), timeout=timeout)
    if status == 401:
        # The machine was revoked. Keep the config but lose the token, so
        # status says not paired and no later hook wastes a request.
        config["token"] = None
        save(config)
    return status


def _due(values: dict[str, Any], report: dict[str, Any], now: float) -> bool:
    """Whether this report is a change, or a working repeat is due.

    Only a working report is throttled: an idle or waiting report is a real
    change even when it repeats the last word. The stored time is the last one
    actually sent, so a suppressed repeat never postpones the next send.
    """
    if report.get("event") != "working":
        return True
    entry = values.get(report["session"])
    if not isinstance(entry, dict) or entry.get("event") != "working":
        return True
    if entry.get("kind") != report.get("kind"):
        return True
    last = entry.get("time")
    if not isinstance(last, (int, float)):
        return True
    return now - last >= REPEAT_SECONDS


def hook(payload: Any, now: float) -> None:
    """Send the state for one hook payload; a hook must never disturb a session.

    Nothing is sent when the machine is unpaired or paused, the payload cannot
    be read, or the event maps to nothing. A report equal to the last one for
    its session is held back for REPEAT_SECONDS; a change goes at once.
    """
    try:
        config = load()
        if config is None or config.get("paused") is True:
            return
        token = config.get("token")
        salt = config.get("salt")
        if not isinstance(token, str) or not isinstance(salt, str):
            return
        report = from_hook(payload, salt)
        if report is None or not isinstance(report.get("session"), str):
            return
        values = load_state()
        if not _due(values, report, now):
            return
        timeout = END_TIMEOUT if report["event"] == "session_ended" else TIMEOUT
        if _send_state(config, report, timeout) == 200:
            values[report["session"]] = {
                "event": report["event"], "kind": report.get("kind"), "time": now}
            save_state(values, now)
    except Exception:
        # Claude Code reads a hook's output into the session, so a failure here
        # must leave no trace: a lost report is better than a broken session.
        pass


def _report_args(argv: list[str]) -> tuple[str, str, str | None, str | None] | None:
    """The --session, --event, --kind and --tool of a report, or None if malformed."""
    session: str | None = None
    event: str | None = None
    kind: str | None = None
    tool: str | None = None
    index = 0
    while index < len(argv):
        flag = argv[index]
        if flag not in ("--session", "--event", "--kind", "--tool") or index + 1 >= len(argv):
            print(f"Unknown option: {flag}")
            return None
        value = argv[index + 1]
        index += 2
        if flag == "--session":
            session = value
        elif flag == "--event":
            event = value
        elif flag == "--kind":
            kind = value
        else:
            tool = value
    if session is None or event is None:
        print("report needs --session and --event.")
        return None
    return session, event, kind, tool


def report(session: str, event: str, kind: str | None, tool: str | None) -> int:
    """Send one state report from explicit arguments, for another tool's hook."""
    config = load()
    if config is None or config.get("paused") is True:
        return NOT_PAIRED
    token = config.get("token")
    salt = config.get("salt")
    if not isinstance(token, str) or not isinstance(salt, str):
        return NOT_PAIRED
    body: dict[str, Any] = {"session": session_hash(session, salt), "event": event}
    if kind is not None:
        body["kind"] = kind
    if tool is not None:
        body["tool"] = tool
    timeout = END_TIMEOUT if event == "session_ended" else TIMEOUT
    try:
        return DONE if _send_state(config, body, timeout) == 200 else REFUSED
    except Exception:
        return REFUSED


def _read_payload() -> Any:
    """The hook object on standard input, or None when it cannot be read."""
    try:
        return json.loads(sys.stdin.read())
    except Exception:
        return None


def wait_for_token(server: str, device_code: str, label: str, wait: float,
                   sleep: Any, clock: Any) -> tuple[str | None, int]:
    """Poll /api/local/pair every 3 seconds until approved or `wait` runs out.

    Answers the token and 200 on approval, (None, 0) at the deadline, and
    (None, status) when the server refused the code. The sleep and clock are
    parameters so a test never waits.
    """
    url = server.rstrip("/") + "/api/local/pair"
    deadline = clock() + wait
    while clock() < deadline:
        status, body = send(
            "POST", url, {"device_code": device_code, "label": label}, None)
        if status != 200:
            # An expired or cancelled code, a guess refused, or no server: it
            # cannot become approved by asking again, so stop at once.
            return None, status
        if body.get("status") == "approved":
            token = body.get("token")
            return (token if isinstance(token, str) else None), status
        if body.get("status") != "pending":
            return None, status
        sleep(min(POLL, max(0.0, deadline - clock())))
    return None, 0


def _allowed_server(server: str) -> bool:
    """Pair only over https, or over http to this machine."""
    parts = urllib.parse.urlsplit(server)
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and (parts.hostname or "") in LOCAL_HOSTS


def _pair_args(argv: list[str]) -> tuple[str, str, float] | None:
    """The --server, --label and --wait of a pair command, or None when malformed."""
    server: str | None = None
    label = "my machine"
    wait = DEFAULT_WAIT
    index = 0
    while index < len(argv):
        flag = argv[index]
        if flag not in ("--server", "--label", "--wait") or index + 1 >= len(argv):
            print(f"Unknown option: {flag}")
            return None
        value = argv[index + 1]
        index += 2
        if flag == "--server":
            server = value
        elif flag == "--label":
            label = value
        else:
            try:
                wait = float(value)
            except ValueError:
                print(f"Not a number: {value}")
                return None
    if server is None:
        print("pair needs --server URL.")
        return None
    return server, label, wait


def pair(server: str, label: str, wait: float, sleep: Any, clock: Any) -> int:
    """Start a device sign-in, wait for the owner's approval, save the token."""
    server = server.rstrip("/")
    if not _allowed_server(server):
        print(f"Refusing {server}: use https, or http only to localhost.")
        return REFUSED
    status, body = send("POST", server + "/api/device/start", None, None)
    if status != 200:
        if status:
            print(f"The server answered {status}.")
        else:
            print(f"Could not reach {server}.")
        return REFUSED
    user_code = body.get("user_code")
    device_code = body.get("device_code")
    if not isinstance(user_code, str) or not isinstance(device_code, str):
        print("The server answered an unexpected sign-in.")
        return REFUSED
    print(f"Type this code on the Account screen, under Connect a terminal: {user_code}")
    token, last = wait_for_token(server, device_code, label, wait, sleep, clock)
    if token is None:
        if last:
            print(f"The server answered {last}.")
        else:
            print("Timed out waiting for approval.")
        return REFUSED
    config = load() or {}
    if not isinstance(config.get("salt"), str):
        config["salt"] = secrets.token_hex(16)
    config.update({"server": server, "token": token, "paused": False})
    save(config)
    print(f'Paired as "{label}".')
    return DONE


def status() -> int:
    """Print the server, whether this machine is paired and whether it is paused."""
    config = load()
    token = None if config is None else config.get("token")
    if not isinstance(token, str):
        print("Not paired.")
        return NOT_PAIRED
    server = str(config.get("server", ""))
    code, body = send("GET", "/api/local/me", None, token)
    if code == 200 and body.get("paired") is True:
        state = "paused" if config.get("paused") else "not paused"
        print(f'Paired to {server} as "{body.get("label")}"; {state}.')
        return DONE
    if code == 401:
        print("Not paired: this machine is no longer accepted.")
        return NOT_PAIRED
    if code == 200:
        print("Not paired: this machine is awaiting approval.")
        return NOT_PAIRED
    if code == 0:
        print(f"Could not reach {server}.")
        return REFUSED
    print(f"The server answered {code}.")
    return REFUSED


def set_paused(paused: bool) -> int:
    """Set the paused flag in the config; a machine without a token is not paired."""
    config = load()
    if config is None or not isinstance(config.get("token"), str):
        print("Not paired.")
        return NOT_PAIRED
    config["paused"] = paused
    save(config)
    print("Paused." if paused else "Resumed.")
    return DONE


def forget() -> int:
    """Delete the config file: the machine has to pair again."""
    path = config_path()
    if not path.exists():
        print("Nothing to forget.")
        return DONE
    path.unlink()
    print("Forgotten this machine's pairing.")
    return DONE


def main(argv: list[str], *, sleep: Any = time.sleep, clock: Any = time.monotonic,
         wall: Any = time.time) -> int:
    """Run one command; the clocks reach the pairing wait and the hook for tests."""
    if not argv:
        return DONE
    command, rest = argv[0], argv[1:]
    if command == "hook":
        payload = _read_payload()
        if "--dry-run" in rest:
            config = load()
            salt = "dry-run"
            if config is not None and isinstance(config.get("salt"), str):
                salt = config["salt"]
            answer = from_hook(payload, salt)
            if answer is not None:
                print(json.dumps(answer))
        else:
            hook(payload, wall())
        return DONE
    if command == "pair":
        selected = _pair_args(rest)
        if selected is None:
            return REFUSED
        return pair(*selected, sleep, clock)
    if command == "report":
        selected = _report_args(rest)
        if selected is None:
            return REFUSED
        return report(*selected)
    if command == "status":
        return status()
    if command == "pause":
        return set_paused(True)
    if command == "resume":
        return set_paused(False)
    if command == "forget":
        return forget()
    print(f"Unknown command: {command}")
    return REFUSED


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
