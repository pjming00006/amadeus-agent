# Telegram /deploy (CodeBuild) and the permissions boundary of the prod roles.
# Apply from the laptop only: `make init ENV=deployer && make apply ENV=deployer`.
# Deploys can never change this stack.
module "deployer" {
  source = "../../modules/deployer"

  name                = "${var.project}-deploy"
  project             = var.project
  github_repo         = var.github_repo
  state_bucket        = var.state_bucket
  bot_token_parameter = "/${var.project}-wake/secrets/telegram-bot-token"
}
