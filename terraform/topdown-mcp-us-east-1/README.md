# topdown-mcp-us-east-1

A shared [topdown-profiler](https://github.com/redis-performance/topdown-profiler) MCP server for the
agent workspaces: people collect a Top-Down (TMA) run on their own machine, push it here, and query and
compare each other's runs. Benchmarks account (726902207197), us-east-1. Built like
`ultra-pyroscope-us-east-1`, which does the same for sampling profiles.

| piece | what |
|---|---|
| EC2 `t3.small`, Ubuntu 26.04 | `topdown mcp-serve` (hosted profile, streamable HTTP on 127.0.0.1:8000, its own user, systemd-sandboxed) behind nginx (nginx.org stable) |
| `https://topdown.cto.redislabs.com/mcp` | the only way in: HTTP basic auth, one pair of users per tenant. Everything else is 403. |
| PostgreSQL | the runs. Not created here: the server reads its DSN from SSM (`/topdown-mcp-us-east-1/dsn`) and stays stopped without one. |
| EBS `…-certificates` (1 GiB, `/data`) | the TLS certificates only, so a replaced instance keeps them |
| S3 `…-site-<account>` (private) | the exercise page |
| CloudWatch | logs `/topdown-mcp-us-east-1/{topdown,nginx,system}`; alarms → SNS `…-alarms` (status checks with recover/reboot, disk, memory, `Ready`, certificate days left) |

About $20/month at list prices.

## What a caller can do

The server runs with `TOPDOWN_MCP_PROFILE=hosted`, which registers only the tools that are safe for a
remote caller: importing a run, and listing, querying and comparing runs. Nothing that starts a process on
this box or reads a path on it is registered, so nobody can profile the server or read its files.

- **Push:** `import_topdown_run` with a run exported by `topdown export` (or `export_topdown_run`) on the
  machine that collected it. nginx names the caller's tenant in `X-Topdown-Tenant` and the server labels
  the run `tenant=<tenant>`; a request that didn't come through nginx is refused.
- **Read:** every tenant can list and query every tenant's runs. The tenant is a label, not a wall.

## Apply

```bash
cd terraform/topdown-mcp-us-east-1
AWS_PROFILE=bench terraform init
AWS_PROFILE=bench terraform plan -var alarm_email=<you>@redis.com \
  -var 'topdown_requirement=topdown-profiler[postgresql]==<version>' -out p.tfplan
AWS_PROFILE=bench terraform apply p.tfplan
```

`topdown_requirement` has no default on purpose: it must name a release, or a commit
(`topdown-profiler[postgresql] @ git+https://github.com/redis-performance/topdown-profiler@<40-hex sha>`),
that has `import_topdown_run`, `TOPDOWN_MCP_PROFILE` and `TOPDOWN_MCP_TENANT_HEADER`. Changing it changes
the user-data, which replaces the instance. Without `alarm_email` the alarms notify nobody.

## Out of band, once

1. **DNS** (CTO account, zone `cto.redislabs.com`): an A record `topdown.cto.redislabs.com` →
   `terraform output -raw public_ip`, and a CAA record limiting issuance to Let's Encrypt:
   ```bash
   IP=$(AWS_PROFILE=bench terraform output -raw public_ip)
   ZONE=ZK1JLBV34DJVR      # cto.redislabs.com, public; check: aws route53 get-hosted-zone --profile <cto-profile> --id $ZONE
   aws route53 change-resource-record-sets --profile <cto-profile> --hosted-zone-id "$ZONE" --change-batch "$(jq -n --arg ip "$IP" '{Changes: [
     {Action: "CREATE", ResourceRecordSet: {Name: "topdown.cto.redislabs.com.", Type: "A", TTL: 300, ResourceRecords: [{Value: $ip}]}},
     {Action: "CREATE", ResourceRecordSet: {Name: "topdown.cto.redislabs.com.", Type: "CAA", TTL: 300,
       ResourceRecords: [{Value: "0 issue \"letsencrypt.org\""}, {Value: "0 issuewild \";\""}]}}]}')"
   ```
   The server gets its certificate within 10 minutes of the name resolving to it (it doesn't try before:
   failed validations are rate limited), then enables 443.
2. **The database.** A database and a role of its own, so this server can never touch other data on the
   same PostgreSQL. As the database administrator:
   ```sql
   CREATE ROLE topdown_shared LOGIN PASSWORD '<generated>';
   CREATE DATABASE topdown_shared OWNER topdown_shared;
   REVOKE ALL ON DATABASE topdown_shared FROM PUBLIC;
   ```
   The first connection creates the tables, which is why the role owns the database. Then the DSN, which
   the server picks up within 5 minutes:
   ```bash
   aws ssm put-parameter --profile bench --region us-east-1 --type SecureString \
     --name /topdown-mcp-us-east-1/dsn \
     --value 'postgresql://topdown_shared:<generated>@<host>:5432/topdown_shared?sslmode=require'
   ```
   Deleting the parameter stops the server.
3. **Credentials:** two users per tenant (`<tenant>-1`, `<tenant>-2`, so a rotation can overlap), as
   SHA-512 crypt htpasswd lines in one SSM SecureString parameter per tenant. The server reloads them every
   5 minutes; it accepts nothing but `<tenant>-1|2:$6$…` lines, keeps the current users on SSM errors, and
   drops a tenant's users when its parameter is deleted (revocation).
   ```bash
   P=$(openssl rand -base64 32)        # keep it in the password manager; it's what clients send
   aws ssm put-parameter --profile bench --region us-east-1 --type SecureString \
     --name /topdown-mcp-us-east-1/htpasswd/hdr --value "hdr-1:$(openssl passwd -6 "$P")"
   ```
   Tenants are listed in `tenants` (default `hdr`, `ffc`, `tdigest`). Adding one changes the user-data
   (planned replacement).

## Exercise candidates ("Conquer the Flag")

The same server hosts the exercise page and gives each candidate a login of their own.

| path | what |
|---|---|
| `/conquer-the-flag/` | The page: public, static, no secrets in it. Its source is `site/index.html`; Terraform uploads it to a private S3 bucket and the server copies it every 5 minutes, so changing the page doesn't replace the instance. |
| `site/give-the-agents-a-cluster-p99conf-2026.pdf` | The slides of the P99 CONF 2026 talk. Not served by the server: the page links to this file on GitHub. |
| `/conquer-the-flag/me.json` | Behind the candidate's login: their workspace, expiry date and their two API keys. Never cached. A tenant user gets 404. |
| `/mcp` | The candidate's login works here too. Their runs are labelled `tenant=c-<id>`, so what a candidate pushed can be listed by tenant. |

A candidate is one SSM SecureString parameter, `/topdown-mcp-us-east-1/candidates/<id>`, holding
`{workspace, htpasswd, expires, anthropic_api_key, openai_api_key}`. The server reloads them every 5
minutes, skips an invalid or expired one (logging the id only), and removes the login and the keys when
the parameter is deleted. The password is stored only as a SHA-512 crypt hash.

```bash
./candidate.sh add ana hdr 2026-12-12     # asks for the two API keys without echo; prints the login once
./candidate.sh list                       # ids, workspaces, expiry; no secrets
./candidate.sh remove ana
```

### The manager's page

`/conquer-the-flag/manage/` (source `site/manage.html`) is the same thing with a table: every candidate
with their email, workspace, expiry, first and last sign-in, what they copied from the page, their
executive summary and their uploaded transcripts, and forms to add, change and remove candidates. It needs
a manager login, `admin-1` or `admin-2`, kept like a tenant's users in the SSM parameter `htpasswd/admin`:

```bash
P=$(openssl rand -base64 24)
aws ssm put-parameter --profile bench --region us-east-1 --type SecureString --overwrite \
  --name /topdown-mcp-us-east-1/htpasswd/admin --value "admin-1:$(openssl passwd -6 "$P")"
```

Both pages talk to a small API (`site/app.py`, user `ctf`, 127.0.0.1:8001) through nginx, which
authenticates every request and names the user to it. The exercise has two challenges, each with its own
place to hand in on the page: challenge 1 (required, one of the three workspaces) and challenge 2 (bonus, a
workspace the candidate builds for a Redis-related project). Each takes a repository link, an executive
summary and transcripts; the manager's table shows them as C1 and C2. Challenge 2 is stored beside
challenge 1 with the suffix `.2` (`summary/<user>.2.md`, `uploads/<user>.2/`). It keeps what candidates produce in the site
bucket: `state/` (sign-ins and page events), `summary/` (the executive summary, Markdown) and `uploads/`
(agent transcripts, up to 300 MB a file and 1 GB a candidate, deleted after 90 days). The candidates'
page says what is recorded. The instance role may write only those prefixes and the `candidates/`
parameters. `site/` is copied from S3 every 5 minutes; a change to it doesn't replace the instance.

The API also publishes the current candidates' htpasswd lines (no keys) in the parameter
`shared/candidate-users`, which the profile server (`ultra-pyroscope-us-east-1`) reads together with
`htpasswd/admin`: there a candidate has a private tenant named after their user, and a manager reads any.

**Spend.** With an OpenAI admin key in the parameter `openai-admin-key`, and each candidate's OpenAI project
ID in their row, the manager's table shows what that project cost over the last 30 days (OpenAI's
organization costs API, cached 5 minutes). Without the key the column stays empty.

