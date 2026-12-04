# Whale options flow (flow.py / flow_handler.py) from Schwab option chains.
# Same image and role as the screener; image_config picks the handler. Runs
# twice each weekday: a scan after the close, then a confirm the next morning
# once open interest has updated. Emails go to the GEX alert subscribers.
#
# Schwab credentials are Secrets Manager secrets made by hand, not Terraform,
# so they stay out of state: schwab/api (app key/secret) and schwab/tokens
# (written by schwab_login.py).

resource "aws_lambda_function" "flow" {
  function_name = "${local.prefix}-whale-flow"
  description   = "Big opening options positions (volume >> OI, confirmed by next-day OI), emailed each morning"
  role          = aws_iam_role.stock_screener_lambda.arn
  package_type  = "Image"
  image_uri     = "${aws_ecr_repository.stock_screener.repository_url}:latest"

  image_config {
    command = ["flow_handler.lambda_handler"]
  }

  # ~520 option chains at Schwab's ~120 calls/minute: about 5 minutes.
  timeout     = 900
  memory_size = 1024

  environment {
    variables = {
      RESULTS_BUCKET      = var.website_bucket
      FLOW_KEY            = var.flow_key
      ALERT_TOPIC_ARN     = aws_sns_topic.gex_alerts.arn
      SES_FROM            = "Whale Flow <alerts@${var.ses_domain}>"
      SCHWAB_API_SECRET   = local.schwab_api_secret
      SCHWAB_TOKEN_SECRET = local.schwab_token_secret
    }
  }

  tags = local.tags

  lifecycle {
    ignore_changes = [image_uri] # code deploys update this via `aws lambda update-function-code`
  }
}

resource "aws_cloudwatch_event_rule" "flow_scan" {
  name                = "${local.prefix}-whale-flow-scan"
  description         = "Whale flow: find candidates after the close"
  schedule_expression = var.flow_scan_schedule_expression
  tags                = local.tags
}

resource "aws_cloudwatch_event_target" "flow_scan" {
  rule      = aws_cloudwatch_event_rule.flow_scan.name
  target_id = "whale-flow-scan"
  arn       = aws_lambda_function.flow.arn
  input     = jsonencode({ mode = "scan" })
}

resource "aws_cloudwatch_event_rule" "flow_confirm" {
  name                = "${local.prefix}-whale-flow-confirm"
  description         = "Whale flow: confirm candidates with next-morning open interest and email"
  schedule_expression = var.flow_confirm_schedule_expression
  tags                = local.tags
}

resource "aws_cloudwatch_event_target" "flow_confirm" {
  rule      = aws_cloudwatch_event_rule.flow_confirm.name
  target_id = "whale-flow-confirm"
  arn       = aws_lambda_function.flow.arn
  input     = jsonencode({ mode = "confirm" })
}

resource "aws_lambda_permission" "flow_scan_allow_eventbridge" {
  statement_id  = "AllowScanFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.flow.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.flow_scan.arn
}

resource "aws_lambda_permission" "flow_confirm_allow_eventbridge" {
  statement_id  = "AllowConfirmFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.flow.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.flow_confirm.arn
}
