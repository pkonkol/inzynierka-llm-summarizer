# Single source of truth for every check in this repo. CI runs these exact recipes and
# contains no tool commands of its own, so local and CI cannot drift apart.
#
# Setup:  brew install just uv
# Usage:  just            (list recipes)
#         just lint       (fast checks, no containers)
#         just fix        (auto-fix what can be auto-fixed)
#         just ci         (everything, including the container scanners)

# Pinned so a local run and a CI run use the same binary.
ruff := "ruff@0.16.2"
pyrefly := "pyrefly@1.2.0"
complexipy := "complexipy@8.3.0"

# Container images, not installed binaries — the only way CI and this laptop are
# guaranteed to run the same version.
gitleaks := "zricethezav/gitleaks:v8.30.1"
hadolint := "hadolint/hadolint:v2.15.1-alpine"
trivy := "aquasec/trivy:0.73.0"
actionlint := "rhysd/actionlint:1.7.7"
zizmor := "ghcr.io/zizmorcore/zizmor:1.29.0"

# At or above this level fails a scan; below it is reported only (see report-* recipes).
gate := "HIGH,CRITICAL"

root := justfile_directory()

# List available recipes
default:
    @just --list --unsorted

# core.hooksPath is per-clone config, so it cannot be committed with the hook itself.

# One-time setup after a fresh clone: activate the repo's git hooks
[group('meta')]
setup-hooks:
    git config core.hooksPath .githooks
    @echo "pre-commit hook active: gitleaks on staged changes"

# Everything CI runs. Keep this as the single entry point.
[group('meta')]
ci: lint security

# Fast inner loop: no containers, no network. Run this constantly.
[group('meta')]
lint: lint-backend typecheck-backend complexity-backend lint-frontend lint-extension lint-e2e test-backend check-openapi check-generated-types

# Container-based scanners. Slower, needs Docker running.
[group('meta')]
security: scan-secrets scan-dockerfile scan-infra scan-deps audit-frontend audit-e2e lint-workflows

# Auto-fix formatting and the mechanical lint findings
[group('meta')]
fix: fix-frontend
    uvx {{ruff}} check --fix backend/
    uvx {{ruff}} format backend/
    cd frontend && npx biome check --write ../e2e/tests ../e2e/playwright.config.ts

# Backend: ruff lint + format check
[group('backend')]
lint-backend:
    uvx {{ruff}} check backend/
    uvx {{ruff}} format --check backend/

# Backend: cognitive complexity per function. Above 15 is listed for review without failing; above 25 fails.
[group('backend')]
complexity-backend:
    -uvx {{complexipy}} backend/app --max-complexity-allowed 15 --failed --plain
    uvx {{complexipy}} backend/app --max-complexity-allowed 25 --failed --quiet

# Backend: type check
[group('backend')]
[working-directory('backend')]
typecheck-backend:
    uvx {{pyrefly}} check

# Backend: uvicorn with reload, stamped with the working tree's commit
[group('dev')]
[working-directory('backend')]
dev-backend:
    # --reload-include: the default excludes cover every dotfile, so .env edits would need a manual restart.
    GIT_SHA=$(git rev-parse --short HEAD) uv run uvicorn app.main:app --reload --reload-include .env --port 8000

# Frontend: vite dev server (vite.config.ts stamps the commit itself)
[group('dev')]
[working-directory('frontend')]
dev-frontend:
    npm run dev

# Local MongoDB (infra/docker-compose.yml) in the background
[group('dev')]
db-up:
    docker compose -f infra/docker-compose.yml up -d

# Stop the local MongoDB container
[group('dev')]
db-down:
    docker compose -f infra/docker-compose.yml down

# Both dev servers in one terminal; Ctrl+C stops both
[group('dev')]
dev:
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'kill 0' EXIT

    just dev-backend &
    just dev-frontend &
    wait

# Backend: does the app still import and wire up its routes?
[group('backend')]
[working-directory('backend')]
smoke-backend:
    uv run python -c "from app.main import app; print(f'OK — {len(app.routes)} routes')"

# Backend: regenerate the OpenAPI schema FastAPI derives from the route signatures
[group('backend')]
[working-directory('backend')]
export-openapi:
    uv run python -c "import json; from app.main import app; print(json.dumps(app.openapi(), indent=2))" > openapi.json

