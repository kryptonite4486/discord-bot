#!/bin/bash
# Build -> test -> promote. See docs/testing-bot.md.
#
#   scripts/release.sh test [--take-over]     run this branch on the testing bot
#   scripts/release.sh status | logs | stop   the testing bot
#   scripts/release.sh pass "what was tested" record that the running commit passed
#   scripts/release.sh promote [--untested "reason"]
#                                             merge to master, deploy, push
set -euo pipefail

HERE=$(git rev-parse --show-toplevel)
COMMON=$(cd "$(git rev-parse --git-common-dir)" && pwd -P)
MAIN=$(dirname "$COMMON")            # production's checkout
ENV_TESTING="$MAIN/.env.testing"
ENV_PROD="$MAIN/.env"
PASSED="$COMMON/testbot-passed"      # one line per pass: tree commit branch date note
TESTBOT=lastz-assistant-testing
PRODBOT=lastz-assistant
WAIT_SECONDS=${RELEASE_WAIT_SECONDS:-240}
WAIT_STEP=${RELEASE_WAIT_STEP:-3}

die() { echo "error: $*" >&2; exit 1; }
setting() { grep -E "^$2=" "$1" 2>/dev/null | tail -1 | cut -d= -f2- || true; }
label() { docker inspect -f "{{index .Config.Labels \"$1\"}}" "$TESTBOT" 2>/dev/null || true; }
running() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || true)" = true ]; }

require_clean() {
  [ -z "$(git -C "$1" status --porcelain)" ] || die "uncommitted changes in $1; commit them first"
}

require_branch() {
  BRANCH=$(git symbolic-ref --quiet --short HEAD) || die "not on a branch"
  [ "$BRANCH" != master ] || die "you're on master; run this from a feature branch's worktree"
}

require_master_merged() {
  git fetch --quiet origin master || die "couldn't fetch origin/master"
  for ref in refs/heads/master refs/remotes/origin/master; do
    git merge-base --is-ancestor "$ref" HEAD ||
      die "this branch is missing commits from ${ref#refs/*/}; merge that in, then test again"
  done
}

wait_healthy() {
  local waited=0 state
  while [ "$waited" -lt "$WAIT_SECONDS" ]; do
    running "$1" || { echo "$1 stopped" >&2; return 1; }
    state=$(docker inspect -f '{{.State.Health.Status}}' "$1" 2>/dev/null || true)
    [ "$state" != healthy ] || return 0
    sleep "$WAIT_STEP"; waited=$((waited + WAIT_STEP))
  done
  echo "$1 wasn't healthy after ${WAIT_SECONDS}s" >&2
  return 1
}

check_env_testing() {
  local key a b
  [ -f "$ENV_TESTING" ] || die "$ENV_TESTING is missing; see docs/testing-bot.md"
  [ "$(setting "$ENV_TESTING" BOT_INSTANCE)" = testing ] || die ".env.testing needs BOT_INSTANCE=testing"
  for key in DISCORD_TOKEN DEV_GUILD_ID BOT_DATA_DIR BOT_BACKUP_DIR; do
    [ -n "$(setting "$ENV_TESTING" $key)" ] || die ".env.testing has no $key"
  done
  for key in DISCORD_TOKEN BOT_DATA_DIR BOT_BACKUP_DIR; do
    a=$(setting "$ENV_TESTING" $key); b=$(setting "$ENV_PROD" $key)
    [ "$a" != "$b" ] || die ".env.testing uses production's $key"
  done
  [ -n "$(setting "$ENV_TESTING" OCR_VISION_API_KEY)" ] ||
    echo "warning: .env.testing has no OCR_VISION_API_KEY; screenshot uploads may fail" >&2
}

cmd_test() {
  local take_over=no other
  case "${1:-}" in
    --take-over) take_over=yes ;;
    "") ;;
    *) die "unknown option $1" ;;
  esac
  require_branch
  require_clean "$HERE"
  require_master_merged
  check_env_testing
  other=$(label lastz.branch)
  if running "$TESTBOT" && [ "$other" != "$BRANCH" ] && [ "$take_over" = no ]; then
    die "the testing bot is running '$other'. Stop it (release.sh stop) or pass --take-over if that test is finished"
  fi
  mkdir -p "$(setting "$ENV_TESTING" BOT_DATA_DIR)" "$(setting "$ENV_TESTING" BOT_BACKUP_DIR)"
  export TESTBOT_ENV_FILE="$ENV_TESTING" TESTBOT_BRANCH="$BRANCH"
  TESTBOT_COMMIT=$(git rev-parse HEAD); TESTBOT_TREE=$(git rev-parse 'HEAD^{tree}')
  export TESTBOT_COMMIT TESTBOT_TREE
  docker compose -p lastz-testing --project-directory "$HERE" --env-file "$ENV_TESTING" \
    -f "$HERE/docker-compose.yml" -f "$HERE/docker-compose.testing.yml" up -d --build --force-recreate
  wait_healthy "$TESTBOT" || die "the testing bot didn't start properly; see: scripts/release.sh logs"
  echo "Testing bot is running $BRANCH ($(git rev-parse --short HEAD))."
}

