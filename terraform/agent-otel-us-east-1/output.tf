output "public_ip" {
  description = "Create the A record for the hostname -> this IP (cto.redislabs.com zone, CTO account)"
  value       = aws_eip.server.public_ip
}

output "otlp_endpoint" {
  description = "OTEL_EXPORTER_OTLP_ENDPOINT for OTLP/HTTP clients (push credentials required)"
  value       = "https://${var.hostname}"
}

output "instance_id" {
  value = aws_instance.server.id
}

output "buckets" {
  value = { for k, b in aws_s3_bucket.store : k => b.id }
}

output "ssm_parameters" {
  description = "SSM SecureString parameters to create out of band: one htpasswd parameter per source, and the Grafana admin password"
  value       = concat([for s in var.sources : "/${local.name}/htpasswd/${s}"], ["/${local.name}/grafana-admin-password"])
}

output "grafana_tunnel" {
  description = "Grafana is only reachable through SSM port forwarding; then open http://localhost:13000"
  value       = "aws ssm start-session --region ${var.region} --target ${aws_instance.server.id} --document-name AWS-StartPortForwardingSession --parameters portNumber=3000,localPortNumber=13000"
}

output "alarm_topic_arn" {
  value = aws_sns_topic.alarms.arn
}
