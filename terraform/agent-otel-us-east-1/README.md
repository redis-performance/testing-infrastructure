# agent-otel-us-east-1

A long-lived OpenTelemetry backend for the coding agents we use (Claude Code, Codex, Orca): their traces,
event logs (API requests, cost, tool decisions) and metrics (tokens, cost, sessions), with our own Grafana.
Benchmarks account (726902207197), us-east-1. Prompts, responses, tool inputs and outputs and emails are
**never stored**.

| piece | what |
|---|---|
| EC2 `m7i.large`, Ubuntu 26.04 | five containers (host network, everything on 127.0.0.1, no capabilities, read-only root filesystems) behind nginx (nginx.org stable) |
| `https://otel.cto.redislabs.com` | OTLP/HTTP ingest only: `POST /v1/{traces,logs,metrics}` with push credentials (one pair per source). Everything else is 403. |
| OpenTelemetry Collector 0.166 | stamps `agent.source` from the push credential, strips content and identities, scrubs secrets (`redaction.tf`), fans out |
| Tempo 3.1 | traces, S3 `agent-otel-us-east-1-traces-<account>`, kept `traces_retention` (1 year) |
| Loki 3.7 | event logs, S3 `agent-otel-us-east-1-logs-<account>`, kept `logs_retention` (1 year); `agent_source` is the stream label |
| Prometheus 3.16 | metrics (OTLP receiver), kept `metrics_retention` (400 days) on the data volume |
| Grafana 13.3 | **not exposed**: SSM port forwarding only, admin password from SSM, no sign-up, anonymous access, external snapshots or public dashboards. Datasources provisioned. |
| EBS `…-data` (50 GiB, `/data`) | Grafana's database, Prometheus' TSDB, the Tempo/Loki WALs, the collector's queues, the TLS certificates. Protected (`prevent_destroy`), snapshotted daily by DLM (14 days), survives instance replacement. |
| CloudWatch | logs `/agent-otel-us-east-1/{services,nginx,system}`; alarms → SNS `…-alarms` (status checks with recover/reboot, disk, memory, `Ready`, certificate days left, dropped telemetry) |

About $90/month at list prices, most of it the instance.

## What is never stored

The server's collector applies this whatever the clients are configured to send (`redaction.tf`,
`config/otelcol.yaml.tftpl`):

- **Deleted:** content attributes (`prompt`, `prompt_text`, `user_prompt`, `response`, `arguments`, `output`,
  `input`, `content`, `message(s)`, `tool_input/output/parameters`, `gen_ai.{prompt,completion,input.messages,
  output.messages,system_instructions,tool.call.arguments,tool.call.result,tool.definitions}`), and
  `user.email` / `enduser.id` on spans, span events, logs, resources and metric points. Counts and IDs stay
  (`prompt.id`, `prompt_length`, the token counts, the pseudonymous `user.id` / `user.account_id`).
- **Replaced:** structured log bodies; anything that looks like a credential in any attribute or log body (AWS
  access key IDs, GitHub/Anthropic/OpenAI/Slack tokens, PEM private keys, `Bearer`/`Basic` credentials,
  `password=`-style pairs) becomes `<redacted-secret>`.
- **Cut** to 1 KiB: every other string, so content under a key the list misses can't be stored whole.
- **Overwritten:** `agent.source`, from the push credential (nginx sets `X-Agent-Source`; a client's own value
  is dropped).

Claude Code already sends `<REDACTED>` for prompts unless `OTEL_LOG_USER_PROMPTS=1`; Codex only sends them with
`log_user_prompt = true`. Keep both off: the server strips them, but they shouldn't leave the laptop either.

## Apply

`./apply.sh --alarm-email <you>@redis.com --wait` does all of this section and steps 2–3 of the next one:
it checks the account, plans and asks before applying (it stops if the plan would replace or destroy the
data volume, a bucket or the EIP), creates any missing SSM parameters without overwriting existing ones,
prints the DNS record to create, and waits for the server to come up. Client passwords are kept as
SecureStrings under `/agent-otel-us-east-1-clients/<source>-1`, which the server's role can't read. By hand:

```bash
cd terraform/agent-otel-us-east-1
AWS_PROFILE=bench terraform init
AWS_PROFILE=bench terraform plan -var alarm_email=<you>@redis.com -out p.tfplan
AWS_PROFILE=bench terraform apply p.tfplan
```

Without `alarm_email` the alarms notify nobody (confirm the SNS subscription email).

## Out of band, once

