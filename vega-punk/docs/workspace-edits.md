# Workspace edits

`--extra-tool diff` enables a read-only comparison against a snapshot taken
before the run's first model request. It includes changes to tracked files and
non-ignored untracked files in a Git workspace, including changes made through
Bash. Call `diff` without arguments for a list of changed paths or provide
`path` for a unified text diff of one file. The Git index is left untouched.
The tool captures regular files up to its snapshot limits and reports incomplete
coverage or a truncated preview in its response. The baseline lasts for the
current run.

Enable individual editing tools in [`vega-punk config`](../README.md#configure-tools).
Pass `--no-edits` to disable dedicated edits or `--allow-edits` to permit
the configured tools. Use `--no-commands` to disable shell access as well.
[Command execution](commands.md)

```sh
just serve --provider anthropic --model YOUR_MODEL_ID --allow-edits
```

This is a backend-owned capability for the configured workspace and all its
sessions. The browser and model cannot enable it through a task or RPC option.
Initialization advertises `file_edits` separately from the host command policy.
The terminal and web app display the active policy. The existing
loopback listener and bearer token still apply. Use [permission rules](extensions.md#permissions-and-one-time-approvals)
to request approval for specific paths or edits. A patch must pass the
policy for every target before Vega applies it.

## Tool behavior

`edit` accepts a `path` and up to 16 replacements in an `edits` array. Each
entry has `old_text` and `new_text`. All entries match against the original
UTF-8 file, so their order is immaterial. Each `old_text` must match exactly
once, and the matches must not overlap. The tool checks all replacements
before committing the file in one atomic operation. Both `edit` and
`edit_file` also accept the single-replacement form with top-level `path`,
`old_text`, and `new_text`.

```json
{"path":"config.txt","edits":[{"old_text":"port=3000","new_text":"port=8080"},{"old_text":"debug=true","new_text":"debug=false"}]}
```

Empty `old_text` and identical replacements fail. Read the file and include
enough context before editing. UTF-8 bytes and line endings outside the
matches remain unchanged. Ordinary permission bits are preserved.

`write` takes `path` and `content` and writes the entire UTF-8 file. It creates
missing parent directories and the file as needed. `create_file` accepts the
same fields and requires a new file in an existing directory. Creation
publishes a new file atomically and fails if another writer creates the
destination during staging. New files and parent directories use owner-only
permissions. Directories created during a `write` can remain if the operation
is cancelled or fails before publishing the file.

`patch` takes a `changes` array with up to 16 distinct paths. Each change has
a `path` and an `operation`. Use `new_text` for `create`, both `old_text` and
`new_text` for `edit`, and the complete expected `old_text` for `delete`.
The tool checks every change before modifying files and returns the applied
paths. It commits each file individually, so a late error or cancellation can
leave earlier changes in place.

The web server uses a 16 KiB file/result size limit, consistent with read_file.
Headless callers can construct WorkspaceFiles with another positive bound
(64 KiB by default). Arguments are bounded and reject unknown/duplicate keys,
non-string values, malformed Unicode, absolute paths, parent traversal, and
Git metadata paths. Symlink components are rejected using POSIX descriptor
relative operations with no-follow flags. Non-regular files, read-only files,
special permission bits, non-UTF-8 input, and oversized results fail.

`edit`, `write`, `edit_file`, and `create_file` return a JSON receipt with
`path`, `created`, `before_sha256` (null for a new file), `after_sha256`,
`bytes_written`, `diff`, and `diff_truncated`. The diff is a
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

## Run checkpoints

When edits are enabled, the controller checkpoints each file changed by
`edit`, `write`, `patch`, `edit_file` or `create_file`. With commands enabled, Bash and
`run_command` also contribute checkpoints. The first original and the last written version belong to the source session and run. Overlapping
edits from another writer invalidate automatic restore. The journal stores
full plaintext file contents and ordinary permission bits in the session
database, or in memory for ephemeral sessions. Keep the database and backups
private. Session deletion removes its checkpoints. Forks and JSONL exports
omit the journal, though tool receipts and prompts can contain file text.

The `vega.changes` extension provides `run/changes` with `session_id` and
`run_id` for finished runs. The returned file list includes status, operation
and a bounded diff preview. Use `run/undo` with the same fields plus the
server instance ID (`server_instance_id`) and session sequence (`expected_seq`)
from review. An optional `path` selects one recorded file. Repeated undo skips
already restored files. An old server or session sequence requires a new review.

Undo requires idle runs and background jobs throughout the workspace. It
checks all selected paths before changing any, rejects divergent content or
permissions, and rechecks each path at commit. Like patch, each file commits
individually. A late error may leave earlier restores in place. SQLite and the
filesystem cannot commit atomically together. Inspect the workspace after
a crash or storage failure. Undo does not restore ownership, extended metadata,
directories, processes, database transactions, external services or Git state.

### Shell snapshots

Vega-punk takes a snapshot immediately before launching each command and after
process cleanup. This includes managed Bash jobs, unsuccessful exits, timeouts
and cancellation. Wait for jobs to finish before reviewing the run. If the
backend crashes before recording the final snapshot, inspect the workspace
manually.

Git lists tracked and non-ignored untracked files below the workspace root.
Outside a repository, Vega-punk uses Git with an empty index to discover files.
A separate temporary Git index and object database cache eligible contents.
Capture creates no commits and leaves the repository index and branches alone.
The temporary store may contain sensitive files and is removed on normal
shutdown. Changed UTF-8 text and permission bits enter the same SQLite journal
as dedicated edits. Later modifications block restore. A rename generally
appears as one deletion and one creation.

Capture is best effort. It requires Git and considers up to 20,000 paths and
256 MiB per snapshot. It skips files over 2 MiB, symlinks, special files,
Git metadata and the active session database. Binary changes are excluded
from the journal. A warning in Changes or the rollback preview indicates
incomplete capture. A shell command can still run when capture fails.

Changes by other programs during a command can be attributed to that command.
Review the paths and diffs, especially for long-running servers. Use separate
worktrees to isolate tasks. Unlisted files stay in place.
