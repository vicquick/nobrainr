#!/usr/bin/env bash
# Install the standalone nobrainr-cli (stdlib-only Python zipapp) from a GitHub release.
#
#   install-cli.sh [--version cli-vX.Y.Z] [--prefix DIR] [--from-file PATH] [--url URL] [--agent NAME]
#
#   --version    release tag (default: newest cli-v* release)
#   --prefix     install directory (default: ~/.local/bin; /usr/local/bin when run as root)
#   --from-file  install a local nobrainr-cli.pyz instead of downloading (SHA256SUMS next to it is checked if present)
#   --url/--agent  write ~/.config/nobrainr/cli.env with NOBRAINR_URL / NOBRAINR_AGENT (only if the file does not exist)
#
# Download uses `gh release download` when gh is available, otherwise curl against the public release URL.
# The checksum from SHA256SUMS is always verified before the file is installed. SHA256SUMS comes from the same
# release, so it protects against broken/partial downloads, not against a compromised release.
set -euo pipefail

REPO="vicquick/nobrainr"
TAG=""
PREFIX=""
FROM_FILE=""
CFG_URL=""
CFG_AGENT=""

while [ $# -gt 0 ]; do
  case "$1" in
    --version) TAG="$2"; shift 2 ;;
    --prefix) PREFIX="$2"; shift 2 ;;
    --from-file) FROM_FILE="$2"; shift 2 ;;
    --url) CFG_URL="$2"; shift 2 ;;
    --agent) CFG_AGENT="$2"; shift 2 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$PREFIX" ]; then
  if [ "$(id -u)" = 0 ]; then PREFIX=/usr/local/bin; else PREFIX="$HOME/.local/bin"; fi
fi

command -v python3 >/dev/null || { echo "python3 (>= 3.10) is required" >&2; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || { echo "python3 >= 3.10 is required (found $(python3 -V 2>&1))" >&2; exit 1; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

if [ -n "$FROM_FILE" ]; then
  cp "$FROM_FILE" "$WORK/nobrainr-cli.pyz"
  SUMS="$(dirname "$FROM_FILE")/SHA256SUMS"
  [ -f "$SUMS" ] && cp "$SUMS" "$WORK/SHA256SUMS"
else
  if [ -z "$TAG" ]; then
    if command -v gh >/dev/null; then
      TAG="$(gh release list --repo "$REPO" --limit 50 --json tagName --jq '[.[].tagName | select(startswith("cli-v"))][0] // ""')"
    else
      TAG="$(curl --proto =https -fsSL "https://api.github.com/repos/$REPO/releases?per_page=50" \
        | python3 -c 'import json,sys; t=[r["tag_name"] for r in json.load(sys.stdin) if r["tag_name"].startswith("cli-v")]; print(t[0] if t else "")')"
    fi
  fi
  [ -n "$TAG" ] || { echo "no cli-v* release found in $REPO" >&2; exit 1; }
  if command -v gh >/dev/null; then
    gh release download "$TAG" --repo "$REPO" --pattern 'nobrainr-cli.pyz' --pattern 'SHA256SUMS' --dir "$WORK"
  else
    for f in nobrainr-cli.pyz SHA256SUMS; do
      curl --proto =https -fsSL -o "$WORK/$f" "https://github.com/$REPO/releases/download/$TAG/$f"
    done
  fi
fi

if [ -f "$WORK/SHA256SUMS" ]; then
  (cd "$WORK" && sha256sum -c --status --ignore-missing SHA256SUMS && grep -q " nobrainr-cli.pyz$" SHA256SUMS) || { echo "checksum mismatch — not installed" >&2; exit 1; }
  echo "checksum ok"
elif [ -z "$FROM_FILE" ]; then
  echo "SHA256SUMS missing in release $TAG — not installed" >&2; exit 1
fi

python3 "$WORK/nobrainr-cli.pyz" --version >/dev/null || { echo "downloaded file does not run" >&2; exit 1; }

mkdir -p "$PREFIX"
install -m 0755 "$WORK/nobrainr-cli.pyz" "$PREFIX/nobrainr-cli"
echo "installed $("$PREFIX/nobrainr-cli" --version) -> $PREFIX/nobrainr-cli"

CFG="${NOBRAINR_CONFIG:-$HOME/.config/nobrainr/cli.env}"
if [ -n "$CFG_URL$CFG_AGENT" ]; then
  if [ -e "$CFG" ]; then
    echo "config $CFG exists — left unchanged"
  else
    mkdir -p "$(dirname "$CFG")"
    umask 077
    {
      echo "# nobrainr-cli config (KEY=VALUE). Real environment variables win."
      [ -n "$CFG_URL" ] && echo "NOBRAINR_URL=$CFG_URL"
      [ -n "$CFG_AGENT" ] && echo "NOBRAINR_AGENT=$CFG_AGENT"
      echo "# NOBRAINR_API_KEY=   (set by hand if the server needs it)"
    } > "$CFG"
    echo "wrote $CFG"
  fi
fi

case ":$PATH:" in *":$PREFIX:"*) ;; *) echo "note: $PREFIX is not on PATH" ;; esac
