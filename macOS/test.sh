#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p build
swiftc -swift-version 6 Sources/Client.swift Sources/Updates.swift Sources/SearchOptions.swift Sources/Highlight.swift Sources/Archive.swift Sources/StatusMenu.swift Tests/ClientTests.swift -o build/ClientTests
"${PYTHON:-python3.14}" -ISB Tests/service.py "$PWD/build/ClientTests"
