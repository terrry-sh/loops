set positional-arguments

ios_project := "vega-punk/ios/VegaCompanion.xcodeproj"
ios_build := "vega-punk/ios/build"
xcode := "env DEVELOPER_DIR=" + quote(env_var_or_default("DEVELOPER_DIR", "/Applications/Xcode.app/Contents/Developer"))
garmin_prg := "vega-punk/garmin/build/Vega.prg"

setup:
    uv sync --locked --package vega-punk

web-setup:
    pnpm --dir vega-punk/web install --frozen-lockfile

web-build:
    pnpm --dir vega-punk/web build

serve *args:
    uv run --locked --package vega-punk vega-punk serve --web-dist vega-punk/web/dist "$@"

# Install the Vega CLI and build the desktop web frontend.
install-desktop: install-cli web-setup web-build

# Install or update the standalone Vega CLI from this checkout.
install-cli:
    uv tool install --python 3.14 --with ./eppect --reinstall-package eppect --reinstall-package vega-punk ./vega-punk

# Locate the iPhone UDID to pass to install-ios.
ios-devices:
    {{ xcode }} xcrun xctrace list devices

# Regenerate the iOS Xcode project.
ios-project:
    xcodegen generate --use-cache --spec vega-punk/ios/project.yml

_ios-build destination *flags: ios-project
    destination="$1"; shift; {{ xcode }} xcodebuild -quiet -project {{ ios_project }} -scheme VegaCompanion -configuration Debug -derivedDataPath {{ ios_build }} -destination "$destination" "$@" build

# Build, sign, and install Vega on a trusted iPhone in Developer Mode.
install-ios device team bundle_id="dev.vegapunk.companion": (_ios-build ("platform=iOS,id=" + device) "-allowProvisioningUpdates" "-allowProvisioningDeviceRegistration" "CODE_SIGN_STYLE=Automatic" ("DEVELOPMENT_TEAM=" + team) ("PRODUCT_BUNDLE_IDENTIFIER=" + bundle_id))
    {{ xcode }} xcrun devicectl device install app --device "$1" {{ ios_build }}/Build/Products/Debug-iphoneos/VegaCompanion.app

# Build and install Vega on an iOS simulator by UDID.
install-ios-simulator device: (_ios-build ("platform=iOS Simulator,id=" + device) "CODE_SIGNING_ALLOWED=NO")
    {{ xcode }} xcrun simctl bootstatus "$1" -b
    {{ xcode }} xcrun simctl install "$1" {{ ios_build }}/Build/Products/Debug-iphonesimulator/VegaCompanion.app

# Build the Forerunner 955 app with your Connect IQ developer key.
garmin-build developer_key:
    #!/usr/bin/env bash
    set -euo pipefail
    compiler="${MONKEYC:-monkeyc}"
    if [[ "$compiler" == monkeyc ]] && ! command -v monkeyc >/dev/null; then
        case "$(uname -s)" in
            Darwin) sdk_config="$HOME/Library/Application Support/Garmin/ConnectIQ/current-sdk.cfg" ;;
            *) sdk_config="$HOME/.Garmin/ConnectIQ/current-sdk.cfg" ;;
        esac
        if [[ -r "$sdk_config" ]]; then
            compiler="$(<"$sdk_config")/bin/monkeyc"
        fi
    fi
    if ! command -v "$compiler" >/dev/null; then
        echo "Connect IQ compiler not found. Set an active SDK in SDK Manager or set MONKEYC." >&2
        exit 1
    fi
    if [[ ! -r "$1" || ! -f "$1" ]]; then
        echo "Cannot read Connect IQ developer key: $1" >&2
        exit 1
    fi
    mkdir -p "$(dirname {{ garmin_prg }})"
    "$compiler" -f vega-punk/garmin/monkey.jungle -d fr955 -y "$1" -o {{ garmin_prg }}

# Sideload onto the USB-connected Garmin over MTP or into an explicit Apps directory.
install-garmin developer_key target="mtp": (garmin-build developer_key)
    #!/usr/bin/env bash
    set -euo pipefail
    target="$2"
    if [[ "$target" == mtp ]]; then
        if ! command -v mtp-sendfile >/dev/null; then
            echo "Install libmtp (brew install libmtp on macOS) or pass the mounted Garmin Apps directory." >&2
            exit 1
        fi
        if ! output="$(LC_ALL=C mtp-sendfile {{ garmin_prg }} /GARMIN/APPS)" ||
           ! grep -Eq '^New file ID: [0-9]+' <<< "$output"; then
            printf '%s\n' "$output"
            echo "Garmin copy failed. Connect only the target watch in MTP mode and close other MTP apps." >&2
            exit 1
        fi
    else
        if [[ ! -d "$target" ]]; then
            echo "Garmin Apps directory not found: $target" >&2
            exit 1
        fi
        staged="$(mktemp "$target/.vega-install.XXXXXX")"
        trap 'rm -f -- "$staged"' EXIT
        cp {{ garmin_prg }} "$staged"
        mv -f "$staged" "$target/Vega.prg"
    fi
    echo "Copied Vega.prg. Safely disconnect the watch to load Vega."

# Install the desktop, physical iPhone, and Forerunner 955 apps.
install-all device team developer_key garmin_target="mtp" bundle_id="dev.vegapunk.companion": install-desktop (install-ios device team bundle_id) (install-garmin developer_key garmin_target)
