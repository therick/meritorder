# Pod identities (EKS Pod Identity, built into Auto Mode): each workload's service account gets one role, with no keys
# and no annotations on the pods.

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  account   = data.aws_caller_identity.current.account_id
  partition = data.aws_partition.current.partition

  # Who assumes each role: the namespace and service account its pods run as.
  pod_roles = {
    external-secrets = { namespace = "external-secrets", service_account = "external-secrets" }
    external-dns     = { namespace = "external-dns", service_account = "external-dns" }
    meritorder       = { namespace = "meritorder", service_account = "meritorder" } # the gateways and the worker
  }
}

data "aws_iam_policy_document" "pod_trust" {
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "pod" {
  for_each           = local.pod_roles
  name               = "${var.name}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.pod_trust.json
}

resource "aws_eks_pod_identity_association" "pod" {
  for_each        = local.pod_roles
  cluster_name    = module.eks.cluster_name
  namespace       = each.value.namespace
  service_account = each.value.service_account
  role_arn        = aws_iam_role.pod[each.key].arn
}

# ------------------------------------------------------------------ External Secrets: read the two secrets, nothing else

data "aws_iam_policy_document" "external_secrets" {
  statement {
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [aws_secretsmanager_secret.generated.arn, aws_secretsmanager_secret.providers.arn]
  }
}

resource "aws_iam_role_policy" "external_secrets" {
  role   = aws_iam_role.pod["external-secrets"].id
  policy = data.aws_iam_policy_document.external_secrets.json
}

# ------------------------------------------------------------------ ExternalDNS: the gateway's record in the one zone

data "aws_route53_zone" "this" {
  name         = var.zone_name
  private_zone = false
}

data "aws_iam_policy_document" "external_dns" {
  statement {
    actions   = ["route53:ChangeResourceRecordSets", "route53:ListResourceRecordSets", "route53:ListTagsForResources"]
    resources = [data.aws_route53_zone.this.arn]
  }
  statement {
    actions   = ["route53:ListHostedZones"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "external_dns" {
  role   = aws_iam_role.pod["external-dns"].id
  policy = data.aws_iam_policy_document.external_dns.json
}

# ------------------------------------------------------------------ Merit Order: Claude on Bedrock without a key

# The bedrock-mantle endpoint (the shipped `bedrock` backend) is its own IAM service; bedrock-runtime (the shipped
# `bedrock-runtime` backend) is Bedrock's own, where a call through an inference profile needs the profile and the model in
# every region it can run in. Not yet checked live: the account's Claude quota is 0 (docs/reference/live-checks.md). Batches on Bedrock need more: docs/guides/deployment.md, "Secrets".
data "aws_iam_policy_document" "bedrock" {
  statement {
    actions = [
      "bedrock-mantle:CreateInference",
      "bedrock-mantle:CountTokens",
      "bedrock-mantle:GetModel",
      "bedrock-mantle:ListModels",
    ]
    resources = ["arn:${local.partition}:bedrock-mantle:${var.region}:${local.account}:project/*"]
  }
  statement {
    actions = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = [
      "arn:${local.partition}:bedrock:${var.region}:${local.account}:inference-profile/*.anthropic.claude-*",
      "arn:${local.partition}:bedrock:*::foundation-model/anthropic.claude-*",
      "arn:${local.partition}:bedrock:::foundation-model/anthropic.claude-*", # global profiles name no region
    ]
  }
}

resource "aws_iam_role_policy" "bedrock" {
  count  = var.bedrock ? 1 : 0
  role   = aws_iam_role.pod["meritorder"].id
  policy = data.aws_iam_policy_document.bedrock.json
}