# Backend: fail if the committed schema no longer matches the routes, so an API change shows up in review
[group('backend')]
[working-directory('backend')]
check-openapi:
    uv run python -c "import json; from app.main import app; print(json.dumps(app.openapi(), indent=2))" | diff -u openapi.json - || (echo "openapi.json is stale — run: just export-openapi" && exit 1)

# Frontend: fail if the generated TS types no longer match openapi.json, so a schema change shows up in review
[group('frontend')]
[working-directory('frontend')]
check-generated-types:
    npm run -s print-types 2>/dev/null | diff -u src/types/api.generated.ts - || (echo "api.generated.ts is stale — run: npm run generate-types" && exit 1)

# Backend: re-resolve uv.lock after a pyproject.toml edit; --upgrade or --upgrade-package <name> moves pins
[group('backend')]
[working-directory('backend')]
deps-lock *args:
    uv lock {{args}}

# `--locked` fails on a uv.lock that no longer matches pyproject.toml instead of rewriting it.

# Backend: create or update backend/.venv from uv.lock
[group('backend')]
[working-directory('backend')]
deps-sync:
    uv sync --locked

# Backend: pytest
[group('backend')]
[working-directory('backend')]
test-backend:
    uv run pytest -q

# Calibration: export the PSC evaluation sets from prod into the gitignored data/psc/ (its source texts stay out of the public repo)
[group('calibration')]
calibration-psc +names="psc-abstract-a-20 psc-extract-k-5":
    #!/usr/bin/env bash
    set -euo pipefail
    api=$(sed -n 's/^VITE_API_URL=//p' frontend/.env.production)
    mkdir -p data/psc
    for name in {{names}}; do
        set_id=$(curl -fsS "$api/api/v1/research/evaluation-sets" | jq -r --arg name "$name" '[.[] | select(.name == $name)] | if length == 1 then .[0].evaluation_set_id else error("expected one set named \($name)") end')
        curl -fsS "$api/api/v1/research/evaluation-sets/$set_id/export" -o "data/psc/$name.json"
        jq -r '"\(.name): \(.entries | length) entries, language \(.language)"' "data/psc/$name.json"
    done

# Calibration: pick the sources, write AI summaries and key facts, assign train/dev/test (CALIBRATION_DATA_DIR)
[group('calibration')]
[working-directory('backend')]
calibration-sample *args:
    uv run python -m calibration.build_sample {{args}}

# E3: 50-entry subsets of every evaluation set, calibration sources excluded, plus a 12-entry smoke cut of each
[group('e3')]
[working-directory('backend')]
e3-subsets *args:
    uv run python -m calibration.build_e3_subsets {{args}}

# E3: import evaluation set files through the API (golden metrics off; an existing name fails)
[group('e3')]
[working-directory('backend')]
e3-import *args:
    uv run python -m calibration.run_grid import {{args}}

# E3: one run per set × model × strategy, one after another, then a markdown report of failures
[group('e3')]
[working-directory('backend')]
e3-grid *args:
    uv run python -m calibration.run_grid grid {{args}}

# E3: one more judge pass on existing runs (default DeepSeek V4 Pro; --calibrated-judges-only skips SummarizationMetric and the pair)
[group('e3')]
[working-directory('backend')]
e3-judge *args:
    uv run python -m calibration.run_grid judge {{args}}

# E3: two judges on the same runs: scores per model and judge, self-preference, agreement (report), or the sample of disagreements for the labelling page (disagreements, once)
[group('e3')]
[working-directory('backend')]
e3-compare-judges *args:
    uv run python -m calibration.compare_judges {{args}}

# E3: completeness difference between two models recomputed on key facts from another extractor, against the stored key facts → keyfact_comparison.{md,csv}
[group('e3')]
[working-directory('backend')]
e3-compare-keyfacts *args:
    uv run python -m calibration.compare_keyfacts {{args}}

# E3: results per model and set with n and 95% intervals from one judge, and paired differences between summary sources → e3_results.{md,csv}, e3_paired.{md,csv}
[group('e3')]
[working-directory('backend')]
e3-results *args:
    uv run python -m calibration.e3_results {{args}}

# E3: Claude Opus reference summaries through `claude -p` (generate, resumable), then evaluation set files (build-sets)
[group('e3')]
[working-directory('backend')]
e3-opus *args:
    uv run python -m calibration.opus_sets {{args}}

# Calibration: perturb labelled summaries into review/ for `git -C <data>/review add -p`
[group('calibration')]
[working-directory('backend')]
calibration-negatives *args:
    uv run python -m calibration.make_negatives {{args}}

