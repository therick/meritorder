# Postgres (the record: people, keys, config, the ledger) and Redis (sessions, counters, GPU state), both private to the
# VPC, reachable only from the cluster's nodes, and encrypted in transit and at rest.

resource "aws_security_group" "data" {
  name_prefix = "${var.name}-data-"
  description = "Postgres and Redis, from the EKS cluster only"
  vpc_id      = module.vpc.vpc_id

  lifecycle { create_before_destroy = true }
}

resource "aws_vpc_security_group_ingress_rule" "postgres" {
  security_group_id            = aws_security_group.data.id
  referenced_security_group_id = module.eks.cluster_primary_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  description                  = "Postgres from EKS Auto Mode nodes"
}

resource "aws_vpc_security_group_ingress_rule" "redis" {
  security_group_id            = aws_security_group.data.id
  referenced_security_group_id = module.eks.cluster_primary_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 6379
  to_port                      = 6379
  description                  = "Redis from EKS Auto Mode nodes"
}

# ------------------------------------------------------------------ Postgres

resource "aws_db_subnet_group" "this" {
  name       = var.name
  subnet_ids = module.vpc.private_subnets
}

resource "aws_db_instance" "this" {
  identifier     = var.name
  engine         = "postgres"
  engine_version = var.postgres_version
  instance_class = var.db_instance_class

  db_name  = "meritorder"
  username = "meritorder"
  password = random_password.db.result

  allocated_storage     = var.db_storage_gb
  max_allocated_storage = var.db_max_storage_gb
  storage_type          = "gp3"
  storage_encrypted     = true

  multi_az               = var.db_multi_az
  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [aws_security_group.data.id]
  publicly_accessible    = false

  backup_retention_period      = 14
  copy_tags_to_snapshot        = true
  deletion_protection          = var.db_deletion_protection
  skip_final_snapshot          = false
  final_snapshot_identifier    = "${var.name}-final"
  auto_minor_version_upgrade   = true
  performance_insights_enabled = true
  apply_immediately            = false
}

# ------------------------------------------------------------------ Redis (Valkey)

resource "aws_elasticache_subnet_group" "this" {
  name       = var.name
  subnet_ids = module.vpc.private_subnets
}

resource "aws_elasticache_replication_group" "this" {
  replication_group_id = var.name
  description          = "Merit Order sessions, counters and GPU state"
  engine               = "valkey"
  engine_version       = var.valkey_version
  node_type            = var.cache_node_type
  port                 = 6379

  num_cache_clusters         = 1 + var.cache_replicas
  automatic_failover_enabled = var.cache_replicas > 0
  multi_az_enabled           = var.cache_replicas > 0

  subnet_group_name  = aws_elasticache_subnet_group.this.name
  security_group_ids = [aws_security_group.data.id]

  transit_encryption_enabled = true
  at_rest_encryption_enabled = true
  auth_token                 = random_password.redis.result

  # Nothing on disk: Postgres is the record, and an empty Redis rebuilds its counters from the ledger. A snapshot restored
  # later would hold stale counters (docs/guides/deployment.md, "Redis").
  snapshot_retention_limit = 0
  apply_immediately        = false
}
