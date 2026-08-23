#!/bin/sh
# nettally installer.  Usage:
#   curl -fsSL https://raw.githubusercontent.com/Doublefire-Chen/nettally/main/install.sh | sudo sh
set -eu

REPO="${NETTALLY_REPO:-Doublefire-Chen/nettally}"
REF="${NETTALLY_REF:-main}"
BINDIR="${BINDIR:-/usr/local/bin}"
URL="https://raw.githubusercontent.com/$REPO/$REF/nettally"

[ "$(id -u)" = 0 ] || { echo "nettally: run as root" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "nettally: python3 required" >&2; exit 1; }
command -v systemctl >/dev/null 2>&1 || { echo "nettally: systemd required" >&2; exit 1; }

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT

if [ -f "./nettally" ]; then
	cp ./nettally "$tmp"                      # local checkout
elif command -v curl >/dev/null 2>&1; then
	curl -fsSL "$URL" -o "$tmp"
elif command -v wget >/dev/null 2>&1; then
	wget -qO "$tmp" "$URL"
else
	echo "nettally: need curl or wget" >&2; exit 1
fi

python3 -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" "$tmp" \
	|| { echo "nettally: downloaded file is not valid python" >&2; exit 1; }

install -d "$BINDIR"
install -m 0755 "$tmp" "$BINDIR/nettally"
echo "nettally installed to $BINDIR/nettally"
exec "$BINDIR/nettally" setup
