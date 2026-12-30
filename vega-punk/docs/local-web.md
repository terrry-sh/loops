# Local web controller

Vega-punk serves a static Svelte 5 and TypeScript frontend on numeric loopback.
Vite builds HTML, CSS and JavaScript into `web/dist`. The Python process serves
the files, JSON-RPC and SSE on one origin. It owns session storage, run ordering,
queued work, conflict detection and recovery. Node is needed only for development
and building the frontend.

## Run

Install the [workspace prerequisites](../../README.md#run-vega-punk) and `just`, then run from the repository root.

```sh
just setup
just web-setup
just web-build
just serve
```

Open the printed `http://127.0.0.1:7440` URL and paste the printed access token.
Choose **New session** if the workspace has none; connecting never creates one
automatically.
Tokens are generated per server process, required for all protocol endpoints,
and kept in browser sessionStorage for refresh within that tab. They are never
put in URLs. [Sessions are saved by default](session-persistence.md). After a
restart, enter the new token to reattach. A restarted backend recovers the
transcript and marks any interrupted work for review.

`just serve --root /path/to/workspace --port 7441` changes the configured
workspace/port. Workspaces come from the host, not browser-supplied directories.
`--web-dist /path/to/web/dist` overrides the built asset location. The Python
wheel does not bundle the web build; deployment must supply that directory.

The CLI enables only [Bash](commands.md) by default on POSIX and displays
host command access in the app. Select other tools in
[`vega-punk config`](../README.md#configure-tools) before launching the server.
Use `--no-commands` or `--no-edits` to disable
the corresponding tools. [Workspace edit semantics](workspace-edits.md)

## Using the workspace

Use the sidebar to search sessions by title. Each session opens in a tab.
Closing a tab leaves the session and any running task on the server. Refreshing
restores open tabs and the selection. Unsent drafts stay in memory per session
until you reload. Press **Ctrl+K** or **Cmd+K** to find a command or session.

Press **Enter**, **Ctrl+Enter** or **Cmd+Enter** to send and **Shift+Enter** for a
newline. Use **+** for task instructions. Select **Build** to
switch to **Plan** for a read-only task. While a task runs, sending steers that
run. Use **Alt+Enter** to queue a separate task with the selected mode.

Open **Run activity** for tool status and token counts. **Inspect request**
shows the inputs to each model request. **Changes** lists checkpointed edits
and shows unified or split previews. Undo requires confirmation. The Python
backend checks the session sequence and file contents before restoring files.

Expand a tool call to see its arguments and output. **Stop** cancels an active run. When the
agent asks a question, choose a suggested answer or enter your own. Use **History**
to browse runs that have been archived from the live view. Refresh reattaches to an
authoritative snapshot and then observes updates. Disconnecting an observer does
not cancel the backend-owned run.

The session menu beside the title includes **Delete session** when the backend
advertises deletion support. It stays disabled while running/cancelling. The
confirmation names the session and focuses **Keep session** first. Confirming
removes its conversation/history and run/tool records; workspace files stay unchanged.
The client pauses its observer, sends the captured instance/sequence, and refreshes
the session list after any outcome. It never retries deletion automatically. If
reconciliation fails, task input stays disabled until reconnect. Deleting the
last session clears the transcript; choose New session explicitly to continue.

Select the model button in the composer to change provider, model ID or
reasoning effort. See [model setup](../README.md#choose-a-model). Prompts,
images, history and tool results go to that provider.

## Protocol implementation

The `vega.images` extension accepts image parts in the input array for
`run/start`, `run/steer` and `session/follow_ups`, for example
`{"type":"image","media_type":"image/png","data":"<base64>"}`.
The desktop client can fetch the processed image with an authenticated
GET to `/v1/images/{session_id}/{image_id}`. Snapshots carry only references
with dimensions and media type. The companion listener has no image endpoint.

The adapter exposes these protocol endpoints.

- POST `/v1/rpc`: initialize, session/create, session/list, session/attach,
  session/delete, session/status, session/history, session/follow_ups, session/fork,
  session/rename, session/summarize_branch, session/rollback, subscription/close, run/start, run/steer, run/answer_question, run/inspect,
  run/changes, run/undo and run/cancel.
- POST `/v1/session/export` streams a JSONL download for a `session_id`. An
  optional `through` selects the last included finished run by one-based ordinal.
- GET `/v1/subscriptions/{id}/events`: authenticated fetch/SSE with bounded queues.
- GET `/v1/schema`: JSON Schema for the implemented notification and snapshot types.
- GET `/healthz`: readiness only.

Commands use string IDs, strict params, protocol version 1, and server-instance
IDs on mutations. Duplicate mutations return the original admission result;
changed params conflict. Busy and stale sessions reject new work. Reconnecting
takes a new snapshot plus tail; there is no Last-Event-ID replay. The browser
checks identities, sequence continuity, known states, and runtime data shapes.
It does not automatically retry uncertain mutations. Backend restart never
automatically resubmits a task.

The advertised `vega.session_delete` extension adds [idle-session deletion](session-lifecycle.md).
`vega.run_steer` adds `run/steer`. Pass `server_instance_id`, `mutation_id`,
`session_id`, `run_id`, and `input` (the same text items as `run/start`).
The response contains `run_id`, `message_id`, and `seq`. A stale run ID or a
run that is finishing or cancelling returns `run_not_steerable`. The snapshot
lists pending and undelivered input in `steering`. At the next request boundary,
pending inputs move to the same run's transcript as user messages in submission
order, after any tool results. The run keeps its existing request budget.

`vega.follow_ups` adds `session/follow_ups`. Use `action: "add"` with the active
`run_id`, an `input`, and optional run `extensions`. Use `action: "remove"` or
`"resume"` with a `follow_up_id`. These mutations also require the server
instance, mutation, and session IDs. A resume starts the oldest item in an idle
session. The snapshot includes `follow_ups` and `follow_ups_paused`.

`vega.session_fork` adds `session/fork`. Pass `server_instance_id`,
`mutation_id`, `session_id`, and `through` to create a new session through a
finished run. Omit `through` to copy all finished history. Add `message_id`
to fork through a message within the selected run, or `before_message: true`
to exclude that message and subsequent work. Run boundaries that include tool
calls must preserve complete results. Session listings include `forked_from`
for navigating related sessions. `vega.session_export` advertises the authenticated download
endpoint. Both features include archived runs.

`session/rename` accepts the server instance, session and mutation IDs,
`expected_seq` and a printable `title` up to 60 characters. Subscribers receive
`session/updated`. `session/summarize_branch` takes `session_id`, `target_id`
and optional `focus`. The live model returns a draft in `text` with request
and token counts. This operation can incur charges even if the draft is discarded.

For `session/rollback`, send `session_id`, `server_instance_id`, `expected_seq`
and an optional one-based `first_run`. Preview the returned prompt and files,
then repeat with `confirm: true` after user confirmation. Switch to the returned
session ID. For redo, set `redo: true` on the untouched rewind branch and
follow the same preview and confirmation process. If the connection drops
after confirmation, inspect the session list and local files before retrying.

Send `/compact` or `/compact [focus]` as the text of an idle live provider's `run/start` to generate
and checkpoint a semantic conversation summary. The normal run lifecycle
reports progress, usage, completion, cancellation and errors.

`vega.question` adds `run/answer_question`. A pending question appears in the
session snapshot with `question_id`, `run_id`, `tool_call_id`, `question`, and
`options`. Send `server_instance_id`, `mutation_id`, `session_id`, `run_id`,
`question_id`, and the text `answer`. The response returns `run_id`,
`question_id`, and `seq`. The backend records the answer before resuming the
run. Reattaching to the same backend shows an unanswered question again.
Cancelling a run or recovering an interrupted run clears its pending question.

With `vega.model`, initialization lists `providers` and the launch defaults.
Send `session/model` with the server instance, mutation and session IDs,
`expected_seq` and a `selection` such as
`{"provider":"openai","model":"gpt-4.1","reasoning":"default"}`.
An idle session with no queued prompts accepts the change and emits
`session/updated`. A null snapshot selection uses the launch defaults.

`vega.run` carries task instructions.
`vega.snapshot_notifications` includes a full authoritative snapshot
with each event. The client replaces its projection from that snapshot. Individual
event data still carries run/message/tool updates. Complete text messages are
supported. Streaming providers advertise `text_deltas`.
`durable_sessions` identifies a SQLite-backed session. `storage_status` is
memory, ready, or failed. A failed store makes /healthz return 503
and stops new work. Streamed messages retain partial text
on failure/cancellation; see [streaming semantics](streaming.md). Tool input stays
null until there is a validated input projection; arguments_json is an additional
escaped diagnostic field, not a promise of validated input. Run-local tool IDs are
namespaced by run in the GUI projection.

`session/list` returns up to 16 sessions by default and accepts a page size of
1 through 64. Pass the returned `next_cursor` as `cursor` to continue listing.
`vega.session_history` advertises `session/history`, which accepts `session_id`
and an optional exclusive `before` ordinal. It returns one archived run and its
next cursor. Omit `before` to read the newest archived run.
`vega.run_inspection` advertises `run/inspect`. Pass `session_id`, `run_id`,
and an optional one-based `request_index`. Omit the index for the latest
recorded request. The response contains the run's instruction sections and
the selected request's model format, input messages, and available tools.

With `vega.extensions`, send `config/reload` with `{}` to validate settings
and retrieve the current tool and command catalog. Active runs keep their
original settings. With `vega.approvals`, a pending question can have
`approval: true`. Send `run/answer_question` with the usual `server_instance_id`,
a fresh `mutation_id`, matching `session_id`, `run_id` and `question_id`,
`approval: true`, and an `answer` of `Allow once` or `Deny`.
Companion clients cannot grant approval. See the
[workspace extensions guide](extensions.md) for policy examples.

OpenRPC generation, generated client types, reasoning blocks
and remote deployment remain follow-up work.

Complete successful runs supply the next turn's bounded model context. Archived
runs and interrupted work remain available to the reader through the transcript.

## Ownership, bounds, and access

The workspace owns an Eppect ManagedRuntime for the agent roots. The server
owns the HTTP listeners and closes them before releasing the workspace.
The session coordinator performs admission, deduplication, snapshot replacement,
and event sequencing on one asyncio-compatible loop. Persistent controllers serialize
RPC and event transactions, awaiting checkpoint writes in joined workers before
publishing updates or scheduling actions. In-memory controllers apply changes
synchronously. Both publish without waiting for network observers. Cancellation acknowledgement is separate from terminal
state, which arrives after owned request/tool cleanup. A pending tool without a
result becomes unknown on cancellation; it is not automatically replayed.

Initialization advertises limits for 32 subscriptions, 12 MiB desktop requests (64 KiB for companions),
512 KiB snapshots, and 32 events or 4 MiB per subscriber queue.
Up to 12 recent runs stay in the live snapshot. Older runs move to the archive.
Normal snapshot changes reserve terminal-state headroom.
Overflow closes only that subscription; reattach for fresh state. Unattached
subscriptions expire after 30 seconds. Normal mutation admission is capped at 512
retained keys; cancellation and session deletion share reserved cleanup capacity. A GUI read is capped at 16 KiB.
Restarting resets the process mutation budget. Deleting an idle session removes
both its live transcript and its archived runs.

The listener binds 127.0.0.1, rejects other Host names and cross-origin requests,
and requires a bearer token for RPC, schema, and event streams. Assistant
messages use Markdown with raw HTML and images disabled. Only HTTP(S) links are clickable. Tool results, user input
and diffs render as text. Static assets have a restrictive CSP. The workspace
file tool still assumes trusted local files; root resolution is not an OS sandbox.

## Developing the frontend

The CLI resolves provider settings and tool policy before opening a workspace.
The worktree lease covers both conversation transfer and the frontend lifetime.
The web and companion servers share listener startup and cleanup. Each listener
has its own token, origin checks and route permissions.

The web app handles global shortcuts and supplies commands to the command
palette. The palette owns filtering and keyboard selection. Branch operations and
response decoding live in `client/sessions.ts`. The tree indexes sessions by
parent once per list change, then filters the ordered rows as the user types.
Undo and redo use the sequence captured when the dialog opens, so a concurrent
change invalidates confirmation. An undo ordinal belongs only to its dialog.

After setup, run `pnpm --dir vega-punk/web dev` alongside `just serve`. Vite
rebuilds the static files on edits. Refresh the browser to pick up changes.

From `vega-punk/web`, run `pnpm check`, `pnpm build`, then `pnpm test`.
Install the test browser once with `pnpm exec playwright install chromium --only-shell`.
The tests launch the workspace's Python CLI with an isolated temporary
configuration, test model and ephemeral sessions.

The theme adapts neutral colours and button sizing from
[OpenCode UI v2.6.7](https://github.com/anomalyco/opencode/tree/v2.6.7/packages/ui).
The build includes the [MIT notice](../web/public/opencode-LICENSE.txt).
