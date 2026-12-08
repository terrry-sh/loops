# Session lifecycle

The local backend advertises `vega.session_delete` in initialization extensions.
A controller may send `session/delete` through the authenticated version-1 RPC
endpoint with these strict parameters:

```json
{
  "server_instance_id": "current-server-instance",
  "mutation_id": "unique-mutation-id",
  "session_id": "session-to-remove",
  "expected_seq": 12
}
```

Success returns `{"session_id":"session-to-remove","deleted":true}`. The operation
removes the entire retained session: its messages, tool receipts, runs, and
successful-run model history. Workspace files and tool side effects are untouched.
This is removal, not secure erasure; separate backups may still contain transcripts.
The desktop web toolbar exposes deletion only when the extension is advertised.
Its confirmation names the session and initially focuses Keep session. Active
sessions disable the action. The command uses the instance and sequence captured
when confirmation opened, so changes from another tab still require reconciliation.
The caller pauses its observer to avoid a stream-close reconnect racing deletion.

Only idle sessions can be deleted. Stop an active run and wait for terminal cleanup
first; running/cancelling sessions return `session_busy`. An outdated sequence
returns `conflict`, an old server instance returns `instance_changed`, and a missing
session returns `not_found`. Fetch a fresh snapshot before a new deletion attempt.
There is no force-delete or implicit cancellation path.

Mutations use the same process-scoped fingerprint/deduplication rules as run
admission. Repeating the same request returns its original deletion receipt;
reusing that mutation ID with changed parameters returns `mutation_conflict`.
Receipts remain bounded and are not evicted when a session is removed. Deletion
and cancellation share reserved capacity up to 1,024 total mutation keys; normal
admission stops at 512. Deletion frees a session slot, not the process mutation
budget. Restart resets that budget and changes the instance ID.

The durable controller commits the remaining session set before acknowledging or
closing that session's observers. A cancelled HTTP caller joins the transaction;
its outcome may still be successful. Failed storage restores the pending in-memory
session and retains the prior checkpoint, then enters the existing failed-store
state. A failure after atomic replacement may leave the newer state on disk;
restart and inspect the session list to reconcile uncertain outcomes. Never replay
agent work as part of reconciliation.

After a successful removal, all subscriptions for that session close. Other
sessions and observers continue. A new attach to the removed session returns
`not_found`; refresh the session list. The checkpoint format remains version 1:
deletion changes the retained session set, not the saved record schema.

## Web reconciliation

After every deletion attempt, the client reads the session list. A matching
acknowledgement followed by absence confirms removal. If a response was lost,
absence establishes that the session is no longer retained; presence keeps the
session selected and surfaces the error. The mutation is never automatically
retried. An unreadable list or contradictory acknowledgement disables task input
until reconnect. Other retained sessions can be selected after removal. An empty
list clears the transcript and waits for an explicit New session action, including
after refresh or deletion from another tab; reconnect never creates replacement
sessions or resubmits work.
