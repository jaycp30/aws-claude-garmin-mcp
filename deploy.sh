#!/bin/bash
# Build and deploy the Garmin MCP stack, but only into the personal AWS account.
#
# Why the guard: this Mac has many client-account profiles, and "default" is
# just a name. If it ever points elsewhere, we stop here instead of creating
# resources in someone else's account.
set -euo pipefail

EXPECTED_ACCOUNT="<YOUR_AWS_ACCOUNT_ID>"
PROFILE="default"
REGION="ap-northeast-1"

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
    echo "ABORT: SSM parameter $p is missing. Create it first (see docs/connector-plan.md)." >&2
    exit 1
  fi
done
echo "SSM parameters present"

sam validate --lint
sam build
sam deploy
