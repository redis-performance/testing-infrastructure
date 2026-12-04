locals {
  subnet_id = {
    "us-east-1a" = data.terraform_remote_state.us_east_1_common.outputs.subnet_us_east_1a_id
    "us-east-1b" = data.terraform_remote_state.us_east_1_common.outputs.subnet_us_east_1b_id
  }[var.availability_zone]
}

resource "aws_instance" "server" {
  ami                    = var.instance_ami
  instance_type          = var.instance_type
  subnet_id              = local.subnet_id
  vpc_security_group_ids = [aws_security_group.server.id]
  iam_instance_profile   = aws_iam_instance_profile.server.name
  # Protection against the console, the CLI and the repo's idle-VM watchdog; force_destroy lets Terraform
  # lift it when it replaces the instance (provider 6.x only does that with force_destroy).
  disable_api_termination = true
  force_destroy           = true

  # Tempo and Loki reach S3 with the instance role from host-network containers: hop limit 1 is enough.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    http_endpoint               = "enabled"
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = var.root_volume_size_gb
    encrypted   = true
    tags        = merge(local.tags, { Name = "${local.name}-root" })
  }

  # The bootstrap is idempotent and keeps nothing on the root disk that matters (the data volume and S3
  # hold the state), so a changed bootstrap or configuration replaces the instance.
  user_data_base64 = base64gzip(templatefile("${path.module}/server-init.sh.tftpl", {
    region             = var.region
    hostname           = var.hostname
    acme_email         = var.acme_email
    nginx_channel      = var.nginx_channel
    data_volume        = aws_ebs_volume.data.id
    ssm_prefix         = "/${local.name}"
    sources            = var.sources
    image_otelcol      = var.images["otelcol"]
    image_tempo        = var.images["tempo"]
    image_loki         = var.images["loki"]
    image_prometheus   = var.images["prometheus"]
    image_grafana      = var.images["grafana"]
    metrics_retention  = var.metrics_retention
    log_group_services = aws_cloudwatch_log_group.services.name
    log_group_nginx    = aws_cloudwatch_log_group.nginx.name
    log_group_system   = aws_cloudwatch_log_group.system.name
    otelcol_config = templatefile("${path.module}/config/otelcol.yaml.tftpl", {
      content_keys   = local.content_keys
      identity_keys  = local.identity_keys
      secret_pattern = local.secret_pattern
    })
    tempo_config = templatefile("${path.module}/config/tempo.yaml.tftpl", {
      bucket    = aws_s3_bucket.store["traces"].id
      region    = var.region
      retention = var.traces_retention
    })
    loki_config = templatefile("${path.module}/config/loki.yaml.tftpl", {
      bucket    = aws_s3_bucket.store["logs"].id
      region    = var.region
      retention = var.logs_retention
    })
    prometheus_config   = file("${path.module}/config/prometheus.yml")
    grafana_datasources = file("${path.module}/config/grafana-datasources.yaml")
  }))
  user_data_replace_on_change = true

  tags = local.tags

  # The first boot reads SSM and S3 with the role: let its policies exist first.
  depends_on = [aws_iam_role_policy.server, aws_iam_role_policy_attachment.ssm_core]
}

# Grafana's database (users, dashboards), Prometheus' TSDB, the Tempo and Loki WALs and the collector's
# queues, plus the TLS certificates. It survives instance replacement and is snapshotted daily.
resource "aws_ebs_volume" "data" {
  availability_zone = var.availability_zone
  size              = var.data_volume_size_gb
  type              = "gp3"
  encrypted         = true
  final_snapshot    = true
  tags              = merge(local.tags, { Name = "${local.name}-data", "${local.name}-snapshot" = "daily" })

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_volume_attachment" "data" {
  device_name                    = "/dev/sdf"
  volume_id                      = aws_ebs_volume.data.id
  instance_id                    = aws_instance.server.id
  stop_instance_before_detaching = true
}

resource "aws_dlm_lifecycle_policy" "data" {
  description        = "${local.name} data volume daily snapshots"
  execution_role_arn = aws_iam_role.dlm.arn
  state              = "ENABLED"
  tags               = local.tags

  policy_details {
    resource_types = ["VOLUME"]
    target_tags    = { "${local.name}-snapshot" = "daily" }

    schedule {
      name = "daily-14d"
      create_rule {
        interval      = 24
        interval_unit = "HOURS"
        times         = ["04:00"]
      }
      retain_rule {
        count = 14
      }
      # Not the target tag: a volume restored from a snapshot with its tags would be snapshotted twice.
      copy_tags   = false
      tags_to_add = merge(local.tags, { Name = "${local.name}-data" })
    }
  }
}
