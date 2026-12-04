#!/usr/bin/env bash
# Build, check and (optionally) publish an Agent App release set for one Hub.
#
#   scripts/agent-release/release.sh VERSION ENV UI_DIR WORK_DIR [--publish]
#
# ENV is staging or prod. <ENV>.env beside this script holds the public Hub
# addresses that the Agent window and the Notebook frontend are built with,
# so a release set works against that one Hub; the other environment's Hub
# must not appear in either frontend.
#
# UI_DIR is a clean pantheon-ui checkout with its dependencies installed
# (node_modules) and no local .env files: Vite would read them into the build.
# WORK_DIR must not exist; it receives the release tree (release/), the
# published assets (up/) and the build log.
#
# --publish creates the GitHub release agent-app-v<VERSION> at this
# repository's HEAD, which must be on GitHub: a prerelease for staging, a
# release that is never marked latest for prod. The published release set is
# downloaded back and must have the built bytes.
#
# The Python running the build is $PYTHON (default: python).
set -euo pipefail

usage() { echo "usage: $0 VERSION staging|prod UI_DIR WORK_DIR [--publish]" >&2; exit 2; }
[ $# -ge 4 ] || usage
VERSION=$1 ENV=$2 UI=$3 WORK=$4 PUBLISH=${5:-}
[[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "VERSION is MAJOR.MINOR.PATCH" >&2; exit 2; }
case $ENV in staging) OTHER=prod;; prod) OTHER=staging;; *) usage;; esac
[ -z "$PUBLISH" ] || [ "$PUBLISH" = --publish ] || usage

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(git -C "$HERE" rev-parse --show-toplevel)
UI=$(cd "$UI" && pwd)
PY=${PYTHON:-python}
SLUG=${GITHUB_REPOSITORY:-aristoteleo/PantheonOS}
TAG=agent-app-v$VERSION
PLATFORM=linux-amd64
CONFIG=$HERE/$ENV.env

value() { sed -n "s/^$1=//p" "$2"; }
HUB=$(value VITE_API_BASE_URL "$CONFIG")
OTHER_HUB=$(value VITE_API_BASE_URL "$HERE/$OTHER.env")

# Inputs: committed, clean, and (to publish) the commit is on GitHub.
DIRTY=$(git -C "$ROOT" status --porcelain --untracked-files=no)
[ -z "$DIRTY" ] || { echo "runtime has uncommitted changes:"$'\n'"$DIRTY" >&2; exit 1; }
DIRTY=$(git -C "$UI" status --porcelain --untracked-files=no)
[ -z "$DIRTY" ] || { echo "ui has uncommitted changes:"$'\n'"$DIRTY" >&2; exit 1; }
LOCAL_ENV=$(git -C "$UI" ls-files --others --exclude-standard --ignored --directory | grep -E '(^|/)\.env' || true)
[ -z "$LOCAL_ENV" ] || { echo "ui has local env files Vite would read: $LOCAL_ENV" >&2; exit 1; }
[ -d "$UI/node_modules" ] || { echo "ui has no node_modules (pnpm install --frozen-lockfile)" >&2; exit 1; }
RUNTIME=$(git -C "$ROOT" rev-parse HEAD)
UI_REV=$(git -C "$UI" rev-parse HEAD)
if [ -n "$PUBLISH" ]; then
  gh api "repos/$SLUG/commits/$RUNTIME" --silent || { echo "runtime $RUNTIME is not on GitHub" >&2; exit 1; }
  if gh release view "$TAG" -R "$SLUG" >/dev/null 2>&1; then echo "$TAG already exists" >&2; exit 1; fi
fi
[ ! -e "$WORK" ] || { echo "$WORK exists" >&2; exit 1; }
mkdir -p "$WORK/in"
WORK=$(cd "$WORK" && pwd)

# The environment's public build configuration, for both frontends.
set -a; . "$CONFIG"; set +a

echo "== Notebook frontend ($ENV)"
(cd "$UI" && NOTEBOOK_APP_BUILD_DIR="$WORK/notebook-build" NOTEBOOK_APP_OUT="$WORK/in/notebook/index.js" \
  node scripts/build-notebook-app.mjs) > "$WORK/notebook.log" 2>&1 || { tail -30 "$WORK/notebook.log" >&2; exit 1; }

