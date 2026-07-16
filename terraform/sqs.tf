resource "aws_sqs_queue" "process_dlq" {
  name                      = "${var.project_name}-process-dlq"
  message_retention_seconds = 1209600 # 14 days
}

resource "aws_sqs_queue" "process" {
  name                       = "${var.project_name}-process"
  visibility_timeout_seconds = 300 # >= process Lambda timeout
  message_retention_seconds  = 345600 # 4 days

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.process_dlq.arn
    maxReceiveCount      = 3
  })
}