# Calibration: staged changes in review/ become negatives.json
[group('calibration')]
[working-directory('backend')]
calibration-collect:
    uv run python -m calibration.collect_negatives

# Calibration: run judge candidates over a split (--model or --all-candidates)
[group('calibration')]
[working-directory('backend')]
calibration-judges *args:
    uv run python -m calibration.run_judges {{args}}

# Calibration: TPR/TNR per candidate against the author's labels → report.md
[group('calibration')]
[working-directory('backend')]
calibration-report *args:
    uv run python -m calibration.report {{args}}

# E2E: install from the lockfile (enough for lint-e2e)
[group('e2e')]
[working-directory('e2e')]
install-e2e:
    npm ci

# E2E: the Chromium build this Playwright version pins; needed once per Playwright upgrade before test-*
[group('e2e')]
[working-directory('e2e')]
install-e2e-browser:
    npx playwright install chromium

# E2E: npm advisories for the Playwright toolchain
[group('e2e')]
[working-directory('e2e')]
audit-e2e:
    npm audit --audit-level=high

# E2E: biome (frontend config) + tsc over the e2e package
[group('e2e')]
lint-e2e:
    cd frontend && npx biome check ../e2e/tests ../e2e/playwright.config.ts ../e2e/package.json ../e2e/tsconfig.json
    cd e2e && npm run -s typecheck

# Playwright starts the backend and frontend itself; Mongo and Ollama have to be up already.
[private]
e2e-preflight:
    @nc -z 127.0.0.1 27017 || (echo "MongoDB is not reachable on 27017 — run: just db-up" && exit 1)
    @curl -sf http://127.0.0.1:11434/api/tags > /dev/null || (echo "Ollama is not reachable on 11434 — run: ollama serve" && exit 1)

# Every local run starts from an empty database; the guard keeps a misconfigured env file away from real data.
[private]
[working-directory('backend')]
e2e-reset-db:
    BACKEND_ENV_FILE=../e2e/backend.env uv run python -c "\
    from pymongo import MongoClient; \
    from app.core.config import settings; \
    assert settings.mongodb_db_name.endswith('_e2e') and settings.mongodb_uri.startswith('mongodb://127.0.0.1'), 'refusing to drop a non-e2e database'; \
    MongoClient(settings.mongodb_uri).drop_database(settings.mongodb_db_name); \
    print(f'dropped {settings.mongodb_db_name}')"

# E2E: local stack with Ollama, everything except @long
[group('e2e')]
[working-directory('e2e')]
[positional-arguments]
test-quick *args: e2e-preflight e2e-reset-db
    E2E_TARGET=local E2E_LLM=ollama npx playwright test --grep-invert @long "$@"

# E2E: local stack with the models from backend/.env, every scenario
[group('e2e')]
[working-directory('e2e')]
[positional-arguments]
test-long *args: e2e-preflight e2e-reset-db
    E2E_TARGET=local E2E_LLM=env npx playwright test "$@"

# E2E: @smoke against production; one real public summary (1 of the hourly public limit), admin read-only
[group('e2e')]
[working-directory('e2e')]
[positional-arguments]
test-prod *args:
    #!/usr/bin/env bash
    set -euo pipefail
    admin_password=$(gcloud secrets versions access latest --secret=auth_secret --project {{gcp_project}}) \
        || { echo "cannot read auth_secret from Secret Manager — run: gcloud auth login"; exit 1; }
    E2E_TARGET=prod E2E_ADMIN_PASSWORD="$admin_password" npx playwright test --workers 1 "$@"

# Frontend: lint + typecheck
[group('frontend')]
lint-frontend: lint-frontend-style typecheck-frontend

# `ci` not `install`: a stale lockfile should fail, not be silently rewritten.

# Frontend: install from the lockfile
[group('frontend')]
[working-directory('frontend')]
install-frontend:
    npm ci

# Frontend: biome — lint, format check and import order in one pass
[group('frontend')]
[working-directory('frontend')]
lint-frontend-style:
    npm run lint

# Frontend: typecheck without emitting — faster feedback than a full build
[group('frontend')]
[working-directory('frontend')]
typecheck-frontend:
    # The script is `tsc -b`: the root tsconfig is a solution file holding only `references`, so a bare `tsc` type-checks nothing and always passes.
    npm run typecheck

# Frontend: apply biome's formatting and safe fixes
[group('frontend')]
[working-directory('frontend')]
fix-frontend:
    npm run lint:fix

