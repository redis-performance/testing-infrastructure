# aurora-topdown-perf-analysis-us-east-1

Aurora PostgreSQL cluster `topdown-perf-analysis-db` (Benchmarks account, us-east-1): the fleet's
Top-Down (TMA) runs, the per-run benchmark export, and the shared topdown MCP server's runs.

## Logins

Nothing connects as the master user. Each consumer has its own role, and its DSN is an SSM SecureString:

| role | database | rights | DSN parameter |
|---|---|---|---|
| `topdown_app` | `topdown` | owns the tables (the fleet profiler's collector and its MCP server) | `/aurora-topdown-perf-analysis-us-east-1/dsn/topdown_app` |
| `search_app` | `search` | owns the tables (the redisbench-admin per-run exporter) | `/aurora-topdown-perf-analysis-us-east-1/dsn/search_app` |
| `grafana_ro` | `search`, `topdown` | `SELECT` only, read-only transactions (Grafana datasources) | `/aurora-topdown-perf-analysis-us-east-1/dsn/grafana_ro` |
| `topdown_shared` | `topdown_shared` | owns its own database (`terraform/topdown-mcp-us-east-1`) | `/topdown-mcp-us-east-1/dsn` |

```bash
aws ssm get-parameter --profile bench --region us-east-1 --with-decryption \
  --name /aurora-topdown-perf-analysis-us-east-1/dsn/topdown_app --query Parameter.Value --output text
```

## The master password

`manage_master_user_password = true`: RDS keeps the master password in Secrets Manager and rotates it.
For administration, read it from the secret named in
`aws rds describe-db-clusters --db-cluster-identifier topdown-perf-analysis-db --query 'DBClusters[0].MasterUserSecret.SecretArn'`.

Applying this change replaces the previous master password, which was committed to this repository and
must be considered public. **Before applying**, move every consumer that still uses the master login to its
own role above; after the apply the old password stops working.
