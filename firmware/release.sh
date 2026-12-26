#!/usr/bin/env bash
# Build a firmware sketch and publish it as a GitHub release for OTA.
#
# Tag and OTA image are named ota-firmware-ddmmyy-HHMM(.bin), e.g. ota-firmware-221226-1430.bin.
# The release is marked latest; the backend's default OTA_URL (.../releases/latest) resolves
# to its ota-firmware-*.bin, so after publishing just run:
#   python backend/services/sensor_logger/ota_update.py --ssid <wifi>
#
# Usage: firmware/release.sh [options] [sketch]      (sketch default: slave_rotation)
#   -n, --dry-run      build and check only, publish nothing
#   -m, --notes TEXT   extra text for the release notes
#   --allow-dirty      release even if the sketch has uncommitted changes
#   -h, --help         show this help
set -euo pipefail

FQBN="${FQBN:-esp32:esp32:heltec_wifi_lora_32_V3}"

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
die()   { echo "error: $*" >&2; exit 1; }
log()   { echo "==> $*"; }

DRY_RUN=0 ALLOW_DIRTY=0 NOTES="" SKETCH="slave_rotation"
while [[ $# -gt 0 ]]; do
  case "$1" in
    -n|--dry-run)     DRY_RUN=1 ;;
    -m|--notes)       NOTES="${2:?--notes needs text}"; shift ;;
    --allow-dirty)    ALLOW_DIRTY=1 ;;
    -h|--help)        usage 0 ;;
    -*)               echo "unknown option: $1" >&2; usage 1 ;;
    *)                SKETCH="$1" ;;
  esac
  shift
done

FW_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git -C "$FW_DIR" rev-parse --show-toplevel)"
SKETCH_DIR="$FW_DIR/$SKETCH"

command -v arduino-cli >/dev/null || die "arduino-cli not found"
[[ $DRY_RUN -eq 1 ]] || command -v gh >/dev/null || die "gh not found"
[[ -f "$SKETCH_DIR/$SKETCH.ino" ]] || die "no sketch at $SKETCH_DIR/$SKETCH.ino"
[[ -f "$SKETCH_DIR/ota_handler.h" ]] \
  || die "$SKETCH has no ota_handler.h: once flashed, nodes could no longer be updated over the air"

# --- The release must match a commit ------------------------------------------
cd "$REPO_ROOT"
SHA="$(git rev-parse HEAD)"
SHORT="$(git rev-parse --short=7 HEAD)"
DIRTY=""
if [[ -n "$(git status --porcelain -- "$SKETCH_DIR")" ]]; then
  [[ $ALLOW_DIRTY -eq 1 ]] || { git status --short -- "$SKETCH_DIR" >&2
    die "uncommitted changes in firmware/$SKETCH (commit them, or pass --allow-dirty)"; }
  DIRTY="-dirty"
fi
# gh creates the tag on GitHub, so the commit has to be there already
if [[ $DRY_RUN -eq 0 ]]; then
  git fetch --quiet origin
  [[ -n "$(git branch -r --contains "$SHA" 2>/dev/null)" ]] \
    || die "commit $SHORT is not on origin: push it first"
fi

# --- Release name: ota-firmware-ddmmyy-HHMM ----------------------------------------
TAG="ota-firmware-$(date +%d%m%y-%H%M)"
ASSET_NAME="$TAG.bin"                           # backend resolves releases/latest to ota-firmware-*.bin
if [[ $DRY_RUN -eq 0 ]] && gh release view "$TAG" >/dev/null 2>&1; then
  die "release $TAG already exists: wait a minute and run again"
fi

# --- Build ----------------------------------------------------------------------
OUT="$SKETCH_DIR/build/release"
rm -rf "$OUT"
log "Building $SKETCH ($FQBN) at $SHORT$DIRTY"
arduino-cli compile --fqbn "$FQBN" --build-path "$OUT" --warnings default "$SKETCH_DIR"

