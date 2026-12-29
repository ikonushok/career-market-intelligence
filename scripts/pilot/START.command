#!/bin/sh
cd "$(dirname "$0")" || exit 1
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
for interpreter in python3.14 python3.13 python3.12 python3.11 python3; do
    if command -v "$interpreter" >/dev/null 2>&1; then
        "$interpreter" -I start.py "$@" && exit 0
        echo "See README.md"
        read -r answer
        exit 1
    fi
done
echo "Python 3.11-3.14 required"
read -r answer
exit 1
