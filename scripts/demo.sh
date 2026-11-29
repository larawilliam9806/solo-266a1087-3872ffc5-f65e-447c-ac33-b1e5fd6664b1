#!/usr/bin/env bash
# End-to-end demo of the merge queue against a running service.
#
#   docker compose up -d --build
#   ./scripts/demo.sh
#
# Set BASE to override the service URL (default http://localhost:8000).
# Set REPO_PATH to run git commands against a local repo instead of
# `docker compose exec merge-queue git -C /repo`.
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"

if [[ -n "${REPO_PATH:-}" ]]; then
  git_repo() { git -C "$REPO_PATH" "$@"; }
else
  git_repo() { docker compose exec -T merge-queue git -C /repo "$@"; }
fi

json_get() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

step "service info"
curl -s "$BASE/" | python3 -m json.tool

step "developer branches in the repo"
git_repo for-each-ref --format='%(refname:short) %(objectname:short)' refs/heads/

SHA_MUL=$(git_repo rev-parse feature/multiply)
SHA_GREET=$(git_repo rev-parse feature/greet)

step "submit feature/multiply ($SHA_MUL)"
ITEM1=$(curl -s -X POST "$BASE/queue" -H 'content-type: application/json' -d "{\"sha\": \"$SHA_MUL\"}")
echo "$ITEM1" | python3 -m json.tool
ID1=$(echo "$ITEM1" | json_get "['id']")
CAND1=$(echo "$ITEM1" | json_get "['candidate']")

step "submit feature/greet ($SHA_GREET)"
ITEM2=$(curl -s -X POST "$BASE/queue" -H 'content-type: application/json' -d "{\"sha\": \"$SHA_GREET\"}")
echo "$ITEM2" | python3 -m json.tool
ID2=$(echo "$ITEM2" | json_get "['id']")
CAND2=$(echo "$ITEM2" | json_get "['candidate']")

step "CI polls pending jobs (both are testable right now)"
curl -s "$BASE/ci/jobs" | python3 -m json.tool

step "offline CI worker downloads a candidate bundle"
BASE_SHA=$(git_repo rev-parse main)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
# a worker repo holding only the baseline and its full history
if [[ -n "${REPO_PATH:-}" ]]; then
  git clone -q --no-local "$REPO_PATH" "$WORK/worker"
else
  docker compose cp merge-queue:/repo "$WORK/repo-src" >/dev/null
  git clone -q --no-local "$WORK/repo-src" "$WORK/worker"
fi
curl -s -X POST "$BASE/ci/bundle" -H 'content-type: application/json' \
  -d "{\"baseline\": \"$BASE_SHA\", \"items\": [{\"id\": $ID1, \"candidate\": \"$CAND1\"}, {\"id\": $ID2, \"candidate\": \"$CAND2\"}]}" \
  -o "$WORK/candidates.bundle"
git -C "$WORK/worker" bundle verify "$WORK/candidates.bundle"
git -C "$WORK/worker" fetch -q "$WORK/candidates.bundle" 'refs/merge-queue/*:refs/merge-queue/*'
git -C "$WORK/worker" for-each-ref --format='%(refname) -> %(objectname:short)' refs/merge-queue/

step "CI reports success for the LATER item first -> nothing merges yet"
curl -s -X POST "$BASE/ci/report" -H 'content-type: application/json' \
  -d "{\"item_id\": $ID2, \"candidate\": \"$CAND2\", \"success\": true}" | python3 -m json.tool

step "CI reports success for the head -> both promote (baseline unchanged)"
curl -s -X POST "$BASE/ci/report" -H 'content-type: application/json' \
  -d "{\"item_id\": $ID1, \"candidate\": \"$CAND1\", \"success\": true}" | python3 -m json.tool

step "main after promotion"
git_repo log --oneline --graph main | head -6

step "final queue state"
curl -s "$BASE/queue" | python3 -m json.tool
