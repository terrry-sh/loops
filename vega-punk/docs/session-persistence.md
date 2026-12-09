# Session checkpoints

Session persistence is opt-in. Build the Astro app, then start the backend with an
explicit checkpoint path in an existing private directory:

```sh
just serve --state-file /path/to/vega-punk-sessions.json
```

The default remains process-local. No database, new dependency, background agent,
or automatic task resubmission is introduced. Add the usual provider/model and
tool-policy flags on every startup; saved history does not grant tool permissions.

Initialization advertises durable_sessions and storage_status. The browser keeps
the selected session ID across a durable backend restart, requests a fresh snapshot,
and shows a recovery notice. Enter the newly printed bearer token after restart;
tokens and instance mutation IDs are not restored.

SessionStore stores immutable snapshots plus the complete provider-independent
history used for subsequent requests. The histories use tagged user/assistant/
tool-result records and explicit tool-call records, separate from the GUI schema.
Format version 1 validates history against completed text/tool projections;
future opaque provider continuation data requires an explicit format evolution.

A checkpoint is bound to the canonical workspace path, provider, and explicit
model ID. Copilot checkpoints also bind to the GitHub account host. A mismatch,
unsupported version, corrupt JSON, duplicate keys, invalid
references/history, or exceeded bounds fails instead of silently dropping data.
Limits remain 16 sessions, 32 runs/session, 512 KiB snapshots, and 32 MiB for the
whole checkpoint.

The file is atomically replaced in its existing parent directory. Staged data and
the containing directory are synced, and new checkpoint files use mode 0600.
A companion .lock file holds a nonblocking POSIX exclusive lock for the store's
lifetime, preventing two servers from using one file concurrently. Symlink files
and non-regular checkpoint/lock files are rejected. Store operations serialize,
run in joined worker threads, and do not leave an OS operation running after
caller cancellation. Cancellation may still commit a complete checkpoint.

recover_session preserves completed history and stable session IDs. An active
run becomes failed with backend_restarted, active_run_id is cleared, partial
streaming messages become interrupted, queued tools become cancelled, and
running tools become unknown. Its sequence advances once. No model/tool work is
scheduled by recovery; incomplete groups never enter continuation history.

Conversation and tool data are stored in plaintext, and may contain sensitive
content. The format adds no credential, bearer-token, subscription, fiber, or
authorization-grant fields. Runtime authorization must be supplied anew. Atomic replacement and locking require
POSIX/local filesystem semantics. This is not encryption, a backup system, or
exactly-once side-effect recovery. A failure after replacement can leave a newer
checkpoint even if the caller did not receive success.

Tests use actual completed agent transcripts and temporary files. They cover
round trips, crash-state reconciliation, lock contention/double entry, schema
and identity rejection, failed replacement cleanup, joined cancellation, and
symlink rejection.

## Commit and execution boundaries

The persistent controller serializes RPC and event transactions. Session creation/deletion,
run admission, cancellation, completed model messages, tool start/result, and
terminal outcomes await an atomic checkpoint before publication or the next
scheduled action. A tool-start checkpoint precedes the tool effect. Snapshot,
history, and mutation-cache updates roll back together if saving fails. Run roots
launch only after durable admission; duplicate mutations in the same process
return the original result. A disconnected/cancelled HTTP observer joins its
accepted transaction and does not cancel or resubmit the agent.

Stream starts, text deltas, and model-request counts are previews in memory until
the next saved boundary. Abrupt process loss can discard that preview text.
Graceful shutdown stops admissions/observers, joins HTTP transactions, then
interrupts agent roots and saves terminal views after their owned cleanup,
keeping the store locked/open throughout. No checkpoint is written per token.

On a checkpoint failure the controller rolls back its pending projection,
closes observers, interrupts owned roots, rejects further work with
storage_unavailable, reports storage_status=failed, and returns 503 readiness.
Initialize remains available for diagnosis. Restart reconciles the last checkpoint;
there is no in-process retry or tool replay. A result-save failure can therefore
leave an executed tool marked unknown on recovery. A failure after atomic
replacement may leave newer state on disk than the rollback in memory.

Only successful, complete run transcripts become subsequent model context.
Failed/cancelled/interrupted runs remain visible without entering that history.
Session/run retention limits persist across restarts. [Delete an idle session](session-lifecycle.md)
to remove its complete transcript/history and free capacity. Archival and context
pruning are not implemented. Use a separate checkpoint for a fresh store.

Integration tests exercise real HTTP stop/restart and lock ownership, restored
context, paused disk admission versus observers, cancelled request ownership,
disk failure before and after tool execution, and joined streaming shutdown.
