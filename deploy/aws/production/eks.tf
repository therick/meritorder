# EKS Auto Mode: AWS runs the nodes (sized and replaced as pods need them), the load balancer controller, storage and
# Pod Identity. No node groups, cluster autoscaler or load balancer controller to install or upgrade.
module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 21.0"

  name               = var.name
  kubernetes_version = var.kubernetes_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  endpoint_public_access       = true
  endpoint_public_access_cidrs = var.api_public_cidrs

  # Whoever applies this is the cluster's first admin. Add others with access entries.
  enable_cluster_creator_admin_permissions = true

  compute_config = {
    enabled    = true
    node_pools = ["general-purpose", "system"]
  }
}
