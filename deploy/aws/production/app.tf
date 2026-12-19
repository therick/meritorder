# Merit Order itself, from this repository's chart, wired to what the stack made.

locals {
  app_values = {
    image = var.image_tag == "" ? {} : { tag = var.image_tag }

    # One Kubernetes Secret from both Secrets Manager secrets (secrets.tf). Reloader rolls the pods when it changes.
    externalSecret = {
      enabled         = true
      refreshInterval = "1h"
      secretStoreRef  = { kind = "ClusterSecretStore", name = "aws-secrets-manager" }
      dataFrom = [
        { extract = { key = aws_secretsmanager_secret.generated.name } },
        { extract = { key = aws_secretsmanager_secret.providers.name } },
      ]
    }
    secrets = { reloadOnChange = true }

    env = {
      AWS_REGION = var.region
      # The ALB connects from inside the VPC; trust its X-Forwarded-Proto and -For from there only, so links and MCP
      # sign-in say https (docs/guides/deployment.md, "Ingress and TLS").
      FORWARDED_ALLOW_IPS = var.vpc_cidr
    }

    configFiles = var.config_file == null ? {} : { "meritorder.yaml" = file(var.config_file) }

    gateway = {
      autoscaling = { enabled = true, minReplicas = var.gateway_min_replicas, maxReplicas = var.gateway_max_replicas }
    }

    # /metrics needs the generated token: the load balancer is public.
    metrics = { tokenKey = "MERITORDER_METRICS_TOKEN" }

    ingress = {
      enabled   = true
      className = "alb"
      host      = var.domain
      annotations = {
        "alb.ingress.kubernetes.io/target-type"      = "ip"
        "alb.ingress.kubernetes.io/listen-ports"     = jsonencode([{ HTTP = 80 }, { HTTPS = 443 }])
        "alb.ingress.kubernetes.io/ssl-redirect"     = "443"
        "alb.ingress.kubernetes.io/certificate-arn"  = aws_acm_certificate_validation.gateway.certificate_arn
        "alb.ingress.kubernetes.io/ssl-policy"       = "ELBSecurityPolicy-TLS13-1-2-2021-06"
        "alb.ingress.kubernetes.io/inbound-cidrs"    = join(",", var.gateway_public_cidrs)
        "alb.ingress.kubernetes.io/healthcheck-path" = "/readyz"
        # Long streams and WebSockets: an idle timeout well above uvicorn's 20 s pings, and a deregistration delay as
        # long as the gateway's shutdown (570 s), so a stopping pod's streams can finish.
        "alb.ingress.kubernetes.io/load-balancer-attributes" = "idle_timeout.timeout_seconds=900"
        "alb.ingress.kubernetes.io/target-group-attributes"  = "deregistration_delay.timeout_seconds=600"
      }
    }
  }
}

resource "helm_release" "meritorder" {
  name             = "meritorder"
  namespace        = "meritorder"
  create_namespace = true
  chart            = "${path.module}/../../../charts/meritorder"
  timeout          = 900 # the first install waits for the migration, the ALB and the pods

  values = [yamlencode(local.app_values)]

  depends_on = [
    helm_release.platform,
    helm_release.reloader,
    helm_release.metrics_server,
    helm_release.external_dns,
    aws_eks_pod_identity_association.pod,
    aws_iam_role_policy.bedrock,
    aws_secretsmanager_secret_version.generated,
    aws_secretsmanager_secret_version.providers,
    aws_vpc_security_group_ingress_rule.postgres,
    aws_vpc_security_group_ingress_rule.redis,
  ]
}