echo "== App transport"
(cd "$ROOT/os" && GOOS=linux GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -o "$WORK/in/transport" ./cmd/pantheon-app-transport)

echo "== Release set $VERSION"
PYTHONPATH="$ROOT/os/python:$ROOT/apps/agent:$ROOT" "$PY" -m pantheon.agent_release \
  --output "$WORK/release" --platform "$PLATFORM" --version "$VERSION" \
  --frontend-source "$UI" --frontend-env "$CONFIG" --notebook-frontend "$WORK/in/notebook" \
  --transport "$WORK/in/transport" --model-app connector --agent-source "$WORK/agent-source" \
  --assets "$WORK/up" --input-url-base "https://github.com/$SLUG/releases/download/$TAG" \
  > "$WORK/build.log" 2>&1 || { tail -30 "$WORK/build.log" >&2; exit 1; }
COPYFILE_DISABLE=1 tar --no-xattrs -czf "$WORK/up/agent-release-set-$PLATFORM.tar.gz" -C "$WORK/release" .
SHA=$( (sha256sum 2>/dev/null || shasum -a 256) < "$WORK/up/agent-release-set-$PLATFORM.tar.gz" | cut -d' ' -f1)
echo "$SHA" > "$WORK/release.sha"

echo "== Check"
"$PY" -I - "$WORK/release" "$VERSION" "$HUB" "$OTHER_HUB" <<'EOF'
import json, sys
from pathlib import Path
root, version, hub, other = Path(sys.argv[1]), *sys.argv[2:]
release_set = json.loads((root / 'release-set.json').read_text())
assert release_set['apps']['agent']['linux-amd64']['version'] == version, 'Agent version'
apps = json.loads((root / 'profile.json').read_text())['spec']['apps']
assert apps.get('desktop-state', {}).get('hosted') == 'desktop-state', 'desktop-state hosted App missing'
binding = apps['desktop'].get('bindings', {}).get('desktop_state')
assert binding and binding.get('$app') == 'desktop-state', 'Desktop desktop_state binding missing'
assert apps.get('team-chat', {}).get('hosted') == 'team-chat', 'team-chat hosted App missing'
other_host = other.split('://', 1)[1]
for frontend in ('agent/frontend', 'notebook/frontend'):
    code = ''.join(p.read_text(errors='ignore') for p in (root / frontend).rglob('*.js'))
    assert hub in code, f'{frontend} is not built for {hub}'
    assert other_host not in code, f'{frontend} names the other Hub {other_host}'
print(f'checked: Agent {version}, Apps {sorted(apps)}, frontends built for {hub}')
EOF
echo "built $TAG ($ENV) runtime ${RUNTIME:0:12} ui ${UI_REV:0:12} sha256=$SHA"

[ -n "$PUBLISH" ] || exit 0
echo "== Publish $TAG"
if [ "$ENV" = prod ]; then KIND=(--latest=false); else KIND=(--prerelease --latest=false); fi
gh release create "$TAG" -R "$SLUG" "${KIND[@]}" --target "$RUNTIME" --title "Agent App $VERSION ($ENV)" \
  --notes "Agent App release set for the $ENV Hub ($HUB). Runtime ${RUNTIME:0:12}, pantheon-ui ${UI_REV:0:12}. \
agent-release-set-$PLATFORM.tar.gz sha256 $SHA. The Agent is built from its source repository \
(docs/agent/agent-app-repository.md); agent-frontend.tar.gz and pantheon-app-transport-$PLATFORM are its pinned inputs." \
  "$WORK/up/agent-release-set-$PLATFORM.tar.gz" "$WORK/up/agent-frontend.tar.gz" "$WORK/up/pantheon-app-transport-$PLATFORM"
mkdir "$WORK/check"
gh release download "$TAG" -R "$SLUG" -p "agent-release-set-$PLATFORM.tar.gz" -D "$WORK/check"
GOT=$( (sha256sum 2>/dev/null || shasum -a 256) < "$WORK/check/agent-release-set-$PLATFORM.tar.gz" | cut -d' ' -f1)
[ "$GOT" = "$SHA" ] || { echo "published bytes differ: $GOT" >&2; exit 1; }
echo "published $TAG: https://github.com/$SLUG/releases/download/$TAG/agent-release-set-$PLATFORM.tar.gz sha256=$SHA"
