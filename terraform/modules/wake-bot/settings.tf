# The wake bot can request this one metadata check on the main host. No arbitrary shell document.
resource "aws_ssm_document" "settings_count" {
  name            = "${var.name}-settings-count"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Count unexpired host approval requests"
    parameters = {
      scope = { type = "String", allowedPattern = "^(email|drive|calendar|app|home_line|routing)$" }
      nonce = { type = "String", allowedPattern = "^[0-9a-f]{32}$" }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "count"
      inputs = {
        timeoutSeconds = "15"
        runCommand     = ["/usr/local/bin/ra-settings --report-commitments '{{ scope }}' '{{ nonce }}'"]
      }
    }]
  })
}
