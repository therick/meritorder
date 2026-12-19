data "aws_availability_zones" "available" {
  state = "available"
  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, 3)
}

# Three zones. The load balancer sits in the public subnets; the nodes, the database and Redis in the private ones, which
# reach providers through NAT.
module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 6.0"

  name = var.name
  cidr = var.vpc_cidr
  azs  = local.azs

  public_subnets  = [for i in range(3) : cidrsubnet(var.vpc_cidr, 8, i)]
  private_subnets = [for i in range(3) : cidrsubnet(var.vpc_cidr, 4, i + 1)]

  enable_nat_gateway     = true
  single_nat_gateway     = var.one_nat_gateway
  one_nat_gateway_per_az = !var.one_nat_gateway

  enable_dns_hostnames = true
  enable_dns_support   = true

  # Where EKS Auto Mode puts load balancers.
  public_subnet_tags  = { "kubernetes.io/role/elb" = "1" }
  private_subnet_tags = { "kubernetes.io/role/internal-elb" = "1" }
}
