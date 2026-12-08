# Workspace edits

The server registers read_file by default.
The separate --allow-commands capability grants broader host access; see
[command execution](commands.md). File-edit policy does not constrain enabled commands. Start with --allow-edits to register
edit_file and create_file as well:

```sh
just serve --provider anthropic --model YOUR_MODEL_ID --allow-edits
```

This is a backend-owned capability for the configured workspace and all its
sessions. The browser and model cannot enable it through a task or RPC option.
Initialization advertises execution_policy as read_only or workspace_edits,
the terminal prints it, and the app displays it beside the model. The existing
loopback listener and bearer token still apply. There is no per-edit approval
flow in this slice; approvals remains false.

## Tool behavior

edit_file takes exactly path, old_text, and new_text string fields. It replaces
one unique exact occurrence in an existing UTF-8 regular file. Missing or
ambiguous matches (including overlapping occurrences) fail as tool observations.
Empty old_text and identical replacements fail. Read the file and include enough
context before editing. UTF-8 bytes and line endings outside the match remain
unchanged; ordinary executable/permission bits are preserved.

create_file takes exactly path and content string fields. Its parent directory
must already exist. It publishes a new file atomically and fails if the
destination exists, even if another writer creates it during staging. New files
use owner-only permissions. Neither tool creates directories, deletes files, or
edits Git metadata.

The web server uses a 16 KiB file/result size limit, consistent with read_file.
Headless callers can construct WorkspaceFiles with another positive bound
(64 KiB by default). Arguments are bounded and reject unknown/duplicate keys,
non-string values, malformed Unicode, absolute paths, parent traversal, and
Git metadata paths. Symlink components are rejected using POSIX descriptor
relative operations with no-follow flags. Non-regular files, read-only files,
special permission bits, non-UTF-8 input, and oversized results fail.

Both tools return a JSON receipt with path, created, before_sha256 (null for a
new file), after_sha256, bytes_written, diff, and diff_truncated. The diff is a
human-readable preview capped at 8 KiB of UTF-8, not an applyable patch or full
metadata backup. The app validates this projection and renders text safely.
Read the file again when a complete result is needed.

## Commit and cancellation

All edits from one shared WorkspaceFiles instance serialize through a lock.
The server shares it across edit/create tools and sessions. Existing files are
checked for content and identity/metadata changes before commit. Data is staged
in the same directory, synced, and atomically replaces the original; creation
uses atomic fail-if-exists linking. Staged files are removed on normal completion,
errors, and joined cancellation.

The blocking worker is joined before cancellation completes. A cancellation flag
prevents a commit that has not yet passed the final check. Cancellation after that
point can leave a committed edit: Stop does not undo filesystem effects. If the
tool result was not delivered, its view becomes unknown after cleanup. Inspect
the file and reconcile before asking for another edit; no automatic retry occurs.

These are trusted local workspace tools, not an OS security sandbox or a
filesystem compare-and-swap transaction. External processes are not locked, and
there is a race between the final conflict check and replacement. Atomic rename
changes file identity and can break hard-link relationships. Ownership, ACLs,
extended attributes, and crash recovery are not preserved/implemented; ordinary
mode bits are the metadata preserved here. A filesystem stall may delay joined
cancellation. This initial implementation requires POSIX filesystem APIs.
