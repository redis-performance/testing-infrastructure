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

  # The bootstrap is idempotent and the instance keeps no state that matters (the runs are in PostgreSQL,
  # the certificates on their own volume), so a changed bootstrap replaces the instance.
  user_data_base64 = base64gzip(templatefile("${path.module}/server-init.sh.tftpl", {
    region              = var.region
    hostname            = var.hostname
    acme_email          = var.acme_email
    nginx_channel       = var.nginx_channel
    certificate_volume  = aws_ebs_volume.certificates.id
    ssm_prefix          = "/${local.name}"
    tenants             = var.tenants
    topdown_requirement = var.topdown_requirement
    max_body_mb         = var.max_body_mb
    site_bucket         = aws_s3_bucket.site.bucket
    boto3_version       = var.boto3_version
    log_group_topdown   = aws_cloudwatch_log_group.topdown.name
    log_group_nginx     = aws_cloudwatch_log_group.nginx.name
    log_group_system    = aws_cloudwatch_log_group.system.name
  }))
  user_data_replace_on_change = true

  tags = local.tags

  # The first boot reads SSM with the role: let its policies exist first.
  depends_on = [aws_iam_role_policy.server, aws_iam_role_policy_attachment.ssm_core]
}

# The TLS certificates only, so a replaced instance keeps them (Let's Encrypt limits a name to 5 identical
# certificates a week). Nothing else is on it: losing it costs one new certificate.
resource "aws_ebs_volume" "certificates" {
  availability_zone = var.availability_zone
  size              = var.certificate_volume_size_gb
  type              = "gp3"
  encrypted         = true
  tags              = merge(local.tags, { Name = "${local.name}-certificates" })
}

resource "aws_volume_attachment" "certificates" {
  device_name                    = "/dev/sdf"
  volume_id                      = aws_ebs_volume.certificates.id
  instance_id                    = aws_instance.server.id
  stop_instance_before_detaching = true
}
