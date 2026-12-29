terraform {
  required_version = ">= 1.5.7"

  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 6.59" }
    helm   = { source = "hashicorp/helm", version = "~> 3.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }

  # The state holds the generated passwords and keys (see secrets.tf). Keep it in an encrypted, versioned S3 bucket
  # that only the people who deploy can read, not on a laptop:
  #
  # backend "s3" {
  #   bucket       = "<state bucket>"
  #   key          = "meritorder/production.tfstate"
  #   region       = "us-east-1"
  #   encrypt      = true
  #   use_lockfile = true # Terraform 1.10 or newer; on an older one, use a DynamoDB table (dynamodb_table)
  # }
}

provider "aws" {
  region  = var.region
  profile = var.aws_profile

  default_tags {
    tags = merge({ project = "meritorder", stack = var.name }, var.tags)
  }
}

locals {
  # The same credentials the aws provider uses, for the helm provider's `aws eks get-token`.
  eks_token_args = concat(
    ["eks", "get-token", "--cluster-name", module.eks.cluster_name, "--region", var.region],
    var.aws_profile == null ? [] : ["--profile", var.aws_profile],
  )
}

provider "helm" {
  kubernetes = {
    host                   = module.eks.cluster_endpoint
    cluster_ca_certificate = base64decode(module.eks.cluster_certificate_authority_data)
    exec = {
      api_version = "client.authentication.k8s.io/v1beta1"
      command     = "aws"
      args        = local.eks_token_args
    }
  }
}
