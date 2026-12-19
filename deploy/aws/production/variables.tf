variable "region" {
  description = "The AWS region for everything in the stack."
  type        = string
  default     = "us-east-1"
}

variable "aws_profile" {
  description = "The AWS CLI profile to deploy with. null: the usual credential chain (AWS_PROFILE, SSO, a role)."
  type        = string
  default     = null
}

variable "name" {
  description = "Prefix for every resource's name; also the EKS cluster's name."
  type        = string
  default     = "meritorder"
}

variable "zone_name" {
  description = "An existing Route 53 public hosted zone, e.g. meritorder.dev."
  type        = string
}

variable "domain" {
  description = "The gateway's hostname, inside zone_name, e.g. gateway.meritorder.dev. Its certificate and DNS record are made here."
  type        = string
}

variable "kubernetes_version" {
  description = "EKS's Kubernetes version. Pick one in standard support: aws eks describe-cluster-versions."
  type        = string
  default     = "1.35"
}

variable "api_public_cidrs" {
  description = "Who may reach the Kubernetes API (kubectl, helm, this Terraform). Narrow it to your office or VPN."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "gateway_public_cidrs" {
  description = "Who may reach the gateway through the load balancer."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "vpc_cidr" {
  description = "The VPC's address range: three public and three private subnets are cut from it."
  type        = string
  default     = "10.40.0.0/16"
}

variable "one_nat_gateway" {
  description = "true: one NAT gateway for the VPC (about $33 a month; outbound traffic stops if its zone fails). false: one per zone."
  type        = bool
  default     = true
}

variable "postgres_version" {
  description = "RDS for PostgreSQL major version."
  type        = string
  default     = "17"
}

variable "db_instance_class" {
  description = "The database's size. db.t4g.medium carries a few hundred requests a second of ledger writes; watch CPU and move to db.m7g.large past that."
  type        = string
  default     = "db.t4g.medium"
}

variable "db_multi_az" {
  description = "A standby in a second zone that takes over in a minute or two. About doubles the database's cost."
  type        = bool
  default     = true
}

variable "db_storage_gb" {
  description = "The database's starting storage; it grows by itself up to db_max_storage_gb."
  type        = number
  default     = 50
}

variable "db_max_storage_gb" {
  type    = number
  default = 500
}

variable "db_deletion_protection" {
  description = "Refuse to delete the database. Turn it off (and apply) before terraform destroy."
  type        = bool
  default     = true
}

variable "valkey_version" {
  description = "ElastiCache for Valkey version (Redis 7 compatible; the gateway needs Redis 6.2 or newer)."
  type        = string
  default     = "8.1"
}

variable "cache_node_type" {
  type    = string
  default = "cache.t4g.small"
}

variable "cache_replicas" {
  description = "Read replicas in other zones; 1 or more turns on automatic failover. Losing Redis loses only sessions and counters (rebuilt from the ledger)."
  type        = number
  default     = 1
}

variable "image_tag" {
  description = "The ghcr.io/therick/meritorder tag. Empty: the chart's appVersion."
  type        = string
  default     = ""
}

variable "config_file" {
  description = "A meritorder.yaml to mount over the image's default. null: the image's own."
  type        = string
  default     = null
}

variable "gateway_min_replicas" {
  type    = number
  default = 2
}

variable "gateway_max_replicas" {
  type    = number
  default = 10
}

variable "bedrock" {
  description = "Let the gateway and worker call Claude on Bedrock with the pods' own identity (EKS Pod Identity), with no key."
  type        = bool
  default     = true
}

variable "tags" {
  description = "More tags for every resource."
  type        = map(string)
  default     = {}
}
