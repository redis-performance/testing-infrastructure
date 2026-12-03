#!/usr/bin/env bash
# Register, list or remove an exercise candidate on the shared topdown server.
#
#   ./candidate.sh add <id> <workspace> <expires YYYY-MM-DD>   # asks for the two API keys, prints the login once
#   ./candidate.sh list                                         # ids, workspaces and expiry dates; no secrets
#   ./candidate.sh remove <id>                                  # the login and the keys go within 5 minutes
#
# <id>: 3 to 16 lowercase letters and digits, starting with a letter. The candidate logs in as c-<id>, on
# the exercise page and on the MCP endpoint, and their runs are labelled tenant=c-<id>.
# The API keys are yours to create (one per candidate and provider, with a spend cap) and to delete
# afterwards: removing a candidate here does not revoke a key at the provider.
set -euo pipefail
export AWS_PROFILE="${AWS_PROFILE:-bench}" AWS_REGION="${AWS_REGION:-us-east-1}"
PREFIX=/topdown-mcp-us-east-1/candidates
HOST="${TOPDOWN_HOST:-topdown.cto.redislabs.com}"

check_id() { [[ "$1" =~ ^[a-z][a-z0-9]{2,15}$ ]] || { echo "bad id: 3-16 lowercase letters and digits, starting with a letter" >&2; exit 2; }; }

case "${1:-}" in
  add)
    [ $# = 4 ] || { echo "usage: $0 add <id> <workspace> <expires YYYY-MM-DD>" >&2; exit 2; }
    id=$2; ws=$3; expires=$4; check_id "$id"
    [[ "$ws" =~ ^[a-z][a-z0-9]{1,15}$ ]] || { echo "bad workspace" >&2; exit 2; }
    [[ "$expires" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] && [[ ! "$expires" < "$(date -u +%F)" ]] || { echo "expires must be a date from today on, YYYY-MM-DD" >&2; exit 2; }
    read -rsp "Anthropic API key for $id (empty for none): " A; echo
    read -rsp "OpenAI API key for $id (empty for none): " O; echo
    for k in "$A" "$O"; do
      [ -z "$k" ] || [[ "$k" =~ ^[A-Za-z0-9_-]{20,400}$ ]] || { echo "a key has unexpected characters or length" >&2; exit 2; }
    done
    P=$(openssl rand -base64 24 | tr '+/' '-_')
    umask 077
    tmp=$(mktemp)
    trap 'rm -f "$tmp"' EXIT
    H=$(openssl passwd -6 -stdin <<<"$P")
    jq -n --arg w "$ws" --arg h "$H" --arg e "$expires" --arg a "$A" --arg o "$O" \
      '{workspace: $w, htpasswd: $h, expires: $e} + (if $a != "" then {anthropic_api_key: $a} else {} end)
       + (if $o != "" then {openai_api_key: $o} else {} end)' > "$tmp"
    aws ssm put-parameter --type SecureString --overwrite --name "$PREFIX/$id" --value "file://$tmp" \
      --query Version --output text >/dev/null
    echo
    echo "Send this to the candidate. It is shown once; the password is stored only as a hash."
    echo "  page:      https://$HOST/conquer-the-flag/"
    echo "  user:      c-$id"
    echo "  password:  $P"
    echo "Active within 5 minutes, until the end of $expires (UTC)."
    ;;
  list)
    aws ssm get-parameters-by-path --with-decryption --path "$PREFIX" --query 'Parameters[].[Name,Value]' --output json |
      jq -r --arg p "$PREFIX/" '.[] | [(.[0] | ltrimstr($p)), (.[1] | fromjson | .workspace, .expires,
        (if .anthropic_api_key then "anthropic" else "-" end), (if .openai_api_key then "openai" else "-" end))] | @tsv'
    ;;
  remove)
    [ $# = 2 ] || { echo "usage: $0 remove <id>" >&2; exit 2; }
    check_id "$2"
    aws ssm delete-parameter --name "$PREFIX/$2"
    echo "Removed. The login stops working within 5 minutes. Delete the candidate's API keys at the providers."
    ;;
  *) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
