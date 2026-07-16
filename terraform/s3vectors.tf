resource "aws_s3vectors_vector_bucket" "main" {
  vector_bucket_name = "${var.project_name}-vectors-${random_id.suffix.hex}"
  force_destroy       = true

  encryption_configuration {
    sse_type = "AES256"
  }
}

resource "aws_s3vectors_index" "chunks" {
  vector_bucket_name = aws_s3vectors_vector_bucket.main.vector_bucket_name
  index_name         = "${var.project_name}-chunks"
  data_type          = "float32"
  dimension          = var.embedding_dimension
  distance_metric    = "cosine"

  metadata_configuration {
    non_filterable_metadata_keys = ["chunk_text"]
  }
}
