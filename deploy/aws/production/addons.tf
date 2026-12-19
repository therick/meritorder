# What the cluster needs beside Auto Mode: secrets synced from Secrets Manager, pods rolled when they change, CPU
# metrics for the gateways' autoscaler, and the gateway's DNS record. Versions are pinned; Renovate can raise them.

resource "helm_release" "external_secrets" {
  name             = "external-secrets"
  namespace        = "external-secrets"
  create_namespace = true
  repository       = "https://charts.external-secrets.io"
  chart            = "external-secrets"
  version          = "3.0.0"
  wait             = true

  values = [yamlencode({ installCRDs = true, serviceAccount = { name = "external-secrets" } })]

  depends_on = [aws_eks_pod_identity_association.pod]
}

resource "helm_release" "reloader" {
  name             = "reloader"
  namespace        = "reloader"
  create_namespace = true
  repository       = "https://stakater.github.io/stakater-charts"
  chart            = "reloader"
  version          = "2.2.21"

  depends_on = [module.eks]
}

resource "helm_release" "metrics_server" {
  name       = "metrics-server"
  namespace  = "kube-system"
  repository = "https://kubernetes-sigs.github.io/metrics-server/"
  chart      = "metrics-server"
  version    = "3.14.0"

  depends_on = [module.eks]
}

resource "helm_release" "external_dns" {
  name             = "external-dns"
  namespace        = "external-dns"
  create_namespace = true
  repository       = "https://kubernetes-sigs.github.io/external-dns/"
  chart            = "external-dns"
  version          = "1.24.0"

  values = [yamlencode({
    provider       = { name = "aws" }
    env            = [{ name = "AWS_DEFAULT_REGION", value = var.region }]
    serviceAccount = { name = "external-dns" }
    sources        = ["ingress"]
    domainFilters  = [var.zone_name]
    policy         = "upsert-only" # never deletes a record it didn't make; delete the gateway's by hand when you remove it
    txtOwnerId     = var.name
  })]

  depends_on = [aws_eks_pod_identity_association.pod]
}

# The ALB IngressClass for Auto Mode, and the store External Secrets reads from: kept in a small local chart so they're
# applied after the CRDs they use exist.
resource "helm_release" "platform" {
  name      = "platform"
  namespace = "kube-system"
  chart     = "${path.module}/platform"

  values = [yamlencode({ region = var.region })]

  depends_on = [helm_release.external_secrets]
}

# ------------------------------------------------------------------ the gateway's certificate

resource "aws_acm_certificate" "gateway" {
  domain_name       = var.domain
  validation_method = "DNS"

  lifecycle { create_before_destroy = true }
}

resource "aws_route53_record" "gateway_validation" {
  for_each = { for o in aws_acm_certificate.gateway.domain_validation_options : o.domain_name => o }

  zone_id         = data.aws_route53_zone.this.zone_id
  name            = each.value.resource_record_name
  type            = each.value.resource_record_type
  records         = [each.value.resource_record_value]
  ttl             = 300
  allow_overwrite = true
}

resource "aws_acm_certificate_validation" "gateway" {
  certificate_arn         = aws_acm_certificate.gateway.arn
  validation_record_fqdns = [for r in aws_route53_record.gateway_validation : r.fqdn]
}
