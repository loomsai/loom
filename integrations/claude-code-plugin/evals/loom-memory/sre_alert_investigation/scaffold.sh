#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# The prompt names this file by its path in the repository, and a run starts in an empty
# workspace.
model=bench/skill_eval/tasks/fixtures/sre_case_4711_model.json
mkdir -p "$(dirname "$model")"
cp "$(dirname "${BASH_SOURCE[0]}")/../../../../../$model" "$model"