BIN="$OUT/$SKETCH.ino.bin"
[[ -f "$BIN" ]] || die "build produced no $BIN"

# --- Check the image is fit for OTA ---------------------------------------------
# First byte 0xE9 = ESP32 app image (not the merged/bootloader image)
[[ "$(head -c1 "$BIN" | od -An -tx1 | tr -d ' ')" == "e9" ]] || die "$BIN is not an ESP32 app image"
PARTS="$OUT/partitions.csv"
if [[ -f "$PARTS" ]]; then
  grep -q 'ota_1' "$PARTS" || die "partition table has no ota_1 slot: OTA would fail on the nodes"
  SLOT_HEX="$(awk -F, '$3 ~ /ota_0/ {gsub(/ /,"",$5); print $5}' "$PARTS")"
  SIZE="$(stat -c %s "$BIN")"
  if [[ -n "$SLOT_HEX" ]] && (( SIZE > SLOT_HEX )); then
    die "image ($SIZE bytes) does not fit the OTA slot ($((SLOT_HEX)) bytes)"
  fi
fi

DIST="$OUT/dist"
mkdir -p "$DIST"
cp "$BIN" "$DIST/$ASSET_NAME"
SIZE="$(stat -c %s "$DIST/$ASSET_NAME")"
MD5="$(md5sum "$DIST/$ASSET_NAME" | cut -d' ' -f1)"
SHA256="$(sha256sum "$DIST/$ASSET_NAME" | cut -d' ' -f1)"
echo "$MD5  $ASSET_NAME" > "$DIST/$ASSET_NAME.md5"
# Full image for flashing a new board over USB at 0x0 (never for OTA)
[[ -f "$OUT/$SKETCH.ino.merged.bin" ]] && cp "$OUT/$SKETCH.ino.merged.bin" "$DIST/usb-flash-merged.bin"

CORE="$(arduino-cli core list | awk -v c="${FQBN%:*}" '$1==c {print $1" "$2}')"
LIBS="$(arduino-cli lib list 2>/dev/null | awk 'NR>1 && NF {print "- " $0}' | sed -E 's/ {2,}/ /g')"

NOTES_FILE="$DIST/notes.md"
cat > "$NOTES_FILE" <<EOF
OTA firmware, built from \`firmware/$SKETCH\`.

| | |
|---|---|
| Commit | \`$SHA\`${DIRTY:+ (**built with uncommitted changes**)} |
| Board | \`$FQBN\` |
| Core | \`$CORE\` |
| Size | $SIZE bytes |
| MD5 | \`$MD5\` |
| SHA-256 | \`$SHA256\` |

\`$ASSET_NAME\` is the OTA app image. \`usb-flash-merged.bin\` is only for flashing a new board over USB at 0x0.
${NOTES:+
$NOTES
}
<details><summary>Libraries</summary>

$LIBS
</details>
EOF

log "Built $ASSET_NAME: $SIZE bytes, MD5 $MD5"
if [[ $DRY_RUN -eq 1 ]]; then
  log "Dry run: would publish release $TAG with:"
  ls -l "$DIST"
  exit 0
fi

# --- Publish ----------------------------------------------------------------------
log "Publishing release $TAG"
gh release create "$TAG" \
  --target "$SHA" \
  --title "$TAG" \
  --notes-file "$NOTES_FILE" \
  --latest \
  "$DIST/$ASSET_NAME" "$DIST/$ASSET_NAME.md5" \
  $( [[ -f "$DIST/usb-flash-merged.bin" ]] && echo "$DIST/usb-flash-merged.bin" )

REPO="$(gh repo view --json nameWithOwner -q .nameWithOwner)"
log "Done: https://github.com/$REPO/releases/tag/$TAG"
log "OTA URL: https://github.com/$REPO/releases/download/$TAG/$ASSET_NAME"
log "(the backend default https://github.com/$REPO/releases/latest now resolves to it)"
