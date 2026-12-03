# The exercise page ("Conquer the Flag"), served at /conquer-the-flag/. It is public and holds no secrets:
# a candidate's keys come from /conquer-the-flag/me.json, behind their login. The server copies the page
# from this bucket every 5 minutes, so changing it doesn't replace the instance.
resource "aws_s3_bucket" "site" {
  bucket = "${local.name}-site-${data.aws_caller_identity.current.account_id}"
  tags   = local.tags
}

resource "aws_s3_bucket_public_access_block" "site" {
  bucket                  = aws_s3_bucket.site.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_object" "site_index" {
  bucket       = aws_s3_bucket.site.id
  key          = "index.html"
  source       = "${path.module}/site/index.html"
  etag         = filemd5("${path.module}/site/index.html")
  content_type = "text/html; charset=utf-8"
}

resource "aws_s3_object" "site_manage" {
  bucket       = aws_s3_bucket.site.id
  key          = "manage.html"
  source       = "${path.module}/site/manage.html"
  etag         = filemd5("${path.module}/site/manage.html")
  content_type = "text/html; charset=utf-8"
}

resource "aws_s3_object" "site_app" {
  bucket       = aws_s3_bucket.site.id
  key          = "app.py"
  source       = "${path.module}/site/app.py"
  etag         = filemd5("${path.module}/site/app.py")
  content_type = "text/x-python"
}

# What candidates upload is kept for 90 days.
resource "aws_s3_bucket_lifecycle_configuration" "site" {
  bucket = aws_s3_bucket.site.id
  rule {
    id     = "uploads"
    status = "Enabled"
    filter { prefix = "uploads/" }
    expiration { days = 90 }
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "site" {
  bucket = aws_s3_bucket.site.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}
