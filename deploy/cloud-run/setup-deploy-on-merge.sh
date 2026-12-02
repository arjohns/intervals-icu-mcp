#!/usr/bin/env bash
# One-time setup so GitHub Actions deploys every merge to main (.github/workflows/deploy.yml).
#
# Run it after deploy.sh has created the service, from a workstation signed in
# to gcloud as a project owner and to gh as a repository admin. Safe to re-run:
# every step checks before it creates.
#
# Usage:
#   PROJECT=my-project ./deploy/cloud-run/setup-deploy-on-merge.sh
#
# Optional: REGION (default us-central1), SERVICE (default intervals-mcp),
#           REPO (default: the GitHub repository of the origin remote),
#           POOL (default github-actions), PROVIDER (default the repository name).
#
# What it creates, all in PROJECT:
#   - Workload Identity pool POOL with an OIDC provider that trusts GitHub's
#     tokens only from REPO (matched by its numeric id, so a renamed or
#     recreated repository with the same name is not trusted) on refs/heads/main.
#   - Service account ${SERVICE}-deployer: may build from source and roll out
#     revisions (Cloud Run Source Developer), and act as only the runtime and
#     build service accounts. It cannot read secrets or change IAM.
#   - Service account ${SERVICE}-build: the identity Cloud Build runs as for
#     these deploys (Cloud Run Builder), instead of the project's default
#     build account.
# Then it sets the repository variables the workflow reads. No keys are made.
set -euo pipefail

: "${PROJECT:?Set PROJECT to your Google Cloud project id}"
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-intervals-mcp}"
POOL="${POOL:-github-actions}"

if [ -z "${REPO:-}" ]; then
  REPO="$(git remote get-url origin | sed -E 's#^(https://github\.com/|git@github\.com:)##; s#\.git$##')"
fi
PROVIDER="${PROVIDER:-$(basename "$REPO" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-\n' '-' | cut -c1-32)}"

RUN_SA="${SERVICE}-run@${PROJECT}.iam.gserviceaccount.com"
DEPLOY_SA_NAME="${SERVICE}-deployer"
DEPLOY_SA="${DEPLOY_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
BUILD_SA_NAME="${SERVICE}-build"
BUILD_SA="${BUILD_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"

g() { gcloud --project="$PROJECT" "$@"; }
# A newly created service account takes up to a minute to become visible to IAM.
retry() {
  local tries=0
  until "$@" >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -ge 12 ]; then "$@"; return; fi
    echo "   waiting for IAM to see the new service account..."; sleep 10
  done
}
say() { printf '\n== %s\n' "$*"; }

command -v gh >/dev/null || { echo "This needs the GitHub CLI (gh), signed in." >&2; exit 1; }
REPO_ID="$(gh api "repos/${REPO}" --jq .id)"
say "Repository ${REPO} (id ${REPO_ID}), main branch only"

g run services describe "$SERVICE" --region="$REGION" >/dev/null 2>&1 || {
  echo "Service ${SERVICE} not found in ${REGION}. Run deploy.sh first." >&2; exit 1; }
g iam service-accounts describe "$RUN_SA" >/dev/null 2>&1 || {
  echo "Runtime service account ${RUN_SA} not found. Run deploy.sh first." >&2; exit 1; }

say "Enabling the APIs this needs (no-op if already on)"
g services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com \
  cloudresourcemanager.googleapis.com >/dev/null

PROJECT_NUMBER="$(g projects describe "$PROJECT" --format='value(projectNumber)')"

say "Workload Identity pool ${POOL} and provider ${PROVIDER}"
g iam workload-identity-pools describe "$POOL" --location=global >/dev/null 2>&1 || \
  g iam workload-identity-pools create "$POOL" --location=global \
    --display-name="GitHub Actions" >/dev/null
CONDITION="assertion.repository_id == '${REPO_ID}' && assertion.ref == 'refs/heads/main'"
MAPPING="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.repository_id=assertion.repository_id,attribute.ref=assertion.ref"
if g iam workload-identity-pools providers describe "$PROVIDER" --location=global \
    --workload-identity-pool="$POOL" >/dev/null 2>&1; then
  g iam workload-identity-pools providers update-oidc "$PROVIDER" --location=global \
    --workload-identity-pool="$POOL" \
    --attribute-mapping="$MAPPING" --attribute-condition="$CONDITION" >/dev/null
else
  g iam workload-identity-pools providers create-oidc "$PROVIDER" --location=global \
    --workload-identity-pool="$POOL" --display-name="$(basename "$REPO" | cut -c1-32)" \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="$MAPPING" --attribute-condition="$CONDITION" >/dev/null
fi
PROVIDER_NAME="projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/providers/${PROVIDER}"
echo "   ${PROVIDER_NAME}"

say "Service accounts"
for pair in "${DEPLOY_SA_NAME}:deploys ${SERVICE} from GitHub Actions" \
            "${BUILD_SA_NAME}:builds ${SERVICE} images for GitHub Actions deploys"; do
  name="${pair%%:*}"; desc="${pair#*:}"
  g iam service-accounts describe "${name}@${PROJECT}.iam.gserviceaccount.com" >/dev/null 2>&1 || \
    g iam service-accounts create "$name" --display-name="$desc" >/dev/null
  echo "   ${name}@${PROJECT}.iam.gserviceaccount.com"
done

say "Roles"
for role in roles/run.sourceDeveloper roles/serviceusage.serviceUsageConsumer; do
  retry g projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:${DEPLOY_SA}" \
    --role="$role" --condition=None
  echo "   deployer: ${role}"
done
retry g projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:${BUILD_SA}" \
  --role=roles/run.builder --condition=None
echo "   build: roles/run.builder"
for sa in "$RUN_SA" "$BUILD_SA"; do
  retry g iam service-accounts add-iam-policy-binding "$sa" \
    --member="serviceAccount:${DEPLOY_SA}" --role=roles/iam.serviceAccountUser
  echo "   deployer may act as ${sa}"
done
retry g iam service-accounts add-iam-policy-binding "$DEPLOY_SA" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/attribute.repository_id/${REPO_ID}"
echo "   ${REPO} main may act as the deployer"

say "Repository variables on ${REPO}"
setvar() { gh variable set "$1" --repo "$REPO" --body "$2" >/dev/null; echo "   $1=$2"; }
setvar GCP_PROJECT_ID "$PROJECT"
setvar GCP_REGION "$REGION"
setvar CLOUD_RUN_SERVICE "$SERVICE"
setvar GCP_DEPLOY_SERVICE_ACCOUNT "$DEPLOY_SA"
setvar GCP_BUILD_SERVICE_ACCOUNT "$BUILD_SA"
# Set last: the workflow stays off until this one exists.
setvar GCP_WORKLOAD_IDENTITY_PROVIDER "$PROVIDER_NAME"

say "Done. Merges to main now deploy. To try it now: gh workflow run deploy.yml --repo ${REPO} --ref main"
echo "   To turn it off: gh variable delete GCP_WORKLOAD_IDENTITY_PROVIDER --repo ${REPO}"