```bash
read -rsp "OpenAI admin key: " K; echo
aws ssm put-parameter --profile bench --region us-east-1 --type SecureString --overwrite \
  --name /topdown-mcp-us-east-1/openai-admin-key --value "$K"; unset K
```

Create the API keys yourself, one per candidate and provider, each with a spend cap, and delete them at
the provider when the candidate is done: removing a candidate here hides the keys but does not revoke
them. The keys are readable by anyone who has that candidate's password.

## Clients

Any MCP client that speaks streamable HTTP, with the header `Authorization: Basic <base64 of user:password>`:

```json
{ "mcpServers": { "topdown-shared": { "type": "http", "url": "https://topdown.cto.redislabs.com/mcp",
    "headers": { "Authorization": "Basic ${TOPDOWN_SHARED_BASIC}" } } } }
```

The agent workspaces wire this through their own launcher, which reads the credential from a private file
outside the repository.

## Teardown

`terraform destroy` fails on purpose: the EIP (the DNS record points at it) has `prevent_destroy`, and the
instance has termination protection. Remove the DNS records first, then lift both and destroy. The runs
are in PostgreSQL and are not touched.

## Runbook

Workstation setup (no SSH; SSM Session Manager):
```bash
export AWS_PROFILE=bench AWS_REGION=us-east-1
aws ssm start-session --target "$(terraform output -raw instance_id)"          # then: sudo -i
```

