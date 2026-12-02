output "public_ip" {
  description = "Create the A record for the hostname -> this IP (cto.redislabs.com zone, CTO account)"
  value       = aws_eip.server.public_ip
}

output "url" {
  description = "The MCP endpoint (streamable HTTP)"
  value       = "https://${var.hostname}/mcp"
}

output "instance_id" {
  value = aws_instance.server.id
}

output "credential_parameters" {
  description = "SSM SecureString parameters to create before the server can authenticate anyone (htpasswd lines)"
  value       = [for t in var.tenants : "/${local.name}/htpasswd/${t}"]
}

output "dsn_parameter" {
  description = "SSM SecureString parameter holding the PostgreSQL DSN the server stores runs in"
  value       = "/${local.name}/dsn"
}

output "alarm_topic_arn" {
  value = aws_sns_topic.alarms.arn
}