cmd_status() {
  docker inspect "$TESTBOT" >/dev/null 2>&1 || { echo "The testing bot isn't running."; return; }
  echo "$(docker inspect -f '{{.State.Status}}' "$TESTBOT"): $(label lastz.branch) @ $(label lastz.commit | cut -c1-9)"
}

cmd_stop() {
  docker rm -f "$TESTBOT" >/dev/null 2>&1 || true
  echo "Testing bot stopped (its data is kept)."
}

cmd_pass() {
  [ -n "${1:-}" ] || die 'say what was tested: release.sh pass "private report, share button"'
  require_branch
  running "$TESTBOT" || die "the testing bot isn't running"
  [ "$(label lastz.commit)" = "$(git rev-parse HEAD)" ] ||
    die "the testing bot is running $(label lastz.branch) @ $(label lastz.commit | cut -c1-9), not this commit"
  printf '%s\t%s\t%s\t%s\t%s\n' "$(label lastz.tree)" "$(label lastz.commit)" "$BRANCH" \
    "$(date -u +%Y-%m-%dT%H:%MZ)" "$(printf '%s' "$1" | tr '\t\n' '  ')" >> "$PASSED"
  echo "Recorded: $BRANCH passed on the testing bot."
}

# Changes under these paths don't reach the running bot.
runtime_changes() {
  git diff --name-only --no-renames master HEAD |
    grep -vE '^(assets|docs|site|tests|samples|scripts|\.claude)/|^[^/]*\.md$|^\.gitignore$|^\.env[^/]*example$|^docker-compose\.testing\.yml$' || true
}

cmd_promote() {
  local untested="" tree before changed note
  case "${1:-}" in
    --untested) untested=${2:-}; [ -n "$untested" ] || die "--untested needs a reason" ;;
    "") ;;
    *) die "unknown option $1" ;;
  esac
  require_branch
  mkdir "$COMMON/promote.lock" 2>/dev/null ||
    die "another promote is running (if not: rmdir '$COMMON/promote.lock')"
  trap 'rmdir "$COMMON/promote.lock"' EXIT
  require_clean "$HERE"
  require_clean "$MAIN"
  [ "$(git -C "$MAIN" symbolic-ref --quiet --short HEAD)" = master ] || die "$MAIN isn't on master"
  require_master_merged

  # master is already merged in, so this tree is exactly what master becomes.
  tree=$(git rev-parse 'HEAD^{tree}')
  before=$(git rev-parse master)
  [ "$before" != "$(git rev-parse HEAD)" ] || die "nothing to promote"
  changed=$(runtime_changes)
  if [ -z "$changed" ]; then
    note="no bot changes, testing bot not needed"
  elif grep -q "^$tree	" "$PASSED" 2>/dev/null; then
    note="passed on the testing bot: $(grep "^$tree	" "$PASSED" | tail -1 | cut -f5)"
  elif [ -n "$untested" ]; then
    note="NOT tested on the testing bot: $untested"
  else
    die "this exact version hasn't passed on the testing bot (release.sh test, then pass)"
  fi
  echo "$note"

  echo "Running the test suite..."
  RUN_VISION_TESTS=0 "${PYTHON:-$MAIN/.venv/bin/python}" -m unittest discover -s tests ||
    die "tests failed; nothing was merged"

  git -C "$MAIN" merge --no-ff -m "Merge $BRANCH" -m "$note" "$BRANCH"
  [ "$(git -C "$MAIN" rev-parse 'HEAD^{tree}')" = "$tree" ] ||
    die "master moved during the promote, so it isn't the tested version. Not deployed or pushed"

  if [ -n "$changed" ]; then
    # From the main checkout, with production's own project name and .env.
    if ! (cd "$MAIN" && docker compose up -d --build --force-recreate) || ! wait_healthy "$PRODBOT"; then
      echo "Production isn't healthy. master is merged locally but not pushed." >&2
      echo "Logs:      cd '$MAIN' && docker compose logs --since 10m" >&2
      echo "Roll back: cd '$MAIN' && git revert -m 1 --no-edit HEAD && docker compose up -d --build --force-recreate" >&2
      exit 1
    fi
    echo "Production is healthy."
  fi
  git -C "$MAIN" push origin master
  echo "Promoted $BRANCH (previous master: $(git rev-parse --short "$before"))."
}

cmd=${1:-}; [ $# -eq 0 ] || shift
case "$cmd" in
  test) cmd_test "$@" ;;
  status) cmd_status ;;
  logs) docker logs --tail 200 "$@" "$TESTBOT" ;;
  stop) cmd_stop ;;
  pass) cmd_pass "$@" ;;
  promote) cmd_promote "$@" ;;
  *) sed -n '2,9s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac
