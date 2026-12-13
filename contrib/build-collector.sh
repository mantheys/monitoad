#!/bin/sh
# Build dist/monitoad-collect: one file with everything the server side needs, no Pillow.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/monitoad" "$root/dist"
cd "$root/src/monitoad"
cp *.py "$tmp/monitoad/"
rm "$tmp/monitoad/__main__.py" "$tmp/monitoad/display.py" "$tmp/monitoad/touch.py"
cp -r modules "$tmp/monitoad/"
rm -rf "$tmp/monitoad/modules/__pycache__"
python3 -m zipapp "$tmp" -m monitoad.collect:cli -p "/usr/bin/python3 -I" -o "$root/dist/monitoad-collect"
chmod 755 "$root/dist/monitoad-collect"
# A forgotten file should fail here, not on the server.
python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import monitoad.collect' "$root/dist/monitoad-collect"
echo "$root/dist/monitoad-collect"
