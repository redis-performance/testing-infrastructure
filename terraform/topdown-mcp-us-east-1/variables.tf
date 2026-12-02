variable "region" {
  default = "us-east-1"
}

variable "setup_name" {
  description = "Name of the server and prefix of its resources (IAM role, SSM paths, log groups): fixed once applied"
  default     = "topdown-mcp-us-east-1"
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

# The certificate volume can't move between AZs, so the instance and the volume are pinned to one.
variable "availability_zone" {
  default = "us-east-1a"
}

# The server only answers queries and stores pushed runs; the runs themselves live in PostgreSQL.
variable "instance_type" {
  default = "t3.small"
}

# Ubuntu 26.04 LTS amd64 (Canonical ubuntu-resolute-26.04-amd64-server-20260916), as ultra-pyroscope-us-east-1.
# Pinned: an AMI change replaces the instance (the certificates survive it on their volume).
variable "instance_ami" {
  default = "ami-09b09d2491cd88154"
}

variable "root_volume_size_gb" {
  default = 20
}

variable "certificate_volume_size_gb" {
  default = 1
}

variable "topdown_requirement" {
  description = "pip requirement for topdown-profiler with its PostgreSQL driver, pinned to a release or a commit. It needs import_topdown_run, TOPDOWN_MCP_PROFILE and TOPDOWN_MCP_TENANT_HEADER."
  type        = string
  validation {
    condition     = can(regex("(==[0-9][0-9a-z.]*|@[0-9a-f]{40})$", var.topdown_requirement))
    error_message = "topdown_requirement must end in ==<version> or @<40-hex commit>."
  }
}

variable "hostname" {
  description = "Public name; an A record for the EIP in the cto.redislabs.com zone (CTO account), created outside this module"
  default     = "topdown.cto.redislabs.com"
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

# One tenant per agent workspace. Each gets the users <tenant>-1 and <tenant>-2 (two, so a rotation can
# overlap), from the SSM parameter htpasswd/<tenant>. nginx maps the user to its tenant and the server
# labels every pushed run with it; reads are not separated by tenant.
variable "tenants" {
  description = "Tenants, each with its own users"
  type        = list(string)
  default     = ["hdr", "ffc", "tdigest"]
  validation {
    condition     = length(var.tenants) > 0 && alltrue([for t in var.tenants : can(regex("^[a-z][a-z0-9]{1,15}$", t))])
    error_message = "tenants must be short lowercase names (letters, digits)."
  }
}

# The MCP SDK refuses a request body over 4 MiB itself (about 35,000 samples in one pushed run), so a
# larger limit here would only move the refusal.
variable "max_body_mb" {
  description = "Largest request nginx accepts, in MiB: a pushed run is one JSON document"
  default     = 4
}

variable "alarm_email" {
  description = "Email subscribed to the alarm topic; empty for none"
  default     = ""
}

variable "log_retention_days" {
  default = 30
}

variable "boto3_version" {
  description = "boto3 release the exercise API runs with"
  default     = "1.35.99"
}