1. **DNS:** an A record `otel.cto.redislabs.com` → `terraform output -raw public_ip` in the `cto.redislabs.com`
   zone (CTO account). The server gets its Let's Encrypt certificate within 10 minutes of the name resolving to
   it, then enables 443. Recommended: a CAA record limiting issuance to Let's Encrypt.
2. **Grafana admin password** (at least 16 characters; Grafana doesn't start without it, so the image's
   `admin/admin` never exists):
   ```bash
   aws ssm put-parameter --profile bench --region us-east-1 --type SecureString \
     --name /agent-otel-us-east-1/grafana-admin-password --value "$(openssl rand -base64 24)"
   ```
3. **Push credentials:** two users per source (`claude-1`/`claude-2`, … so rotation can overlap), as SHA-512
   crypt htpasswd lines in one SecureString parameter per source. The server reloads them every 5 minutes; it
   accepts nothing but `<source>-1|2:$6$…` lines, keeps the current file on SSM errors, and drops a source's
   users when its parameter is deleted (revocation).
   ```bash
   P=$(openssl rand -base64 32)        # keep it in the password manager; it's what clients send
   aws ssm put-parameter --profile bench --region us-east-1 --type SecureString \
     --name /agent-otel-us-east-1/htpasswd/claude --value "claude-1:$(openssl passwd -6 "$P")"
   ```
   Same for `codex` and `orca`. Several users: one line each. Adding a source (`sources`) changes user-data
   (planned replacement).

## Clients

**Recommended: a collector on the laptop** that the agents send to on localhost and that forwards to the
server, so the credential lives in one place and data is queued while offline. Add to its config:

```yaml
extensions:
  basic_auth/agent_otel:
    client_auth:
      username: claude-1
      password: ${env:AGENT_OTEL_PASSWORD}
exporters:
  otlp_http/agent_otel:
    endpoint: https://otel.cto.redislabs.com
    compression: gzip
    auth: { authenticator: basic_auth/agent_otel }
service:
  extensions: [basic_auth/agent_otel]   # plus the ones already there
  # add otlp_http/agent_otel to the exporters of the traces, logs and metrics pipelines
```

**Claude Code straight to the server** (`~/.claude/settings.json` `env`):

```json
"CLAUDE_CODE_ENABLE_TELEMETRY": "1",
"OTEL_TRACES_EXPORTER": "otlp", "OTEL_METRICS_EXPORTER": "otlp", "OTEL_LOGS_EXPORTER": "otlp",
"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
"OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.cto.redislabs.com",
"OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic <base64 of claude-1:password>"
```

**Codex** (`~/.codex/config.toml`; the endpoints are full paths):

```toml
[otel]
log_user_prompt = false
exporter         = { otlp-http = { endpoint = "https://otel.cto.redislabs.com/v1/logs",    protocol = "binary", headers = { Authorization = "Basic <base64 of codex-1:password>" } } }
trace_exporter   = { otlp-http = { endpoint = "https://otel.cto.redislabs.com/v1/traces",  protocol = "binary", headers = { Authorization = "Basic <base64 of codex-1:password>" } } }
metrics_exporter = { otlp-http = { endpoint = "https://otel.cto.redislabs.com/v1/metrics", protocol = "binary", headers = { Authorization = "Basic <base64 of codex-1:password>" } } }
```

## Grafana

```bash
aws ssm start-session --profile bench --region us-east-1 --target "$(terraform output -raw instance_id)" \
  --document-name AWS-StartPortForwardingSession --parameters portNumber=3000,localPortNumber=13000
```
then http://localhost:13000, `admin` and the SSM password. Create named users (Administration → Users) rather
than sharing admin. Useful starting points: Explore → Tempo (`{resource.agent.source="claude"}`), Loki
(`{agent_source="claude"} | event_name="api_request"`), Prometheus (`sum by (model) (increase(claude_code_cost_usage_USD_total[1d]))`).

The admin password parameter only applies when Grafana creates its database. Afterwards change it in the UI,
or from the instance: `docker exec grafana grafana cli admin reset-admin-password '<new>'` (and update SSM).

## Teardown

`terraform destroy` fails on purpose: the buckets, the volume and the EIP (the DNS record points at it) have
`prevent_destroy`, and the instance has termination protection. See the runbook's "Decommission".

## Runbook

Workstation setup (no SSH; SSM Session Manager):
```bash
export AWS_PROFILE=bench AWS_REGION=us-east-1
IID=$(terraform output -raw instance_id)
VOL=$(terraform state show -no-color aws_ebs_volume.data | awk '$1=="id"{gsub(/"/,"",$3);print $3}')
aws ssm start-session --target "$IID"          # then: sudo -i
```

