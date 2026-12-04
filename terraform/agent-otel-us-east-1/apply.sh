#!/bin/bash
# Applies this module and does the one-time setup the README lists under "Out of band, once", except the
# DNS record (another account): the Grafana admin password and one push credential per source.
#
#   ./apply.sh [--alarm-email you@redis.com] [--yes] [--skip-secrets] [--wait]
#
#   --alarm-email  subscribe this address to the alarm topic (confirm the SNS email)
#   --yes          apply the saved plan without asking (the plan is still shown)
#   --skip-secrets don't create missing SSM parameters
#   --wait         after applying, wait for the A record, the certificate and a healthy server
#
# Re-runnable: it never overwrites an existing parameter, so rotation stays a deliberate step (README).
# Client passwords are kept as SecureStrings under /<setup_name>-clients/, which the server's role can't
# read; nothing secret is printed.
set -euo pipefail

cd "$(dirname "$0")"
export AWS_PROFILE="${AWS_PROFILE:-bench}"
export AWS_REGION=us-east-1
ACCOUNT=726902207197
NAME=agent-otel-us-east-1
HOST=otel.cto.redislabs.com
SOURCES=(claude codex orca)

ALARM_EMAIL=""; YES=0; SECRETS=1; WAIT=0
while [ $# -gt 0 ]; do
  case "$1" in
    --alarm-email) ALARM_EMAIL="${2:?--alarm-email needs an address}"; shift 2 ;;
    --yes) YES=1; shift ;;
    --skip-secrets) SECRETS=0; shift ;;
    --wait) WAIT=1; shift ;;
    -h | --help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

for cmd in aws terraform openssl curl; do
  command -v "$cmd" >/dev/null || { echo "$cmd is not installed" >&2; exit 1; }
done

say() { printf '\n== %s\n' "$*"; }

say "AWS identity ($AWS_PROFILE)"
if ! acct=$(aws sts get-caller-identity --query Account --output text 2>/dev/null); then
  echo "No valid credentials: run 'aws sso login --profile $AWS_PROFILE'" >&2; exit 1
fi
[ "$acct" = "$ACCOUNT" ] || { echo "Profile $AWS_PROFILE is account $acct, expected $ACCOUNT" >&2; exit 1; }
echo "account $acct"

say "terraform init"
terraform init -input=false >/dev/null
terraform validate -no-color

# alarm_email isn't stored anywhere but in the subscription: without it, a later run would remove it.
if [ -z "$ALARM_EMAIL" ]; then
  ALARM_EMAIL=$(terraform state show -no-color 'aws_sns_topic_subscription.email[0]' 2>/dev/null |
    awk '$1 == "endpoint" {gsub(/"/, "", $3); print $3}' || true)
  [ -n "$ALARM_EMAIL" ] && echo "keeping the alarm subscription for $ALARM_EMAIL"
fi
[ -n "$ALARM_EMAIL" ] || echo "note: no --alarm-email, so the alarms notify nobody"

say "terraform plan"
plan_args=(-input=false -out=apply.tfplan)
[ -n "$ALARM_EMAIL" ] && plan_args+=(-var "alarm_email=$ALARM_EMAIL")
trap 'rm -f apply.tfplan' EXIT
set +e; terraform plan "${plan_args[@]}" -detailed-exitcode; rc=$?; set -e
case "$rc" in
  0) echo "No infrastructure changes." ;;
  2)
    # The protected resources must never be replaced or destroyed by this script.
    if terraform show -no-color apply.tfplan | grep -E '^  # (aws_ebs_volume\.data|aws_s3_bucket\.store\[.*\]|aws_eip\.server) (must be replaced|will be destroyed)'; then
      echo "The plan replaces or destroys the data volume, a bucket or the EIP: stopping. See the README runbook." >&2
      exit 1
    fi
    if [ "$YES" != 1 ]; then
      read -r -p "Apply this plan? [y/N] " ans
      [[ "$ans" =~ ^[yY]$ ]] || { echo "Not applied."; exit 0; }
    fi
    say "terraform apply"
    terraform apply -input=false apply.tfplan
    ;;
  *) exit "$rc" ;;
esac

put_secret() { # name value: creates a SecureString only if it doesn't exist
  if aws ssm get-parameter --name "$1" --query Parameter.Name --output text >/dev/null 2>&1; then
    echo "exists:  $1"
    return 1
  fi
  aws ssm put-parameter --type SecureString --name "$1" --value "$2" >/dev/null
  echo "created: $1"
}

if [ "$SECRETS" = 1 ]; then
  say "SSM parameters"
  put_secret "/$NAME/grafana-admin-password" "$(openssl rand -base64 24)" || true
  for s in "${SOURCES[@]}"; do
    pw=$(openssl rand -base64 32)
    # The plaintext is created first: a run interrupted between the two leaves no server-side user
    # whose password nobody has. If the plaintext already exists, the htpasswd line is left alone.
    if put_secret "/$NAME-clients/$s-1" "$pw"; then
      if ! put_secret "/$NAME/htpasswd/$s" "$s-1:$(openssl passwd -6 "$pw")"; then
        echo "  warning: /$NAME/htpasswd/$s already existed, so /$NAME-clients/$s-1 may not match it" >&2
      fi
    fi
  done
  unset pw
  echo "The server picks up push credentials within 5 minutes and Grafana starts once its password exists."
fi

IP=$(terraform output -raw public_ip)
IID=$(terraform output -raw instance_id)

say "Next steps"
cat <<EOF
1. DNS (CTO account, zone cto.redislabs.com): A record  $HOST -> $IP
   The certificate is issued within 10 minutes of the name resolving.
2. Grafana:
     aws ssm start-session --profile $AWS_PROFILE --region $AWS_REGION --target $IID \\
       --document-name AWS-StartPortForwardingSession --parameters portNumber=3000,localPortNumber=13000
   then http://localhost:13000, user admin, password:
     aws ssm get-parameter --profile $AWS_PROFILE --region $AWS_REGION --with-decryption \\
       --name /$NAME/grafana-admin-password --query Parameter.Value --output text
3. A client's push password (user <source>-1):
     aws ssm get-parameter --profile $AWS_PROFILE --region $AWS_REGION --with-decryption \\
       --name /$NAME-clients/claude-1 --query Parameter.Value --output text
EOF

if [ "$WAIT" = 1 ]; then
  say "Waiting for $HOST -> $IP, the certificate and a healthy server (up to 30 min)"
  for _ in $(seq 1 60); do
    resolved=$(getent ahostsv4 "$HOST" 2>/dev/null | awk 'NR==1 {print $1}' || true)
    if [ "$resolved" = "$IP" ] && curl -fsS -m 5 "https://$HOST/healthz" >/dev/null 2>&1; then
      code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' -X POST "https://$HOST/v1/traces" || true)
      echo "https://$HOST/healthz is up; an unauthenticated push gets $code (expected 401)."
      exit 0
    fi
    echo "  $(date +%T) resolves to '${resolved:-nothing}', not ready yet"
    sleep 30
  done
  echo "Timed out: check the A record, then /var/log/server-init.log on the instance (README runbook)." >&2
  exit 1
fi
