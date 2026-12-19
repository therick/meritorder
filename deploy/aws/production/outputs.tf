output "url" {
  description = "The gateway, once ExternalDNS has written its record (a minute or two after the first apply)."
  value       = "https://${var.domain}"
}

output "cluster_name" {
  value = module.eks.cluster_name
}

output "kubeconfig_command" {
  description = "Point kubectl at the cluster."
  value       = "aws eks update-kubeconfig --name ${module.eks.cluster_name} --region ${var.region}${var.aws_profile == null ? "" : " --profile ${var.aws_profile}"}"
}

output "providers_secret" {
  description = "Put provider API keys here (a JSON object of environment variables); see the README."
  value       = aws_secretsmanager_secret.providers.name
}

output "database_endpoint" {
  value = aws_db_instance.this.address
}

output "redis_endpoint" {
  value = aws_elasticache_replication_group.this.primary_endpoint_address
}
