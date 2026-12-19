# Two secrets in Secrets Manager, synced into the cluster by External Secrets Operator as one Kubernetes Secret.
#
# - <name>/generated: made here (database and Redis URLs, the keys that must be the same on every pod). Its values are
#   in the Terraform state, which is why the state belongs in an encrypted bucket.
# - <name>/providers: provider API keys. Terraform makes it empty and never reads it again; you put the keys in with
#   the AWS CLI, so they never enter the state.

resource "random_password" "db" {
  length  = 40
  special = false
}

resource "random_password" "redis" {
  length  = 48
  special = false
}

resource "random_password" "key" {
  for_each = toset(["MERITORDER_BATCH_KEY", "MERITORDER_RESPONSES_KEY", "MERITORDER_AUTH_KEY", "MERITORDER_METRICS_TOKEN"])
  length   = 48
  special  = false
}

resource "aws_secretsmanager_secret" "generated" {
  name                    = "${var.name}/generated"
  description             = "Merit Order: database and Redis URLs and shared keys (managed by Terraform)"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "generated" {
  secret_id = aws_secretsmanager_secret.generated.id
  secret_string = jsonencode(merge(
    { for k, p in random_password.key : k => p.result },
    {
      # RDS requires TLS. sslmode=require encrypts; verify-full also needs the RDS CA bundle in the image.
      MERITORDER_DATABASE_URL = "postgresql://${aws_db_instance.this.username}:${random_password.db.result}@${aws_db_instance.this.address}:${aws_db_instance.this.port}/${aws_db_instance.this.db_name}?sslmode=require"
      MERITORDER_REDIS_URL    = "rediss://:${random_password.redis.result}@${aws_elasticache_replication_group.this.primary_endpoint_address}:6379/0"
    },
  ))
}

resource "aws_secretsmanager_secret" "providers" {
  name                    = "${var.name}/providers"
  description             = "Merit Order: provider API keys (set with the AWS CLI, not Terraform)"
  recovery_window_in_days = 7
}

# An empty JSON object, so the sync works before any key is added. Later values are yours: Terraform ignores them.
resource "aws_secretsmanager_secret_version" "providers" {
  secret_id     = aws_secretsmanager_secret.providers.id
  secret_string = "{}"

  lifecycle { ignore_changes = [secret_string] }
}
