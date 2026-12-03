# Privacy

The connector reports a session's state, never its content.

## What leaves the machine

Every report carries one fixed word, the time it waited to be sent, and on a
tool's end its duration and whether it passed. The prompt, a tool's arguments and
results, the working directory and the transcript path never leave the machine.

## The session pseudonym

The `session` field is a pseudonym, not the session id.

- **Salted.** Each machine has its own random salt, `secrets.token_hex(16)` (32
  hex characters), made once by `pair` and kept in `connector.json`. The same
  session under another machine's salt gives another id.
- **One-way.** The id is `SHA-384(salt + session_id)`: neither the salt nor the
  session id can be recovered from it.
- **Truncated on purpose.** A SHA-384 digest is 96 hex characters. The connector
  keeps the first 32, so **128 bits** of the 384 reach the wire. That leaves 64
  bits of collision resistance, as before, and keeps the id short enough for the
  wire and the local state file.

Earlier versions used the first 32 hex characters of a salted SHA-256; no
SHA-256 remains in the session hash. Because the digest changed, ids stored by an
older connector no longer match. A pseudonym has no other use, so this only
renames sessions on the server.

## Local files

`connector.json` holds the server, the machine token, the salt and the paused
flag; the folder is mode 0700 and the file 0600. The machine token is never
printed.