### Health (on the instance)

```bash
HOST=otel.cto.redislabs.com
systemctl is-active nginx tempo loki prometheus otelcol grafana agent-otel-{credentials,tls,watchdog}.timer certbot.timer
findmnt /data && cat /data/.agent-otel           # agent-otel-data
curl -s 127.0.0.1:13133/; curl -s 127.0.0.1:3200/ready; curl -s 127.0.0.1:3100/ready; curl -s 127.0.0.1:9090/-/ready; curl -s 127.0.0.1:3000/api/health
curl -s --resolve $HOST:443:127.0.0.1 https://$HOST/healthz
curl -s 127.0.0.1:8888/metrics | grep -E '^otelcol_(receiver_(accepted|refused|failed)|exporter_(sent|send_failed))_'
docker logs --since 15m otelcol 2>&1 | grep -E 'error|warn' | tail
tail -50 /var/log/server-init.log               # the bootstrap
```

**Switch:** `touch /data/.hold` keeps every service stopped across restarts and reboots (the watchdog leaves a
stopped unit alone); `rm /data/.hold && systemctl start tempo loki prometheus otelcol grafana` undoes it.

### Planned replacement (user-data, configuration, image, AMI change)

1. Take a manual snapshot: `aws ec2 create-snapshot --volume-id "$VOL" --description "pre-replace $(date -u +%FT%TZ)"`.
2. `terraform plan -out r.tfplan`: expect only `-/+` on the instance, the volume attachment and the EIP
   association, and in-place alarm updates. **Stop if anything touches the volume or the buckets.**
3. `terraform apply r.tfplan` (6–10 min): the old instance stops, the volume detaches, the instance terminates
   (`force_destroy` lifts the protection), the new one boots, mounts `/data`, keeps the certificate and starts.
   Clients retry while it's down (a laptop collector queues).
4. Health check. If the bootstrap failed (`/var/log/server-init.log`) on a transient download, re-run it:
   `cloud-init single --name scripts_user --frequency always` (idempotent).

### Instance lost

- Host failure: the `system-status` alarm recovers it (same ID, IP, volume); `instance-status` reboots it.
- Terminated: the volume is intact; `terraform apply` creates a new instance and attaches it.

### Data volume lost or corrupt

Traces and logs already flushed to S3 are safe; the volume holds Grafana's database, the metrics and the
unflushed WALs. Restore the latest DLM snapshot (RPO ≤ 24 h):

```bash
touch /data/.hold; systemctl stop agent-otel-watchdog.timer tempo loki prometheus otelcol grafana   # if alive
aws ec2 describe-snapshots --owner-ids self --filters Name=tag:Name,Values=agent-otel-us-east-1-data \
  Name=status,Values=completed --query 'reverse(sort_by(Snapshots,&StartTime))[:5].[SnapshotId,StartTime]' --output text
NEWVOL=$(aws ec2 create-volume --availability-zone us-east-1a --snapshot-id snap-… --volume-type gp3 --encrypted \
  --query VolumeId --output text) && aws ec2 wait volume-available --volume-ids "$NEWVOL"
terraform state rm aws_ebs_volume.data
terraform import aws_ebs_volume.data "$NEWVOL"
terraform plan -out restore.tfplan     # volume tags in place; instance, attachment, EIP association replaced
terraform apply restore.tfplan
```
Then untag the old volume so DLM stops snapshotting it
(`aws ec2 delete-tags --resources <OLDVOL> --tags Key=agent-otel-us-east-1-snapshot`). With no snapshot at all,
`terraform state rm aws_ebs_volume.data && terraform apply` starts from a blank volume (Grafana users and
dashboards and the metrics are lost; traces and logs in S3 stay queryable).

### Image upgrade

Resolve the index digest (`docker buildx imagetools inspect <repo>:<tag>`), update `images` in a PR, then
follow the planned replacement. Read the release notes first: Tempo, Loki and Grafana migrate their storage
or database forward, and the manual snapshot is the rollback point.

### Grow the data disk

Raise `data_volume_size_gb` and apply (in place), then `resize2fs` on the instance (the bootstrap also does it
on the next replacement).

### Certificates

Renewed by `certbot.timer` (webroot, nginx reload hook); stored on `/data`, so a replacement doesn't re-issue.
`CertDaysLeft` alarms under 14 days (and reads 0 until the A record exists).

### Decommission

Take an EBS snapshot; in a reviewed PR remove the `prevent_destroy`s and `disable_api_termination`, decide
whether the buckets are kept; `terraform destroy`; delete the DLM snapshots by tag.
