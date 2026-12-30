# Saved sessions

The terminal and web commands save sessions in SQLite by default. Vega-punk
uses `XDG_STATE_HOME/vega-punk/sessions` when `XDG_STATE_HOME` is an absolute
path, and `~/.local/state/vega-punk/sessions` otherwise. Each database is keyed
by the canonical workspace path, launch provider and applicable endpoint or Copilot host.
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

Live sessions reconstruct the conversation from completed runs, independent of
live-view archive rotation. Before each model call, the agent estimates input
tokens, including instructions and tool schemas, and reserves the configured
model output. The CLI uses the Anthropic model information endpoint or
Copilot catalog limits, falling back to 32,768 tokens. An explicit
`--context-window` takes precedence. Exploration agents inherit the window
and summarization settings.

Automatic semantic compaction starts when estimated input exceeds the context
window minus the larger of the compaction reserve and the output reserve. The
default compaction reserve is 15% of the window with a minimum of 16,384 tokens,
capped at half the window. Use `--compaction-reserve` to choose a token count
and `--compaction-keep-recent` to choose the recent conversation budget (15,000
tokens by default, reduced as needed to leave room for the summary). The
summarizer makes tool-free requests using the session's model, passes the
previous summary and the newly selected conversation prefix, and retains full
recent message/tool-result groups. Long inputs are summarized in bounded chunks.
The summary and the last covered message and run ordinal checkpoint with the
successful run. Subsequent requests load from that boundary and summarize only
newly covered history. Failed or cancelled runs leave the prior checkpoint
available. Summary requests share the request budget and rate limiter.
The summary prompt asks for objectives, constraints, decisions, progress,
files, blockers and next steps. The checkpoint separately retains up to 128
recent distinct read paths and 128 changed paths from successful file tools.
Only a bounded excerpt of these lists goes into subsequent requests.

The SQLite `compaction_history` table retains older checkpoints in order.
A fork selects the newest checkpoint whose covered messages survive the cut.
Each child stores its own historical checkpoints. The opt-in
`--background-compaction` mode computes a checkpoint after a successful idle
turn at 80% of the configured threshold. The controller checks the session
snapshot again inside the write transaction before committing the summary,
usage and inspector trace together. The generation step runs outside that
transaction, so a foreground turn can proceed while the provider responds.
Failure falls back to the normal foreground check. A stale or cancelled attempt
may still incur provider charges.

With automatic compaction on, explicit input-length rejections can trigger
one recovery attempt per run before any text has streamed. Vega-punk keeps the
pending message and steering inputs, reduces history, and resends the request.
It never reruns completed tools. If a summary request is itself too large the
summarizer can split it into smaller chunks within the same request budget.

Use `/compact [focus]` or **Compact** while idle to summarize all conversation since
the preceding checkpoint. `--no-auto-compaction` keeps manual compaction
available.
Live requests may shorten oversized tool results at the hard context limit;
original observations remain available in the archive. The request inspector
records both the summarization requests and the conversation projections.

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

For finer-grained branching, choose **Fork message** in the terminal or **Fork
before** / **Fork after** on a browser message. Each included assistant tool
call keeps its complete results. A partial run has a `fork_boundary` outcome;
its request inspection is omitted because the original may contain later work.
Both full and message-level forks inherit eligible summaries, including for
archived runs. A fork before the first checkpoint rebuilds from its raw prefix.
The origin records the session, run, message and side of the cut.

`/tree` shows the fork relationships. A branch handoff compares complete
message prefixes and summarizes the divergent source messages into an editable
draft. A handoff does not silently modify the destination history.
See [conversation branches and rewind](../README.md#conversation-branches-and-rewind)
for coordinated undo and redo, and [worktrees](../README.md#isolated-git-worktrees)
for copying a conversation between checkouts.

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
