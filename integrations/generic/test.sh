#!/usr/bin/env bash
# Executable contract test for ingest.sh: argument and identity checks against
# a fake `loom` CLI, then the dry run through the real CLI of this checkout
# when a Python with its dependencies is at hand (PYTHON, default python3).
#
#   integrations/generic/test.sh

set -euo pipefail

# What `run` reads is set case by case: a value the caller's shell exports under
# one of these names must not reach a case.
unset URL KEY NS BIN EXTRA_ENV FAKE_EXIT NOKEY

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
SCRIPT="$HERE/ingest.sh"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/loom-ingest-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

TOKEN="test-token-value"
MARKER="transcript-body-marker"
failures=0
fail() {
  printf 'FAIL %s: %s\n' "$CASE" "$*"
  failures=$((failures + 1))
}
pass() { printf 'ok   %s\n' "$CASE"; }

cat >"$WORK/loom" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$@" >"$FAKE_DIR/argv"
[[ -n "${LOOM_API_KEY:-}" ]] && echo yes >"$FAKE_DIR/token_in_env"
[[ -n "${LOOM_BASE_URL:-}" ]] && echo yes >"$FAKE_DIR/url_in_env"
exit "${FAKE_EXIT:-0}"
SH
chmod +x "$WORK/loom"
mkdir -p "$WORK/home"
printf '[{"role":"user","content":"hi %s"},{"role":"assistant","content":"hello"}]' "$MARKER" >"$WORK/t.json"

# run [args...]: sets OUT, ERR, CODE. BIN, NS, KEY override the defaults; `NOKEY=`
# (set, empty) leaves LOOM_API_KEY out of the environment; URL sets LOOM_BASE_URL,
# white space kept.
run() {
  rm -rf "$WORK/fake"
  mkdir "$WORK/fake"
  set +e
  env -i PATH="$PATH" HOME="$WORK/home" FAKE_DIR="$WORK/fake" FAKE_EXIT="${FAKE_EXIT:-0}" \
    LOOM_BIN="${BIN:-$WORK/loom}" LOOM_NAMESPACE="${NS-ns1}" ${NOKEY-"LOOM_API_KEY=${KEY-$TOKEN}"} \
    ${URL+"LOOM_BASE_URL=$URL"} ${EXTRA_ENV:+$EXTRA_ENV} \
    bash "$SCRIPT" "$@" >"$WORK/out" 2>"$WORK/err"
  CODE=$?
  set -e
  OUT="$(cat "$WORK/out")"
  ERR="$(cat "$WORK/err")"
}
no_leak() {
  if [[ "$OUT$ERR" == *"$TOKEN"* || "$OUT$ERR" == *"$MARKER"* ]]; then
    fail "output leaks the token or transcript text"
  fi
}
not_called() { [[ ! -f "$WORK/fake/argv" ]] || fail "CLI was called"; }

CASE="a valid file is handed to the CLI without the token on argv"
run "$WORK/t.json"
[[ $CODE -eq 0 ]] || fail "exit $CODE"
grep -qx "$WORK/t.json" "$WORK/fake/argv" || fail "file not passed"
grep -qx "generic" "$WORK/fake/argv" || fail "default agent not passed"
grep -q -- "$TOKEN" "$WORK/fake/argv" && fail "token on argv"
[[ -f "$WORK/fake/token_in_env" ]] || fail "token not in the CLI's environment"
pass

CASE="--thread-id is passed through"
run --thread-id aider-42 "$WORK/t.json"
grep -qx "aider-42" "$WORK/fake/argv" || fail "thread id not passed"
pass

CASE="an unsafe --thread-id is refused"
run --thread-id 'a b' "$WORK/t.json"
[[ $CODE -eq 2 ]] || fail "exit $CODE, want 2"
not_called
pass

CASE="no argument is a usage error"
run
[[ $CODE -eq 2 ]] || fail "exit $CODE, want 2"
pass

CASE="missing namespace is refused before sending"
NS="" run "$WORK/t.json"
[[ $CODE -eq 2 ]] || fail "exit $CODE, want 2"
not_called
pass

CASE="a run with no token in the environment or the home is handed to the CLI"
KEY="" run "$WORK/t.json"
[[ $CODE -eq 0 ]] || fail "exit $CODE"
grep -qx "$WORK/t.json" "$WORK/fake/argv" 2>/dev/null || fail "CLI was not called"
pass

CASE="the CLI's refusal of a run without a token is the script's exit"
FAKE_EXIT=2 KEY="" run "$WORK/t.json"
[[ $CODE -eq 2 ]] || fail "exit $CODE, want 2"
[[ -f "$WORK/fake/argv" ]] || fail "CLI was not called"
pass

CASE="a missing file is refused"
run "$WORK/nope.json"
[[ $CODE -eq 3 ]] || fail "exit $CODE, want 3"
not_called
pass

CASE="an unsupported format is refused"
printf 'x' >"$WORK/t.txt"
run "$WORK/t.txt"
[[ $CODE -eq 4 ]] || fail "exit $CODE, want 4"
not_called
pass

