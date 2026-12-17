# Vega Garmin mode

Start a coding task on your computer, then answer Vega’s questions on your
watch while your phone stays in your pocket. Vega keeps working on the host
and pauses when it needs your input. The first target is the **Forerunner 955**
with a paired iPhone.

For the first implementation, see [build and setup](companion-setup.md).
The prototype uses a separate loopback companion listener behind Tailscale
Serve and shares a run from the iPhone. The design below covers the intended
experience and follow-up architecture.

## The watch experience

1. After one-time pairing, start a task on the desktop with **Garmin mode**
   enabled and share that run with your iPhone for a limited time. The phone
   can now stay locked.
2. Open **Vega** from the watch’s app list. See **Working**, a pending question,
   or the run’s final status. The watch checks on open and refreshes at a
   bounded rate while the app is visible. Refresh is also available by button.
3. Use **UP/DOWN** to highlight an answer, **START** to review it, then **START**
   again to send. **BACK** backs out without answering. Start with no answer
   selected on each new question. Touch is optional.
4. Show **Sent** only after Vega accepts the answer. Return to **Working**,
   the next question, or the run’s final status.

Example question and answer review:

```text
          VEGA                         SEND ANSWER?
   How should empty                  Show empty state
   search results look?

   > Show empty state                 START  Send
     Hide results                     BACK   Go back
```

Use **two choices by default** and a third only when it represents a genuinely
different direction. Use a high-contrast layout sized for a 260 × 260 round
display. Reserve its widest area for the question and answers. As a starting
budget, aim for 80 characters of question text and 22 per choice; verify wrapping
with the actual 955 fonts, including narrow rows near the edge. Keep the complete
question available while choosing. If the full text or all answers cannot be
displayed legibly, show **Needs a longer answer** and leave the question open
for the desktop. Backing out also leaves it open. The MVP is silent and shows
question text only inside the watch app.

The iPhone companion pairs the watch, claims the desktop’s pairing code,
shows whether the watch and host are reachable, and lets the user disconnect.
The desktop remains the full interface for starting work, answering in free text,
and reviewing changes and results.

## How it connects

```text
Forerunner 955       iPhone companion       Host gateway          Vega-punk
Connect IQ app ←BLE→ Connect IQ Mobile SDK ←private HTTPS→ status/answer ←loopback RPC→ agent
```

- **Watch:** A Monkey C `watch-app` with `Communications` permission, built for
  `fr955`. Garmin lists the 955 / Solar at Connect IQ API level 5.2. Use
  `Toybox.Communications.transmit` and `registerForPhoneAppMessages` for small
  request/reply messages while the watch app is open.
- **iPhone:** A SwiftUI app using Garmin’s official iOS SDK. Garmin Connect
  handles initial device selection; the iOS SDK communicates with the known
  device over BLE. Keep the SDK message delegate at app scope, enable the
  Bluetooth LE background mode, and use short HTTPS requests in response to
  watch messages. Store the gateway credential in the device’s Keychain with
  after-first-unlock access so it can be used while the phone is locked.
- **Host:** A small gateway next to Vega, reached over HTTPS on a trusted LAN
  or private VPN. Vega stays on loopback, and its bearer token stays on the host.
  A desktop-issued, single-use pairing code gives the phone a revocable gateway
  credential. The gateway permits status reads and choice submissions only for
  the **one run explicitly shared** with that phone. The share expires, and any
  replacement run needs a new share. Sharing doesn’t change the run’s configured
  tools or workspace permissions.

The first release uses watch-initiated requests. The phone doesn’t need to
maintain a live connection to Vega while it’s in the background. If a request
times out, show **Phone not responding**; if the phone replies but can’t reach
the gateway, show **Host unavailable**. Stop polling when the watch app closes.
A disconnect or expired share doesn’t answer or cancel anything.

## Reuse Vega’s question tool

Vega already exposes one pending `snapshot.question` per session via
`session/attach`, and accepts replies through `run/answer_question` under the
`vega.question` extension. The gateway can keep one snapshot/SSE subscription
for the shared session and reattach on a gap or reconnect. During reconciliation,
report that status is unavailable rather than serve an old question as current.

