"""Turn one Claude Code hook event into a fixed word for the butler.

The hook's input holds the prompt, a tool's arguments and results, the working
directory and the transcript path: none of it may leave the machine. This script
keeps only a salted SHA-384 hash of the session id, cut to 128 bits, one word
from a fixed table, and on a tool's end its duration and whether it passed. A
commit or a pull request is recognised from the command on this machine, and
the command itself is never copied. Standard library only: it runs on a
customer's system Python, with nothing installed.

The same script pairs the machine with the customer's account. `pair` starts a
device sign-in, shows the short code the owner approves on the Account screen,
then keeps the machine token in connector.json, which no command prints.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# The hook events that say something about the session. Any other event is
# silence, not a report. Claude Code documents these names (hooks reference);
# PermissionDenied is not one, so a denial is inferred from the PermissionRequest
# and the tool's failure instead.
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
    "PreCompact",
    "SubagentStart",
    "SubagentStop",
)

_NOTIFICATIONS = {
    "permission_prompt": "waiting_for_owner",
    "elicitation_dialog": "waiting_for_owner",
    "elicitation_url_dialog": "waiting_for_owner",
    "idle_prompt": "idle",
}
# A word that must not wait for the batch window: the owner is asked, a plan is
# shown, or the session is done.
_FLUSH_WORDS = frozenset({"waiting_for_owner", "plan_posted", "idle", "session_ended"})
# Seconds a report may wait in the queue before the next hook sends it.
BATCH_SECONDS = 3.0
# The most a report's ago_ms may say, so the server's bound holds.
MAX_AGO_MS = 10_000
# The server accepts at most this many reports in one POST.
MAX_BATCH = 50


def _word(payload: dict[str, Any]) -> str | None:
    """The fixed word for a hook event, or None when the event says nothing."""
    name = payload.get("hook_event_name")
    if name == "SessionStart":
        return "session_started"
    if name == "UserPromptSubmit":
        return "prompt_sent"
    if name == "PreToolUse":
        tool = payload.get("tool_name")
        if tool == "AskUserQuestion":
            return "waiting_for_owner"
        if tool == "ExitPlanMode":
            return "plan_posted"
        return "tool_started"
    if name in ("PostToolUse", "PostToolUseFailure"):
        return "tool_done"
    if name == "PermissionRequest":
        return "waiting_for_owner"
    if name == "Notification":
        notification = payload.get("notification_type")
        return _NOTIFICATIONS.get(notification) if isinstance(notification, str) else None
    if name in ("Stop", "StopFailure"):
        return "idle"
    if name == "SessionEnd":
        return "session_ended"
    if name == "PreCompact":
        return "compacted"
    if name == "SubagentStart":
        return "subagent_started"
    if name == "SubagentStop":
        return "subagent_finished"
    return None


def _passed(payload: dict[str, Any]) -> bool:
    """Whether a tool event passed: a failure hook or a non-zero exit code fails.

    Nothing else of the response is read or copied.
    """
    if payload.get("hook_event_name") == "PostToolUseFailure":
        return False
    response = payload.get("tool_response")
    if isinstance(response, dict):
        for key in ("exitCode", "exit_code"):
            code = response.get(key)
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                return False
    return True


def _command(payload: dict[str, Any]) -> str:
    """The shell command of a Bash tool event, read here and never copied."""
    if payload.get("tool_name") != "Bash":
        return ""
    arguments = payload.get("tool_input")
    if not isinstance(arguments, dict):
        return ""
    command = arguments.get("command")
    return command if isinstance(command, str) else ""


_COMMIT = re.compile(r"\bgit\b[^\n;&|]*\bcommit\b")
_PR = re.compile(r"\b(?:gh\s+pr\s+create|glab\s+mr\s+create)\b")


def _made(command: str) -> str | None:
    """commit_made or pr_opened for a successful command, matched on this machine."""
    if _COMMIT.search(command):
        return "commit_made"
    if _PR.search(command):
        return "pr_opened"
    return None


def _tool_key(payload: dict[str, Any]) -> str:
    """The key that pairs a tool's end with its start: its own id, else its name."""
    tool_id = payload.get("tool_use_id")
    if isinstance(tool_id, str):
        return tool_id
    name = payload.get("tool_name")
    return name if isinstance(name, str) else ""


# A SHA-384 digest is 96 hex characters; keeping 32 leaves 128 bits for the id.
SESSION_HASH_HEX = 32


def session_hash(session_id: str, salt: str) -> str:
    """The first 32 hex characters of a salted SHA-384 of a session id: 128 bits."""
    digest = hashlib.sha384((salt + session_id).encode()).hexdigest()
    return digest[:SESSION_HASH_HEX]


