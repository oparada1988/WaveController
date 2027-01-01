#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Load from local untracked .env if present
if [ -f "${REPO_DIR}/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "${REPO_DIR}/.env"
    set +a
fi

TAG_ARG=""
SPECIAL_NOTE=""
ACTOR="${RELEASE_AUTHOR:-oparada1988}"
REPO="${GITHUB_REPOSITORY:-oparada1988/WaveController}"
DRY_RUN=false

while [ "$#" -gt 0 ]; do
    case "$1" in
        --note)
            SPECIAL_NOTE="${2:-}"
            shift 2
            ;;
        --author)
            ACTOR="${2:-$ACTOR}"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        -h|--help)
            echo "Usage: $0 [vX.Y.Z.W] [--note \"Special note\"] [--author user] [--dry-run]"
            exit 0
            ;;
        *)
            if [ -z "$TAG_ARG" ]; then
                TAG_ARG="$1"
            elif [ -z "$SPECIAL_NOTE" ]; then
                SPECIAL_NOTE="$1"
            fi
            shift
            ;;
    esac
done

WEBHOOK_URL="${DISCORD_WEBHOOK_URL:-}"
if [ "$DRY_RUN" = false ] && [ -z "$WEBHOOK_URL" ]; then
    echo "✖ Error: DISCORD_WEBHOOK_URL is not configured." >&2
    echo "Please define DISCORD_WEBHOOK_URL in ${REPO_DIR}/.env or export it in your shell." >&2
    exit 1
fi

if [ -n "$TAG_ARG" ]; then
    RELEASE_TAG="$TAG_ARG"
else
    VER=$(tr -d '[:space:]' < "${REPO_DIR}/version")
    RELEASE_TAG="v${VER#v}"
fi

RELEASE_TAG="v${RELEASE_TAG#v}"
VERSION="${RELEASE_TAG#v}"
RELEASE_NAME="WaveController ${RELEASE_TAG}"
TAG_URL="https://github.com/${REPO}/releases/tag/${RELEASE_TAG}"
CHANGELOG_URL="https://github.com/${REPO}/blob/main/CHANGELOG.md"
ISSUES_URL="https://github.com/${REPO}/issues"
ICON_URL="https://raw.githubusercontent.com/${REPO}/main/assets/icons/WaveController.png"

TYPE_LABEL=$(python3 - "$VERSION" <<'PY'
import sys

ver = sys.argv[1].strip().lstrip("v")
parts = [int(p) if p.isdigit() else 0 for p in ver.split(".")]
public = parts[0] if len(parts) > 0 else 0
beta = parts[1] if len(parts) > 1 else 0
alpha = parts[2] if len(parts) > 2 else 0
pre = parts[3] if len(parts) > 3 else 0

if public >= 1:
    print("Stable Release")
else:
    labels = []
    if beta > 0:
        labels.append(f"Beta {beta}")
    if alpha > 0:
        labels.append(f"Alpha {alpha}")
    if pre > 0:
        labels.append(f"Pre-Alpha {pre}")
    print(" · ".join(labels) if labels else "Pre-Release")
PY
)

RELEASE_BODY=$(python3 - "$VERSION" "${REPO_DIR}/CHANGELOG.md" <<'PY'
import re, sys

version = sys.argv[1].strip()
changelog_path = sys.argv[2]
body = ""
try:
    text = open(changelog_path, encoding="utf-8").read()
    pattern = re.compile(
        r"^##\s+\[?v?" + re.escape(version) + r"\]?\b[^\n]*\n(.*?)(?=^##\s+|\Z)",
        re.M | re.S,
    )
    m = pattern.search(text)
    if m:
        body = m.group(1).strip()
except FileNotFoundError:
    pass

if not body:
    body = "• Bug fixes, UI improvements, and performance optimizations.\n• See full commit details on GitHub."

max_len = 3400
if len(body) > max_len:
    cut = body[:max_len].rsplit("\n", 1)[0].rstrip()
    body = (cut or body[:max_len]) + "\n… *(see full changelog on GitHub)*"

print(body)
PY
)

PAYLOAD=$(jq -n \
  --arg tag "$RELEASE_TAG" \
  --arg name "$RELEASE_NAME" \
  --arg url "$TAG_URL" \
  --arg changelog_url "$CHANGELOG_URL" \
  --arg issues_url "$ISSUES_URL" \
  --arg icon_url "$ICON_URL" \
  --arg changes "$RELEASE_BODY" \
  --arg note "$SPECIAL_NOTE" \
  --arg author "$ACTOR" \
  --arg rtype "$TYPE_LABEL" \
  '{
    username: "WaveController Releases",
    avatar_url: $icon_url,
    embeds: [
      {
        title: ("🚀 " + $name),
        url: $url,
        description: ("An official update for **WaveController** is now available!\n\n### 📝 What'\''s Changed\n" + $changes),
        color: 8141549,
        fields: (
          (if ($note | length) > 0 then [{
            name: "💜 Special Note",
            value: $note,
            inline: false
          }] else [] end)
          + [
            {
              name: "📦 Version",
              value: ("`" + $tag + "`"),
              inline: true
            },
            {
              name: "🏷️ Channel",
              value: $rtype,
              inline: true
            },
            {
              name: "👤 Released By",
              value: ("@" + $author),
              inline: true
            },
            {
              name: "⚡ How to Upgrade",
              value: "Open **WaveController → Settings → Software Updates → Check for Updates**, or run:\n```bash\ncd ~/WaveController && ./install.sh --upgrade\n```",
              inline: false
            },
            {
              name: "🔗 Useful Links",
              value: ("[Release Page & Assets](" + $url + ") • [Full Changelog](" + $changelog_url + ") • [Report an Issue](" + $issues_url + ")"),
              inline: false
            }
          ]
        ),
        thumbnail: {
          url: $icon_url
        },
        footer: {
          text: "WaveController • Linux Multi-Track Audio Engine & Hardware Manager",
          icon_url: $icon_url
        },
        timestamp: (now | todate)
      }
    ]
  }')

if [ "$DRY_RUN" = true ]; then
    printf '%s\n' "$PAYLOAD"
    exit 0
fi

echo "Broadcasting release announcement for ${RELEASE_TAG} to Discord..."
curl --fail-with-body -sS -X POST -H "Content-Type: application/json" -d "$PAYLOAD" "$WEBHOOK_URL"
echo "✔ Posted Discord release announcement for ${RELEASE_TAG}!"
