#!/usr/bin/env bash
# PREPARED, NOT RUN. The daily message that starts the claim-logs reader
# (docs/b02, section 2b): an EventBridge Scheduler rule that puts
# {"task_type": "claim_logs_sync"} on the reader's queue every night.
#
# Run it once, by hand, from a shell with AWS rights to create a role and a
# schedule — after the reader's own bot is installed on the host:
#
#     sudo bash -c 'ROLE=claimlogs bash /opt/helixona-agent/setup_denials_host.sh 108 6089'
#     bash infra/setup_claimlogs_schedule.sh            # shows what it would do
#     APPLY=1 bash infra/setup_claimlogs_schedule.sh    # does it
#
# Nothing in the deploy calls this file.
set -euo pipefail

REGION=${AWS_REGION:-us-west-2}
QUEUE_NAME=${QUEUE_NAME:-helixona-agent-tasks-claimlogs}
NAME=${NAME:-helixona-claim-logs-nightly}
ROLE_NAME=${ROLE_NAME:-helixona-scheduler-claimlogs}
# 7 pm in California, every day: after the clinic's day, before eCW's own
# nightly changes (its "support" user writes around 23:00 and 02:00–03:00).
CRON=${CRON:-"cron(0 19 * * ? *)"}
TZ_NAME=${TZ_NAME:-America/Los_Angeles}
# One night's share of the claims; what is left waits for the next night.
MAX_CLAIMS=${MAX_CLAIMS:-2500}
BODY=${BODY:-"{\"task_type\": \"claim_logs_sync\", \"since\": \"07/01/2025\", \"full\": false, \"max_claims\": $MAX_CLAIMS}"}

run() { if [ "${APPLY:-}" = 1 ]; then "$@"; else printf 'would run: %s\n' "$*"; fi; }

QUEUE_URL=$(aws sqs get-queue-url --queue-name "$QUEUE_NAME" --region "$REGION" --query QueueUrl --output text)
QUEUE_ARN=$(aws sqs get-queue-attributes --queue-url "$QUEUE_URL" --attribute-names QueueArn --region "$REGION" --query Attributes.QueueArn --output text)
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
echo "queue: $QUEUE_ARN"
echo "when:  $CRON ($TZ_NAME)"
echo "what:  $BODY"

TRUST='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"scheduler.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
POLICY="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"sqs:SendMessage\",\"Resource\":\"$QUEUE_ARN\"}]}"
aws iam get-role --role-name "$ROLE_NAME" >/dev/null 2>&1 || run aws iam create-role --role-name "$ROLE_NAME" --assume-role-policy-document "$TRUST"
run aws iam put-role-policy --role-name "$ROLE_NAME" --policy-name send-to-claimlogs --policy-document "$POLICY"

TARGET="{\"Arn\":\"$QUEUE_ARN\",\"RoleArn\":\"arn:aws:iam::$ACCOUNT:role/$ROLE_NAME\",\"Input\":$(printf '%s' "$BODY" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))')}"
if aws scheduler get-schedule --name "$NAME" --region "$REGION" >/dev/null 2>&1; then VERB=update-schedule; else VERB=create-schedule; fi
run aws scheduler "$VERB" --name "$NAME" --region "$REGION" --schedule-expression "$CRON" \
    --schedule-expression-timezone "$TZ_NAME" --flexible-time-window Mode=OFF --target "$TARGET" --state ENABLED
echo "To pause it: aws scheduler update-schedule … --state DISABLED, or delete-schedule --name $NAME."
