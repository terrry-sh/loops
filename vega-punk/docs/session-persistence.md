# Saved sessions

The terminal and web commands save sessions in SQLite by default. Vega-punk
uses `XDG_STATE_HOME/vega-punk/sessions` when `XDG_STATE_HOME` is an absolute
path, and `~/.local/state/vega-punk/sessions` otherwise. Each database is keyed
by the canonical workspace path, provider, and Copilot account host if applicable.
You can change models within that namespace and continue a saved session.

Pass `--state-file /path/to/sessions.sqlite3` on both launches to choose a
specific file in an existing directory. Use `--ephemeral` for in-memory sessions.
Python callers can pass `state_file` to `open_workspace` to opt into persistence.
The store uses a POSIX file lock, and one backend holds it at a time. Close the TUI before opening the
same database in the web backend, or close the web backend before opening the TUI.

## Recent conversation and archives

The live view retains up to 12 recent runs and rolls older runs out sooner as
the view grows. **History** pages through the archived messages, results, and
undelivered steering. Archives stay with the session until it is deleted.

Enable `session_search` with `--extra-tool session_search`. It searches prior
messages and tool output in the current session by default. Pass `session_id`
to search another saved session in the same workspace. Search returns matching
run IDs and excerpts from both recent and archived runs. Pass `next_before` as
the next request's `before` to continue through older history. The tool uses
the existing session store, including sessions saved before it was introduced.

New turns start with complete retained successful runs and up to 8 KiB of
older excerpts. Before each model call, the agent estimates input tokens,
including instructions and tools, and reserves the configured model output.
The CLI defaults to a 32,768-token context window. Set `--context-window` for
the model in use. Compaction retains the task and latest exchange, replaces
older messages with local excerpts, and can shorten a large tool result in the
model request. Keeping each tool call with its results preserves correlation.
The full original transcript stays in storage. The request inspector shows
which projection reached the model and its estimated token budget.

Each new run records its instruction sections, then saves the input of each
prepared model request before calling the adapter. Later requests store only
the added messages and any changed tool declarations. The trace follows the
run into **History**, including after a restart or an edit to `AGENTS.md`.
It records Vega-punk's inputs and provider/model metadata. Provider auth
headers and API keys are outside the captured request data. Older runs show
request details as unavailable.

## Follow-ups, forks, and export

Follow-ups are stored with their prompt and run options. After a successful
run, its terminal status and the admission of the next follow-up commit in the
same transaction. Cancelling, a failure, or recovery pauses unstarted
follow-ups. Resume the queue explicitly to start the next one.

Fork through any finished run, including one in **History**. The new session
contains the transcript and request inspections through that run and records
its source session and run. Pending follow-ups stay in the source session.
Forking copies session history, and both sessions still use the same workspace
files.

Export through a finished run to download a versioned JSONL file. It contains a
session header, each included run with its messages and tool results, and any
saved model-request traces. Exports contain conversation and project prompt
text. In the terminal, choose a path for the export. The browser downloads it.

## Migration, recovery, and backup

If you used `--state-file` with a legacy JSON checkpoint, pass that same path
again. Vega-punk validates the file and leaves a byte-for-byte sibling backup
named `<file>.v1-<id>.json` before atomically replacing the original path with
SQLite. Session and run IDs stay the same. The path may still end in `.json`.
Existing SQLite stores add the request-inspection table in a transaction.

Recovery preserves saved transcripts and marks an unfinished run as interrupted.
Pending steering remains visible as undelivered. A tool that was running at
the point of interruption is marked unknown, and recovery schedules no work.
The browser needs the new access token after a backend restart.

For a backup, close the backend and copy the database file or the entire
default sessions directory. Databases and legacy backups contain plaintext
conversation and tool data. Preserve the canonical workspace path when moving
a backup to another installation. The store checks the workspace and provider
identity on open.

## Commit boundaries

SQLite commits each archive move and its corresponding live-view update together.
Run admission, steering, completed model messages, tool start/result, and terminal
outcomes checkpoint before publication or the next scheduled action. A tool-start
checkpoint precedes the tool effect. Uncommitted token previews can be lost on an
abrupt restart. If archive rotation occurs during streaming, that rotation and
its snapshot are committed before publication.

A storage failure rolls back pending changes and stops admission and owned runs.
The backend reports `storage_status: failed` so clients can reconnect after storage
is available. Restart reconciles the last committed state and leaves any ambiguous
side effects for review.
