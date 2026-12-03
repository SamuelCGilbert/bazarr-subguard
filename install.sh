#!/bin/sh
# Install subguard into Bazarr's config folder (run on the host, or inside the container).
#   ./install.sh /path/to/bazarr/config
# Copies the scripts into <config>/subguard/, keeps an existing subguard.conf, and matches the
# folder's owner to Bazarr's config folder so Bazarr's user can write there.
set -eu
CONFIG=${1:-}
if [ -z "$CONFIG" ] || [ ! -d "$CONFIG" ]; then
  echo "usage: $0 /path/to/bazarr/config   (the folder mounted as /config in Bazarr's container)" >&2
  exit 1
fi
if [ ! -f "$CONFIG/config/config.yaml" ]; then
  echo "warning: $CONFIG/config/config.yaml not found; is this Bazarr's config folder?" >&2
fi
SRC=$(cd "$(dirname "$0")" && pwd)
DEST="$CONFIG/subguard"
mkdir -p "$DEST"
cp "$SRC/subguard.py" "$SRC/hook.sh" "$SRC/subguard.conf.example" "$DEST/"
[ -f "$DEST/subguard.conf" ] || cp "$SRC/subguard.conf.example" "$DEST/subguard.conf"
chmod 755 "$DEST/subguard.py" "$DEST/hook.sh"
chown -R "$(stat -c %u:%g "$CONFIG")" "$DEST" 2>/dev/null || true
echo "Installed to $DEST"
echo "Next:"
echo "  1. Edit $DEST/subguard.conf (at least SUBGUARD_SWEEP_ROOTS if you want the library sweep)."
echo "  2. In Bazarr: Settings > Subtitles > Post-Processing: on, command:"
echo "       /config/subguard/hook.sh \"{{episode}}\" \"{{subtitles}}\""
echo "  3. Optional: a cron job on the host that runs the worker hourly (see README)."