CASE="a file over the size limit is refused"
EXTRA_ENV="LOOM_INGEST_MAX_BYTES=10" run "$WORK/t.json"
[[ $CODE -eq 4 ]] || fail "exit $CODE, want 4"
not_called
pass

CASE="the CLI's exit code is the script's"
FAKE_EXIT=6 run "$WORK/t.json"
[[ $CODE -eq 6 ]] || fail "exit $CODE, want 6"
pass

CHOSEN="chosen by loom ingest-transcript"

CASE="a dry run names the variable that gives the server and the one that gives the token"
URL="https://loom.example.test" run --dry-run "$WORK/t.json"
[[ $CODE -eq 0 ]] || fail "exit $CODE"
grep -qx 'server:    https://loom.example.test (LOOM_BASE_URL)' "$WORK/out" || fail "server line: $OUT"
grep -qx 'token:     LOOM_API_KEY' "$WORK/out" || fail "token line: $OUT"
no_leak
pass

CASE="a dry run with neither variable names no server and no token file"
mkdir -p "$WORK/home/.loom"
printf '%s' "$TOKEN" >"$WORK/home/.loom/token"
KEY="" run --dry-run "$WORK/t.json"
[[ $CODE -eq 0 ]] || fail "exit $CODE"
[[ "$OUT" != *localhost* && "$OUT" != *.loom/token* ]] || fail "names a source the script does not hand over: $OUT"
grep -qx "server:    $CHOSEN" "$WORK/out" || fail "server line: $OUT"
grep -qx "token:     $CHOSEN" "$WORK/out" || fail "token line: $OUT"
no_leak
rm -f "$WORK/home/.loom/token"
pass

CASE="a dry run does not check that a token exists"
KEY="" run --dry-run "$WORK/t.json"
[[ $CODE -eq 0 ]] || fail "exit $CODE"
grep -qx -- "--dry-run" "$WORK/fake/argv" 2>/dev/null || fail "CLI's dry run was not called"
pass

CASE="a dry run names LOOM_BASE_URL in place of an address that holds @, ? or #"
for url in "https://someone:$TOKEN@loom.example.test" "https://loom.example.test?key=$TOKEN" "https://loom.example.test#$TOKEN"; do
  URL="$url" run --dry-run "$WORK/t.json"
  [[ $CODE -eq 0 ]] || fail "exit $CODE"
  [[ "$OUT" == *"server:    LOOM_BASE_URL ("* ]] || fail "variable not named: $OUT"
  [[ "$OUT" != *example.test* ]] || fail "address shown: $OUT"
  no_leak
done
pass

CASE="a dry run with LOOM_API_KEY unset says the command chooses the token"
NOKEY= run --dry-run "$WORK/t.json"
[[ $CODE -eq 0 ]] || fail "exit $CODE: $ERR"
grep -qx "token:     $CHOSEN" "$WORK/out" || fail "token line: $OUT"
pass

CASE="a dry run does not name a LOOM_API_KEY of a space, a tab and a line feed"
KEY=$' \t\n' run --dry-run "$WORK/t.json"
[[ -f "$WORK/fake/token_in_env" ]] || fail "the white space did not reach the CLI's environment"
grep -qx "token:     $CHOSEN" "$WORK/out" || fail "token line: $OUT"
pass

CASE="a dry run does not name a LOOM_BASE_URL of white space"
URL="  " run --dry-run "$WORK/t.json"
[[ -f "$WORK/fake/url_in_env" ]] || fail "the white space did not reach the CLI's environment"
grep -qx "server:    $CHOSEN" "$WORK/out" || fail "server line: $OUT"
pass

PYTHON="${PYTHON:-python3}"
if (cd "$REPO" && "$PYTHON" -c 'import server.cli' 2>/dev/null); then
  printf '#!/usr/bin/env bash\ncd %q && exec %q -m server.cli "$@"\n' "$REPO" "$PYTHON" >"$WORK/real-loom"
  chmod +x "$WORK/real-loom"

  CASE="dry run through the real CLI prints the count and no transcript text"
  BIN="$WORK/real-loom" run --dry-run "$WORK/t.json"
  [[ $CODE -eq 0 ]] || fail "exit $CODE: $ERR"
  [[ "$OUT" == *"would ingest 2 turns"* ]] || fail "no summary: $OUT"
  no_leak
  pass

  CASE="dry run through the real CLI names a malformed item without its text"
  printf '[{"role":"user","content":"%s"},{"role":"user"}]' "$MARKER" >"$WORK/bad.json"
  BIN="$WORK/real-loom" run --dry-run "$WORK/bad.json"
  [[ $CODE -eq 4 ]] || fail "exit $CODE, want 4"
  [[ "$ERR" == *"item 1 missing role/content"* ]] || fail "no item diagnostic: $ERR"
  no_leak
  pass
else
  echo "skip real-CLI dry run: $PYTHON cannot import server.cli (set PYTHON to a Loom virtualenv's python)"
fi

if [[ $failures -ne 0 ]]; then
  printf '%d failure(s)\n' "$failures"
  exit 1
fi
echo "all generic ingest checks passed"
