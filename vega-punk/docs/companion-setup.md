# Vega iPhone and Garmin setup

The iPhone app connects to a running Vega-punk instance over Tailscale HTTPS.
It lists sessions, shows run status, and submits suggested or typed answers. A
paired Forerunner 955 can connect over Bluetooth and answer the current run’s
two- or three-choice questions through the iPhone.

## 1. Connect Vega to your tailnet

Connect the host and iPhone to the same tailnet and enable MagicDNS and HTTPS
certificates for Tailscale Serve. Start Vega as usual, adding `--companion-port`.
For example, after [building the web frontend](../../README.md#run-vega-punk):

```sh
uv run --locked --package vega-punk vega-punk serve \
  --web-dist vega-punk/web/dist --companion-port 7441
```

The default scripted provider can exercise the whole question flow without
model credentials. For coding tasks, start Vega with a configured live provider
such as `--provider anthropic --model YOUR_MODEL_ID`.

On the host, configure [Tailscale Serve](https://tailscale.com/kb/1242/tailscale-serve)
for the companion port. This example uses HTTPS port 8443 so port 443 can be
used for another service:

```sh
tailscale serve --bg --https=8443 http://127.0.0.1:7441
```

On macOS, if `tailscale` is not on your PATH, use
`/Applications/Tailscale.app/Contents/MacOS/Tailscale` for the command.

The app takes the full `https://….ts.net:8443` address printed by Serve and
Vega’s **Companion token**. The phone uses the Tailscale VPN already installed
on iOS. The companion listener binds loopback and only permits session listing,
compact run status, and question answering. Keep the full desktop listener on
its local port; use Serve rather than Funnel. The companion token is separate
from the desktop token and rotates on Vega restart. Paste the new token after
restarting the host.

## 2. Build and connect the iPhone app

With Xcode, [XcodeGen](https://github.com/yonaskolb/XcodeGen), and an iPhone
running iOS 17 or later:

```sh
xcodegen generate --spec vega-punk/ios/project.yml
open vega-punk/ios/VegaCompanion.xcodeproj
```

Select your signing team and run **VegaCompanion** on the iPhone. Xcode fetches
Garmin’s Connect IQ Mobile SDK. In Vega, enter the Serve address and companion
token, tap **Connect**, then open a session. The host connection is stored in
Keychain. You can answer questions here even without a watch.

## 3. Install and pair the Garmin app

Install the [Connect IQ SDK](https://developer.garmin.com/connect-iq/sdk/),
download the **Forerunner 955 / Solar** device in SDK Manager, and create a
[Connect IQ developer key](https://developer.garmin.com/connect-iq/connect-iq-basics/your-first-app/).
Build from the Garmin project directory with `monkeyc` from the SDK:

```sh
cd vega-punk/garmin
monkeyc -f monkey.jungle -d fr955 -y /path/to/developer_key.der -o Vega.prg
```

With the watch connected by USB, copy `Vega.prg` into `GARMIN/APPS` and eject
the watch. Pair it with the iPhone in Garmin Connect, then tap **Pair a watch**
in Vega and select the 955 in Garmin Connect’s device picker.

## 4. Answer a question

1. In the Vega desktop web UI, create or open an idle session and click
   **Try a watch question**. The default scripted provider asks which to review
   first: **README** or **Tests**. No files are read or changed in this demo.
   With a live model, ask it to use the question tool with two short choices
   before it edits anything.
2. Open that session on the iPhone and tap **Share this run with Garmin**.
   The share lasts one hour or until stopped, and is stored only for the
   lifetime of the iPhone app process. The next run needs its own share.
3. Open **Vega** on the watch. Use **UP/DOWN** to choose, **START** to review,
   and **START** again to send. **BACK** dismisses the review without answering.
   A longer question or one without two or three short choices stays available
   on the iPhone and desktop.

The app requests Bluetooth background execution and gives each watch relay up
to 12 seconds to finish its HTTPS request and BLE reply. A force-quit or system
termination clears the watch share; reopen Vega on the iPhone and share the run
again. Test the locked-phone round trip on the physical 955 before relying on it.
