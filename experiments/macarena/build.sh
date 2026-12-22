#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
mkdir -p .local/macarena-bin
swiftc -O experiments/macarena/guest.swift -o .local/macarena-bin/guest
cat >.local/macarena-bin/guest.entitlements <<'XML'
<plist version="1.0"><dict><key>com.apple.security.virtualization</key><true/></dict></plist>
XML
codesign -fs - --entitlements .local/macarena-bin/guest.entitlements .local/macarena-bin/guest
