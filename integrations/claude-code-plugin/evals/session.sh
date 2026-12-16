#!/usr/bin/env bash
# Sourced by each case's scaffold script. A run executes that script in the run's empty
# workspace, with HOME set to the run's temporary home, before the session starts.
set -euo pipefail

# The plugin's hooks run in the session. A case can pass it only EVAL_* variables, which
# the hooks do not read, so they send to their default address. A test names another in
# SCAFFOLD_SERVER_ADDRESS.
address="${SCAFFOLD_SERVER_ADDRESS:-localhost:7777}"
if (exec 3<>"/dev/tcp/${address%:*}/${address##*:}") 2>/dev/null; then
  echo "Something accepts connections at $address, where the plugin's hooks send a session." >&2
  echo "A case's session reaches no server: stop it, then run again." >&2
  exit 1
fi

# With a saved token the session-start hook attempts no sign-up and prints no notice.
# The token is a placeholder: no server is there to read it. A file that holds anything
# else is a credential someone saved, in a home that is not a run's, and it is kept. So is
# a token file: the plugin reads the token written here before the one in that file.
config="$HOME/.loom/config.json"
token_file="$HOME/.loom/token"
placeholder='{"token": "placeholder"}'
saved=""
if [[ -e "$config" && "$(<"$config")" != "$placeholder" ]]; then
  saved="$config holds something other than this script's placeholder, so it is kept."
elif [[ -e "$token_file" ]]; then
  saved="$token_file is a saved token, read after a token in $config, so none is written there."
fi
if [[ -n "$saved" ]]; then
  echo "$saved" >&2
  echo "A run executes this script in a temporary home: pass --scaffold to the eval command." >&2
  exit 1
fi
mkdir -p "$HOME/.loom"
printf '%s\n' "$placeholder" >"$config"
