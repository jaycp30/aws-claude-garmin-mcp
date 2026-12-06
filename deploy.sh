#!/bin/bash
# Build and deploy the Garmin MCP stack, but only into the personal AWS account.
#
# Usage: ./deploy.sh [region]     e.g. ./deploy.sh us-east-1
# Without a region argument, the script asks for one. It never falls back to
# the AWS CLI's default region, because the stack must land where you chose.
set -euo pipefail

# Your AWS account ID comes from the environment so it stays out of the repo,
# e.g. export EXPECTED_ACCOUNT_ID=123456789012. Without it the script refuses to run.
EXPECTED_ACCOUNT="${EXPECTED_ACCOUNT_ID:?Set EXPECTED_ACCOUNT_ID to your AWS account ID}"
PROFILE="default"

REGION="${1:-}"
if [[ -z "$REGION" ]]; then
  read -r -p "AWS region to deploy to (e.g. us-east-1): " REGION
fi
# Catch typos before any AWS call: regions look like us-east-1 or ap-northeast-1.
if [[ ! "$REGION" =~ ^[a-z]{2}(-[a-z]+)+-[0-9]+$ ]]; then
  echo "ABORT: '$REGION' doesn't look like an AWS region (e.g. us-east-1)." >&2
  exit 1
fi

cd "$(dirname "$0")"

actual=$(aws sts get-caller-identity --profile "$PROFILE" --region "$REGION" --query Account --output text)
if [[ "$actual" != "$EXPECTED_ACCOUNT" ]]; then
  echo "ABORT: profile '$PROFILE' is account $actual, expected $EXPECTED_ACCOUNT." >&2
  exit 1
fi
echo "Account check OK: $actual ($REGION)"

# Both secrets must exist before deploy, or the function will fail at cold start.
for p in /garmin-mcp/garmin-api-key /garmin-mcp/bearer-secret; do
  if ! aws ssm get-parameter --name "$p" --profile "$PROFILE" --region "$REGION" --query Parameter.Name --output text >/dev/null 2>&1; then
    echo "ABORT: SSM parameter $p is missing. Create it first (see README.md)." >&2
    exit 1
  fi
done
echo "SSM parameters present"

sam validate --lint
sam build
# --region overrides samconfig.toml, so the stack goes to the region chosen above.
sam deploy --region "$REGION"
