#!/usr/bin/env bash
# Runs every test in this repo. E6 runs on its own; E1 and D2 run inside a fresh
# clone of ABCA at the pinned commit, with ABCA's own tooling.
# Needs: git, Node 22 or 24 (with corepack), Python 3.11+, uv.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
WORK="$ROOT/.work"
ABCA_URL=https://github.com/aws-samples/sample-autonomous-cloud-coding-agents.git
ABCA_SHA=681770d5
step() { printf '\n=== %s\n' "$*"; }

step "E6: billing-MCP (standalone)"
python3 -m venv "$WORK/e6-venv"
"$WORK/e6-venv/bin/pip" install -q --disable-pip-version-check -r "$ROOT/e6/requirements.txt"
(cd "$ROOT/e6" && "$WORK/e6-venv/bin/python" -m pytest -q -p no:cacheprovider)

step "J2: the AI's insecure tool vs E6 (standalone)"
(cd "$ROOT/j2" && "$WORK/e6-venv/bin/python" -m pytest -q -p no:cacheprovider)

step "Fetch ABCA @ $ABCA_SHA"
if [ ! -d "$WORK/abca/.git" ]; then git clone -q "$ABCA_URL" "$WORK/abca"; fi
git -C "$WORK/abca" checkout -q -f "$ABCA_SHA" && git -C "$WORK/abca" clean -qfdx -e node_modules

step "E1 and J1, inside ABCA's cdk package"
cp "$ROOT/e1/create-orchestration.ts" "$WORK/abca/cdk/src/handlers/"
cp "$ROOT/e1/create-orchestration.test.ts" "$WORK/abca/cdk/test/handlers/"
cp "$ROOT/j1/j1-dependency.test.ts" "$WORK/abca/cdk/test/handlers/shared/"
# Only the cdk and cli workspaces are needed; skip docs and web.
(cd "$WORK/abca" && node -e "const f='package.json',p=require('./'+f);p.workspaces=['cdk','cli'];require('fs').writeFileSync(f,JSON.stringify(p,null,2))" \
  && corepack yarn@1.22.22 install --silent --ignore-scripts >/dev/null 2>&1 \
  || { echo 'yarn install failed: run it in .work/abca to see why'; exit 1; })
(cd "$WORK/abca/cdk" && npx tsc --noEmit -p tsconfig.typecheck.json && echo "type-check: ok" \
  && npx eslint src/handlers/create-orchestration.ts test/handlers/create-orchestration.test.ts test/handlers/shared/j1-dependency.test.ts && echo "eslint: ok" \
  && npx jest test/handlers/create-orchestration.test.ts test/handlers/shared/j1-dependency.test.ts test/handlers/linear-webhook-processor-orchestration.test.ts --coverage=false --silent 2>&1 \
     | { grep -v '^{"level"' || true; })  # ABCA's tests log JSON to stdout; show only results
git -C "$WORK/abca" checkout -q -- package.json

step "D2: draft PR on a red build, ABCA agent tests"
git -C "$WORK/abca" apply "$ROOT/d2/abca-draft-on-red-build.patch"
(cd "$WORK/abca/agent" && uv run --quiet pytest tests/test_post_hooks.py -q -p no:cacheprovider)

step "D2: lint the workflow"
if command -v actionlint >/dev/null; then actionlint "$ROOT/d2/pr-checks.yml" && echo "actionlint: ok"; else echo "actionlint not installed; skipped"; fi

step "All checks passed"