Start by using the existing `vega.run.instructions` field to tell the model:

> When a decision needs my input, ask one short question in plain language.
> Offer two distinct actionable answers, or three if all three matter. Keep
> each answer short and specific. If a decision needs more context than the
> watch can show, ask the full question so I can answer it on the desktop.

Treat those instructions as guidance. The gateway only produces a choice card
for a pending question with two or three choices that fit the watch’s display
contract. Keep the model’s text and ordering; never truncate the question,
rewrite an answer, or pick a subset of the options to make a card fit.

The minimal watch contract is versioned and independent of Vega RPC:

| Watch request | Gateway result |
| --- | --- |
| `sync` | `working`, `question`, `needs_desktop`, `finished`, or `unavailable` |
| `answer(card_id, choice_id)` | `accepted`, `stale`, or `unavailable` |

A `question` carries an opaque `card_id`, the exact question, and ordered
`{choice_id, label}` pairs. Include a request ID echoed in every reply so
the watch can ignore delayed replies from an earlier view or request.
The gateway binds each card to the share, Vega server instance, session, run,
and question. It resolves the selected choice to the original answer text
and sends it with those identifiers and a stable `mutation_id` for that card
and choice. Vega’s controller arbitrates concurrent replies. A desktop answer,
cancellation, or restart makes any outstanding card stale; fetch current state
instead of applying the selection to a different question.

If a confirmation times out, show **Couldn’t confirm** rather than **Sent**.
An explicit retry of the same selection within the valid share and server
instance uses the same mutation ID so Vega can return its existing receipt.
If the result can’t be recovered, refresh and leave the outcome unconfirmed.
BLE delivery alone doesn’t establish that the agent received an answer.

## Build and validate in this order

1. **Prove the locked-phone round trip.** Sideload a one-question app on a
   physical 955 and install a minimal iPhone bridge. Have the watch request a
   canned question and send a choice; return an acknowledgement from a tiny
   HTTPS test service. Test both legs with the iPhone foregrounded, locked
   immediately, and locked after it’s had time to suspend. Repeat on Wi-Fi and
   cellular when using the private VPN. Test Bluetooth loss and recovery,
   force-quit, and restart before first unlock separately. Record round-trip
   latency and whether the phone had to be touched. Garmin documents background
   wake as a capability; the SDK and OS behavior on the actual phone are the
   release gate. A force-quit or reboot may require reopening the app.
2. **Run a real Vega question end to end.** Use a deterministic model fixture
   that calls `question`. Share the run from the desktop and exercise both the
   two- and three-choice paths. Confirm the accepted choice resumes the same
   run exactly once. Test a dropped acknowledgement, desktop/watch reply races,
   expired shares, reconnect, and restart with a question on screen. Then try a
   live model on a small coding task to see how often its questions fit.
3. **Tune the 955 interaction.** Check legibility, button navigation with touch
   disabled, and the visible waiting and failure states on the watch. If the
   custom iOS BLE bridge can’t reliably respond after suspension, test a
   watch-initiated `Communications.makeWebRequest` through Garmin Connect against
   a narrowly scoped HTTPS endpoint. Verify locked-phone behavior and private
   host reachability before choosing it. The iPhone app can still handle setup.

After the 955 works, the same status/choice contract can support other Garmin
models, an Android bridge, or a watchOS client. Add an opt-in haptic or a status
glance only after the open-to-check experience is dependable.

### References

- [Forerunner 955 device reference](https://developer.garmin.com/connect-iq/device-reference/fr955/) and [Connect IQ compatibility](https://developer.garmin.com/connect-iq/compatible-devices/)
- [Garmin Mobile SDK for iOS](https://developer.garmin.com/connect-iq/articles/core-topics/Mobile_SDK_for_iOS.html), [Toybox.Communications](https://developer.garmin.com/connect-iq/api-docs/Toybox/Communications.html), and [Garmin-proxied web requests](https://developer.garmin.com/connect-iq/articles/core-topics/HTTPS.html)
- [Apple’s Bluetooth state restoration rules](https://developer.apple.com/documentation/technotes/tn3115-bluetooth-state-restoration-app-relaunch-rules)
- [Vega’s current local protocol](local-web.md#protocol-implementation)