### Health (on the instance)

```bash
HOST=topdown.cto.redislabs.com
systemctl is-active topdown-mcp nginx topdown-credentials.timer topdown-watchdog.timer certbot.timer
curl -s --resolve $HOST:443:127.0.0.1 https://$HOST/healthz
tail -50 /var/log/topdown-mcp.log
tail -50 /var/log/server-init.log               # the bootstrap
journalctl -u topdown-credentials --since -1h   # why users or the DSN were kept or rejected
```

- **`topdown-mcp` inactive:** no DSN yet (`/etc/topdown/mcp.env` is empty until the SSM parameter exists),
  or the DSN is wrong (the log says so).
- **401 for a user that should work:** the tenant's parameter was rejected. It must hold only
  `<tenant>-1:` and `<tenant>-2:` lines with `$6$` hashes.
- **443 not listening:** the certificate isn't there yet; `/usr/local/sbin/topdown-tls` says why.
- **Bootstrap failed on a transient download:** re-run it with
  `cloud-init single --name scripts_user --frequency always` (idempotent).

### Planned replacement (user-data, topdown version, AMI, tenants)

`terraform plan -out r.tfplan`: expect only `-/+` on the instance, the volume attachment and the EIP
association, and in-place alarm updates. `terraform apply r.tfplan` takes about 5 minutes; the new instance
mounts the certificate volume and keeps the certificate. Nothing is lost: the runs are in PostgreSQL.

### Rotate a credential

Add `<tenant>-2` with a new password as a second line, move the clients, then remove the `<tenant>-1` line.
