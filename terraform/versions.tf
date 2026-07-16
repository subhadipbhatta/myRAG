terraform {
  required_version = ">= 1.7.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      # S3 Vectors resources (aws_s3vectors_vector_bucket / aws_s3vectors_index)
      # require a recent provider version. Verify against the current
      # registry page before applying: as of writing this needs >= 6.24.0.
      version = ">= 6.24.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = ">= 2.4.0"
    }
    random = {
      source  = "hashicorp/random"
      version = ">= 3.6.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}