def from_hook(payload: Any, salt: str, now: float | None = None,
              starts: dict[str, Any] | None = None,
              streak: int | None = None) -> dict[str, Any] | None:
    """The report for one hook payload, or None when it reports nothing.

    No value from the prompt, paths, command or response is copied: only the
    fixed word, the session's salted hash and the fields the word carries.
    """
    if not isinstance(payload, dict):
        return None
    event = _word(payload)
    if event is None:
        return None
    session_id = payload.get("session_id")
    session = session_hash(session_id, salt) if isinstance(session_id, str) else None
    report: dict[str, Any] = {"session": session, "event": event, "ago_ms": 0}
    if payload.get("hook_event_name") in ("PostToolUse", "PostToolUseFailure"):
        passed = _passed(payload)
        made = _made(_command(payload)) if passed else None
        if made is not None:
            report["event"] = made
            return report
        start = (starts or {}).get(_tool_key(payload))
        seconds = 0
        if isinstance(start, (int, float)) and now is not None:
            seconds = int(min(86_400, max(0, round(now - start))))
        report["seconds"] = seconds
        report["passed"] = passed
        if not passed:
            report["streak"] = (streak or 0) + 1
    return report


DONE = 0
REFUSED = 1
NOT_PAIRED = 2

TIMEOUT = 3.0
# SessionEnd hooks get 1.5 seconds from Claude Code, so this one may not wait.
END_TIMEOUT = 1.0
# A session's last word and counters matter for a day; older entries leave state.json.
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


# The image's machine-wide config, written by the guest setup at boot. A
# customer's own machine has no such file and pairs into their home instead.
SYSTEM_CONFIG = Path("/etc/tribeira/connector.json")


def load() -> dict[str, Any] | None:
    """The saved config, or None when there is none or it cannot be read.

    A paired customer machine uses its own config; in a VM the connector runs
    as agent and reads the machine-wide file the guest wrote.
    """
    for path in (config_path(), SYSTEM_CONFIG):
        try:
            value = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    return None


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


