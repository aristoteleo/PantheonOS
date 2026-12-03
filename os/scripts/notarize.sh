#!/usr/bin/env bash
# Notarize with Apple's notary service so that a slow answer delays a release
# instead of failing it. `submit` uploads once and prints the submission id;
# `wait` asks about that same submission (it never uploads again) until Apple
# accepts or rejects it, or the time limit passes.
#
#   notarize.sh submit <file>              prints the submission id
#   notarize.sh wait <id> [max-minutes]    exits 0 once Accepted (default 120)
#
# Credentials: APPLE_ID, APPLE_PASSWORD and APPLE_TEAM_ID, or NOTARY_PROFILE
# (a `notarytool store-credentials` keychain profile, for running it by hand).
set -euo pipefail

case "${1:-}" in submit | wait) ;; *) sed -n '2,11p' "$0" >&2; exit 2 ;; esac

if [ -n "${NOTARY_PROFILE:-}" ]; then
  AUTH=(--keychain-profile "$NOTARY_PROFILE")
else
  AUTH=(--apple-id "${APPLE_ID:?}" --password "${APPLE_PASSWORD:?}" --team-id "${APPLE_TEAM_ID:?}")
fi

field() { python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$1" 2>/dev/null || true; }

case "${1:-}" in
submit)
  file="${2:?usage: notarize.sh submit <file>}"
  # A failed upload (network, a service hiccup) is retried; Apple refusing
  # the account (an expired agreement) fails the same way three times.
  for attempt in 1 2 3; do
    if out=$(xcrun notarytool submit "$file" "${AUTH[@]}" --no-wait --output-format json); then
      id=$(printf '%s' "$out" | field id)
      if [ -n "$id" ]; then
        echo "submitted $(basename "$file"): $id" >&2
        echo "$id"
        exit 0
      fi
    fi
    [ "$attempt" = 3 ] || { echo "submit attempt $attempt failed; retrying in 30 s" >&2; sleep 30; }
  done
  echo "could not submit $file for notarization" >&2
  exit 1
  ;;

wait)
  id="${2:?usage: notarize.sh wait <id> [max-minutes]}"
  limit="${3:-120}"
  start=$(date +%s)
  last_note=0
  while :; do
    status=$(xcrun notarytool info "$id" "${AUTH[@]}" --output-format json 2>/dev/null | field status || true)
    case "$status" in
    Accepted)
      echo "notarization $id accepted after $(( ($(date +%s) - start) / 60 )) min" >&2
      exit 0
      ;;
    Invalid | Rejected)
      echo "notarization $id: $status. Apple's log:" >&2
      xcrun notarytool log "$id" "${AUTH[@]}" >&2 || true
      exit 1
      ;;
    esac
    # Anything else is "In Progress", or the service could not be asked this
    # time; both mean ask again.
    waited=$(( $(date +%s) - start ))
    if [ "$waited" -ge $(( limit * 60 )) ]; then
      echo "notarization $id still ${status:-unknown} after $limit min; it stays queued at Apple, and \`notarize.sh wait $id\` picks it up again" >&2
      exit 1
    fi
    if [ $(( waited - last_note )) -ge 300 ]; then
      echo "notarization $id: ${status:-no answer} after $(( waited / 60 )) min" >&2
      last_note=$waited
    fi
    sleep 30
  done
  ;;
esac