# Extension: biome with the frontend's config; vendor/ is third-party code and stays unlinted
[group('extension')]
[working-directory('frontend')]
lint-extension:
    npx biome check ../extension/*.js ../extension/*.json

# Extension: the zip installed with "Load unpacked"; the README stays out of it
[group('extension')]
[working-directory('extension')]
extension-zip:
    grep -q 'ACTIVE_ENVIRONMENT = ENVIRONMENTS.prod;' config.js || (echo "config.js does not point at prod — a released extension would call the local API" && exit 1)
    rm -rf dist
    mkdir dist
    zip -qr dist/podsumowania-extension.zip . -x 'dist/*' 'README.md' '*.DS_Store'

# Kept alongside trivy, not instead of it: trivy reported 0 on this same lockfile while
# npm audit found 5 highs in vite/postcss. Different advisory sources, different blind spots.

# Frontend: npm advisories for the dependency tree
[group('frontend')]
[working-directory('frontend')]
audit-frontend:
    npm audit --audit-level=high

# Removing a secret from the working tree does not un-burn it; the history still has it.

# Secrets across the whole git history
[group('security')]
scan-secrets:
    docker run --rm -v "{{root}}:/repo" {{gitleaks}} detect --source=/repo --redact --no-banner

# Secrets in staged changes only — fast enough for a pre-commit hook (~50ms).
[group('security')]
scan-secrets-staged:
    docker run --rm -v "{{root}}:/repo" -w /repo {{gitleaks}} protect --staged --redact --no-banner

# Dockerfile: hadolint (best practices) + trivy (misconfiguration)
[group('security')]
scan-dockerfile:
    docker run --rm -i {{hadolint}} hadolint - < backend/Dockerfile
    docker run --rm -v "{{root}}:/repo" {{trivy}} config /repo/backend/Dockerfile \
        --severity {{gate}} --exit-code 1 --quiet

# Terraform and compose misconfiguration
[group('security')]
scan-infra:
    docker run --rm -v "{{root}}:/repo" {{trivy}} config /repo/infra \
        --severity {{gate}} --exit-code 1 --quiet

# --db-repository is explicit: trivy's default mirror intermittently 404s on the DB layer.

# CVEs in the locked dependency sets
[group('security')]
scan-deps:
    docker run --rm -v "{{root}}:/repo" {{trivy}} fs /repo --scanners vuln \
        --db-repository ghcr.io/aquasecurity/trivy-db:2 \
        --severity {{gate}} --exit-code 1 --quiet \
        --ignorefile /repo/.trivyignore.yaml \
        --skip-dirs frontend/node_modules --skip-dirs e2e/node_modules --skip-dirs backend/.venv \
        --skip-dirs frontend/.firebase \
        --skip-dirs .aislop --skip-dirs .scratch \
        --include-dev-deps # uv.lock marks dev groups, and trivy skips them by default

# actionlint catches the workflow that dies eight minutes in; zizmor catches the one that
# runs fine and gets you owned. Gated at medium — these files hold the OIDC token.

# The CI pipeline checks itself: actionlint (correctness) + zizmor (security)
[group('security')]
lint-workflows:
    docker run --rm -v "{{root}}:/repo" -w /repo {{actionlint}} -color
    docker run --rm -v "{{root}}:/repo" -w /repo {{zizmor}} --no-progress \
        --min-severity=medium .github/workflows/

# Separate from scan-deps because an image also carries the base OS and whatever it
# ships. Not in `just security`: it needs an image to exist first.

# CVEs in a built image (base OS included, unlike scan-deps)
[group('security')]
scan-image image="inzynierka-backend:local":
    # The repo is mounted for one file: the same ignore list the lockfile scan uses.
    docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "{{root}}:/repo:ro" \
        {{trivy}} image {{image}} \
        --db-repository ghcr.io/aquasecurity/trivy-db:2 \
        --ignorefile /repo/.trivyignore.yaml \
        --severity {{gate}} --exit-code 1 --quiet

# Build the backend image locally under the name scan-image expects
[group('backend')]
build-backend:
    docker build -t inzynierka-backend:local ./backend

# The Dockerfile leaves out deepeval's pytest dependency and unpacks the nltk data.
# Both are invisible to every other check: the image builds, imports pass, and the failure
# only shows up when a run reaches a GEval, a METEOR score or a sentence split. This is that check.
[group('backend')]
smoke-image image="inzynierka-backend:local":
    docker run --rm {{image}} python -c "\
    import importlib.util; \
    from deepeval.metrics import GEval; \
    from nltk.translate.meteor_score import meteor_score; \
    from nltk.tokenize.punkt import PunktTokenizer; \
    assert importlib.util.find_spec('pytest') is None, 'pytest survived the prune'; \
    score = meteor_score([['the','cat','sat']], ['a','feline','sat']); \
    assert score > 0, f'wordnet synonyms unreadable, METEOR returned {score}'; \
    sentences = PunktTokenizer('polish').tokenize('Ala ma kota. Kot ma Alę.'); \
    assert len(sentences) == 2, f'punkt_tab unreadable, got {sentences}'; \
    print(f'image smoke ok - GEval importable, pytest gone, METEOR {score:.4f}, punkt_tab polish')"

# Full misconfiguration report at every severity — what the gate deliberately lets past
[group('security')]
report-infra:
    # `trivy config` takes a single target, so the two live in separate runs.
    docker run --rm -v "{{root}}:/repo" {{trivy}} config /repo/infra --quiet
    docker run --rm -v "{{root}}:/repo" {{trivy}} config /repo/backend/Dockerfile --quiet

# Every workflow finding, including the ones below the gate
[group('security')]
report-workflows:
    docker run --rm -v "{{root}}:/repo" -w /repo {{zizmor}} --no-progress \
        --min-severity=informational .github/workflows/ || true

gcp_project := "gen-lang-client-0098900745"
gcp_region := "europe-central2"
gcp_service := "llm-summarizer-backend"

# Steady state from infra/terraform/main/cloudrun.tf; demo-off writes these back
steady_cpu := "2"
steady_memory := "1024Mi"
steady_rate_limit := "30"

# GCP: one warm instance and a raised public rate limit for a live demo; billed per hour until demo-off
[group('gcp')]
demo-on cpu=steady_cpu memory=steady_memory rate_limit="100":
    gcloud run services update {{gcp_service}} --project {{gcp_project}} --region {{gcp_region}} \
        --min-instances 1 --cpu {{cpu}} --memory {{memory}} \
        --update-env-vars PUBLIC_RATE_LIMIT_REQUESTS={{rate_limit}}
    @echo "One instance stays warm and billed until: just demo-off"

# GCP: back to scale-to-zero and the Terraform values
[group('gcp')]
demo-off:
    gcloud run services update {{gcp_service}} --project {{gcp_project}} --region {{gcp_region}} \
        --min-instances 0 --cpu {{steady_cpu}} --memory {{steady_memory}} \
        --update-env-vars PUBLIC_RATE_LIMIT_REQUESTS={{steady_rate_limit}}

# An empty RATE_LIMIT means the variable is unset and the app default from backend/app/core/config.py applies.

# GCP: min instances, cpu, memory and public rate limit of the serving revision
[group('gcp')]
demo-status:
    @gcloud run services describe {{gcp_service}} --project {{gcp_project}} --region {{gcp_region}} \
        --format='table(spec.template.metadata.annotations."autoscaling.knative.dev/minScale":label=MIN_INSTANCES, spec.template.spec.containers[0].resources.limits.cpu:label=CPU, spec.template.spec.containers[0].resources.limits.memory:label=MEMORY, spec.template.spec.containers[0].env.filter("name=PUBLIC_RATE_LIMIT_REQUESTS").extract(value).flatten():label=RATE_LIMIT)'

# GCP: fresh revision of the current image, no build (e.g. to pick up a new secret version)
[group('gcp')]
restart-backend:
    #!/usr/bin/env bash
    set -euo pipefail
    image=$(gcloud run services describe {{gcp_service}} --project {{gcp_project}} --region {{gcp_region}} \
        --format="value(spec.template.spec.containers[0].image)")
    echo "Redeploying $image"
    # A changed env var is what forces a new revision when the image is identical.
    gcloud run deploy {{gcp_service}} --project {{gcp_project}} --region {{gcp_region}} \
        --image "$image" --update-env-vars RESTARTED_AT="$(date +%s)"

# GCP: terraform plan|apply on infra/terraform/main, pinned to the image Cloud Run serves now, since CI deploys the images
[group('gcp')]
tf action="plan" *args:
    #!/usr/bin/env bash
    set -euo pipefail
    image=$(gcloud run services describe {{gcp_service}} --project {{gcp_project}} --region {{gcp_region}} \
        --format="value(spec.template.spec.containers[0].image)")
    terraform -chdir=infra/terraform/main {{action}} -var-file=../common.tfvars -var="image_tag=${image##*:}" {{args}}