@contextlib.contextmanager
def _state_lock():
    """One hook at a time reads, appends to and rewrites the queue.

    Two hooks starting together would otherwise both read the same queue and
    one would erase the other's report when it saved.
    """
    folder = config_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = os.open(folder / "state.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        os.close(handle)


def load_state() -> dict[str, Any]:
    """The queue, session words and tool starts, or an empty state."""
    try:
        value = json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    if "sessions" in value or "queue" in value:
        return value
    # A state file written before batching held only the last word per session.
    return {"sessions": value}


def _prune(values: dict[str, Any], now: float) -> None:
    """Drop session records older than a day and repair a partial state."""
    sessions = values.get("sessions")
    values["sessions"] = {
        key: item for key, item in (sessions if isinstance(sessions, dict) else {}).items()
        if isinstance(item, dict) and isinstance(item.get("time"), (int, float))
        and now - item["time"] <= KEEP_SECONDS
    }
    for key in ("queue",):
        if not isinstance(values.get(key), list):
            values[key] = []
    for key in ("starts",):
        if not isinstance(values.get(key), dict):
            values[key] = {}


def save_state(values: dict[str, Any], now: float) -> None:
    """Write the state, dropping session records older than a day."""
    _prune(values, now)
    _write_json(state_path(), values)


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
    """Send one batch of reports, and unpair on a 401 so later hooks stay silent."""
    status, _answer = send(
        "POST", "/api/local/states", body, config.get("token"), timeout=timeout)
    if status == 401:
        # The machine was revoked. Keep the config but lose the token, so
        # status says not paired and no later hook wastes a request.
        config["token"] = None
        save(config)
    return status


def _flush_queue(config: dict[str, Any], values: dict[str, Any], now: float) -> None:
    """Send queued reports in batches of at most fifty, keeping any unsent."""
    while values["queue"]:
        batch = values["queue"][:MAX_BATCH]
        for one in batch:
            moment = one.pop("moment", None)
            one.pop("time", None)
            ago = 0 if not isinstance(moment, (int, float)) else round((now - moment) * 1000)
            one["ago_ms"] = int(min(MAX_AGO_MS, max(0, ago)))
        timeout = END_TIMEOUT if any(one["event"] == "session_ended" for one in batch) else TIMEOUT
        if _send_state(config, {"reports": batch}, timeout) != 200:
            return
        values["queue"] = values["queue"][len(batch):]
        values["last_send"] = now


def _counter(entry: dict[str, Any], report: dict[str, Any]) -> None:
    """Add one report to its session's last word, time and plausibility counters."""
    entry["reports"] = int(entry.get("reports", 0)) + 1
    entry["last_event"] = report["event"]
    entry["time"] = report.get("time", entry.get("time", 0.0))
    if report["event"] != "tool_done":
        if any(key in report for key in ("seconds", "passed", "streak")):
            entry["plausibility_flags"] = int(entry.get("plausibility_flags", 0)) + 1
        return
    if report.get("passed") is False:
        entry["failed_tools"] = int(entry.get("failed_tools", 0)) + 1
        streak = int(report.get("streak", 0))
        entry["streak"] = max(int(entry.get("streak", 0)), streak)
        if streak <= 0:
            entry["plausibility_flags"] = int(entry.get("plausibility_flags", 0)) + 1
    else:
        entry["streak"] = 0
        if "seconds" not in report or report.get("streak"):
            entry["plausibility_flags"] = int(entry.get("plausibility_flags", 0)) + 1


def hook(payload: Any, now: float) -> None:
    """Queue the state for one hook payload and send it when the batch is due.

    Nothing is sent when the machine is unpaired or paused, the payload cannot
    be read, or the event maps to nothing. A failure here must leave no trace:
    Claude Code reads a hook's output into the session, so a lost report is
    better than a broken session.
    """
    try:
        config = load()
        if config is None or config.get("paused") is True:
            return
        token = config.get("token")
        salt = config.get("salt")
        if not isinstance(token, str) or not isinstance(salt, str):
            return
        with _state_lock():
            values = load_state()
            _prune(values, now)
            starts = values["starts"]
            session_id = payload.get("session_id") if isinstance(payload, dict) else None
            if not isinstance(session_id, str):
                return
            session = session_hash(session_id, salt)
            entry = values["sessions"].get(session)
            if not isinstance(entry, dict):
                entry = {}
            old_streak = int(entry.get("streak", 0))
            report = from_hook(payload, salt, now, starts, old_streak)
            if report is None:
                return
            name = payload.get("hook_event_name")
            tool = payload.get("tool_name")
            pending = values.get("permission")
            if name == "PermissionRequest":
                values["permission"] = {"tool": tool, "time": now}
            elif isinstance(pending, dict) and pending.get("tool") == tool:
                if report["event"] == "tool_started":
                    # The tool a PermissionRequest asked about then ran.
                    report["event"] = "allowed"
                    starts[_tool_key(payload)] = now
                    values.pop("permission", None)
                elif (report["event"] == "tool_done" and report.get("passed") is False
                      and _tool_key(payload) not in starts):
                    # It failed before running: the owner denied it.
                    report = {"session": session, "event": "denied", "ago_ms": 0}
                    values.pop("permission", None)
            if name == "PreToolUse" and report["event"] == "tool_started":
                starts[_tool_key(payload)] = now
            elif name in ("PostToolUse", "PostToolUseFailure"):
                starts.pop(_tool_key(payload), None)
            # Send what has waited its window before adding this moment, so the
            # batch that goes is exactly what had queued, not this hook too.
            last = values.get("last_send")
            if isinstance(last, (int, float)) and now - last >= BATCH_SECONDS and values["queue"]:
                _flush_queue(config, values, now)
            elif not isinstance(last, (int, float)):
                values["last_send"] = now
            report["moment"] = now
            report["time"] = now
            values["queue"].append(report)
            entry = dict(entry)
            _counter(entry, report)
            values["sessions"][session] = entry
            if report["event"] in _FLUSH_WORDS:
                _flush_queue(config, values, now)
            save_state(values, now)
    except Exception:  # noqa: BLE001, S110 - a hook must never fail the session
        pass


def _report_args(argv: list[str]) -> tuple[str, str] | None:
    """The --session and --event of a report, or None if malformed."""
    session: str | None = None
    event: str | None = None
    index = 0
    while index < len(argv):
        flag = argv[index]
        if flag not in ("--session", "--event") or index + 1 >= len(argv):
            print(f"Unknown option: {flag}")
            return None
        value = argv[index + 1]
        index += 2
        if flag == "--session":
            session = value
        else:
            event = value
    if session is None or event is None:
        print("report needs --session and --event.")
        return None
    return session, event


def report(session: str, event: str) -> int:
    """Send one state report from explicit arguments, for another tool's hook."""
    config = load()
    if config is None or config.get("paused") is True:
        return NOT_PAIRED
    token = config.get("token")
    salt = config.get("salt")
    if not isinstance(token, str) or not isinstance(salt, str):
        return NOT_PAIRED
    body: dict[str, Any] = {
        "session": session_hash(session, salt), "event": event, "ago_ms": 0}
    timeout = END_TIMEOUT if event == "session_ended" else TIMEOUT
    try:
        return DONE if _send_state(config, {"reports": [body]}, timeout) == 200 else REFUSED
    except Exception:  # noqa: BLE001 - an unreachable server is REFUSED
        return REFUSED


def _read_payload() -> Any:
    """The hook object on standard input, or None when it cannot be read."""
    try:
        return json.loads(sys.stdin.read())
    except Exception:  # noqa: BLE001 - malformed input is no payload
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
                print(json.dumps({"reports": [answer]}))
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
