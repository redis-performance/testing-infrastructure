variable "region" {
  default = "us-east-1"
}

variable "setup_name" {
  description = "Name of the server and prefix of its resources (buckets, IAM roles, SSM paths, log groups): fixed once applied"
  default     = "agent-otel-us-east-1"
}

variable "environment" {
  description = "Cost tag"
  default     = "performance-cto"
}

variable "github_actor" {
  description = "The name of the person or app that initiated the deployment (owner tag). Applied by hand, so it defaults to the owner's account-wide tag value."
  default     = "filipe_oliveira"
}

variable "github_repo" {
  default = "redis-performance/testing-infrastructure"
}

variable "github_sha" {
  default = "N/A"
}

# The data EBS volume can't move between AZs, so the instance and the volume are pinned to one.
variable "availability_zone" {
  default = "us-east-1a"
}

variable "instance_type" {
  default = "m7i.large"
}

# Ubuntu 26.04 LTS amd64 (Canonical ubuntu-resolute-26.04-amd64-server-20260916), as ultra-pyroscope.
# Pinned: an AMI change replaces the instance (the data volume and the certificates survive it).
variable "instance_ami" {
  default = "ami-09b09d2491cd88154"
}

variable "root_volume_size_gb" {
  default = 30
}

variable "data_volume_size_gb" {
  default = 50
}

# Pinned by index digest (docker buildx imagetools inspect <image>:<tag>).
variable "images" {
  description = "Container images, pinned by digest"
  type        = map(string)
  default = {
    otelcol    = "otel/opentelemetry-collector-contrib:0.166.0@sha256:3e18fe04181de50bdd72e23ad4a4d6214b54351e63d496f1c58127cc4541ad7f"
    tempo      = "grafana/tempo:3.1.1@sha256:64e2fbd56d9c2b3412a4b430a58ea59e91a670b1e75f920a0c702213ad145044"
    loki       = "grafana/loki:3.7.11@sha256:4c86f2ad5003304c8da84d29da2279b04eb999d716f8089c88e4fa4a44b0781e"
    prometheus = "prom/prometheus:v3.16.0@sha256:e04987641b57704f408e31f6373ba4138ecf27cb4a165d24aabb6c38fddd0f06"
    grafana    = "grafana/grafana:13.3.2@sha256:81556409ba48b2b922e0adb69a2511337d8ba7578f11962eefa6149a2d815101"
  }
  validation {
    condition = (
      length(setsubtract(["otelcol", "tempo", "loki", "prometheus", "grafana"], keys(var.images))) == 0 &&
      alltrue([for i in values(var.images) : can(regex("^[a-z0-9./-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$", i))])
    )
    error_message = "images needs otelcol, tempo, loki, prometheus and grafana, each as <repo>:<tag>@sha256:<digest>."
  }
}

variable "hostname" {
  description = "Public name (OTLP ingest only); an A record for the EIP in the cto.redislabs.com zone (CTO account), created outside this module"
  default     = "otel.cto.redislabs.com"
}

variable "acme_email" {
  description = "Let's Encrypt account email for expiry notices; empty registers without one (the watchdog alarms 14 days before expiry)"
  default     = ""
}

# nginx.org stable, from its signed apt repository; Ubuntu's own nginx lags.
variable "nginx_channel" {
  description = "nginx.org package channel: \"stable\" or \"mainline\""
  default     = "stable"
  validation {
    condition     = contains(["stable", "mainline"], var.nginx_channel)
    error_message = "nginx_channel must be stable or mainline."
  }
}

# Each source pushes with its own users (<source>-1/2, from the SSM parameter htpasswd/<source>), and the
# collector stamps agent.source=<source> on everything it receives from them.
variable "sources" {
  description = "Telemetry sources, each with its own push users"
  type        = list(string)
  default     = ["claude", "codex", "orca"]
  validation {
    condition     = length(var.sources) > 0 && alltrue([for s in var.sources : can(regex("^[a-z][a-z0-9]{1,15}$", s))])
    error_message = "sources must be short lowercase names (letters, digits)."
  }
}

variable "traces_retention" {
  description = "How long Tempo keeps traces (Go duration)"
  default     = "8760h"
}

variable "logs_retention" {
  description = "How long Loki keeps logs (Go duration, a multiple of 24h)"
  default     = "8760h"
}

variable "metrics_retention" {
  description = "How long Prometheus keeps metrics (on the data volume)"
  default     = "400d"
}

variable "alarm_email" {
  description = "Email subscribed to the alarm topic; empty for none"
  default     = ""
}

variable "log_retention_days" {
  default = 30
}
