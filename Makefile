SHELL := /bin/bash
.DEFAULT_GOAL := help
# Every target declares its own `.PHONY: <target>` line right above its rule: no shared list that every new
# target edits (two PRs adding targets would conflict on it).

# All tools (terraform, aws, shellcheck, session-manager-plugin) come from .venv/ (make dev; make dev-code: the
# Python ones only).
VENV := $(CURDIR)/.venv
export PATH := $(VENV)/bin:$(PATH)
TERRAFORM  := $(VENV)/bin/terraform
SHELLCHECK := $(VENV)/bin/shellcheck
RUFF       := $(VENV)/bin/ruff
# One Terraform provider cache for every init (the AWS provider is ~740 MB per root module): providers are
# symlinked into .terraform instead of copied. Same path as host_config.TF_PLUGIN_CACHE (the job runner and
# pr_validate set it too). A TF_PLUGIN_CACHE_DIR already set (even empty) wins; the lock files are checked as usual.
TF_PLUGIN_CACHE_DIR ?= $(HOME)/.cache/remote-agent/terraform-plugins
export TF_PLUGIN_CACHE_DIR

# Order the check before cache creation even under make -j. Terraform-only
# commands can still use their cache without a working Python environment.
.PHONY: python-tf-cache
python-tf-cache: check-python
.PHONY: tf-cache
python-tf-cache tf-cache:
	@if [ -n "$$TF_PLUGIN_CACHE_DIR" ]; then mkdir -p "$$TF_PLUGIN_CACHE_DIR"; fi

# Files `make validate` lints, so a new script needs no registering: *.sh / *.py by extension,
# anything else (the host/bin tools) by its shebang. Lazy (=): only computed when validate runs.
# A host/bin file that is neither fails validate instead of going unchecked.
HASH      := \#
LINT_FILES = $(wildcard export/* host/bin/* host/lib/* host/lib/*/* host/llm-eval/* host/rootlib/*/* host/providers/*/* host/mcp/servers/*/* scripts/* laptop/*/* terraform/modules/deployer/* terraform/modules/wake-bot/src/*)
lint_kind  = $(shell for f in $(LINT_FILES); do [ -f "$$f" ] || continue; case "$$f" in \
               (*.sh) k=sh ;; (*.py) k=py ;; \
               (*) case "$$(head -n1 "$$f")" in ('$(HASH)!'*python*) k=py ;; ('$(HASH)!'*sh | '$(HASH)!'*sh' '*) k=sh ;; (*) k=other ;; esac ;; esac; \
               [ "$$k" = $(1) ] && echo "$$f"; done)
SH_FILES   = $(call lint_kind,sh)
PY_FILES   = $(call lint_kind,py)
UNLINTED   = $(filter host/bin/%,$(call lint_kind,other))

# Local, gitignored settings (copy .env.example). Holds the AWS *profile name*
# only; the credentials themselves live in ~/.aws/, never in this repo.
-include .env
export AWS_PROFILE
# AWS CLI v2 sends terminal output through a pager (less) by default; make targets just print it.
export AWS_PAGER :=

ENV    ?= prod
TF_DIR := terraform/envs/$(ENV)
TF     := $(TERRAFORM) -chdir=$(TF_DIR)

# Resolved lazily (and only once) from Terraform outputs so nothing is hard-coded.
# $(shell) doesn't see `export`ed vars in GNU Make 3.81, so pass AWS_PROFILE explicitly.
TF_ENV      = $(if $(AWS_PROFILE),AWS_PROFILE=$(AWS_PROFILE))
tf_output   = $(shell $(TF_ENV) $(TF) output -raw $(1) 2>/dev/null)
INSTANCE_ID = $(eval INSTANCE_ID := $(call tf_output,instance_id))$(INSTANCE_ID)
REGION      = $(eval REGION := $(call tf_output,region))$(REGION)
AWS         = $(VENV)/bin/aws --region $(REGION)
# Non-interactive command on the host (as root) via SSM Run Command.
EXEC        = ./scripts/ssm-exec.sh $(VENV)/bin/aws $(REGION) $(INSTANCE_ID)

define ssm_run
	$(AWS) ssm start-session --target $(INSTANCE_ID) \
	  --document-name AWS-StartInteractiveCommand \
	  --parameters '{"command":["$(1)"]}'
endef

# AWS-only targets (including stop and shell) still work during a Python upgrade.
# Both rules check the Terraform outputs before calling AWS.
.PHONY: host-ids
host-ids: python-tf-cache
.PHONY: aws-host-ids
aws-host-ids: tf-cache
host-ids aws-host-ids:
	@[ -n "$(INSTANCE_ID)" ] && [ -n "$(REGION)" ] || { \
	  echo "error: could not read instance_id/region from Terraform outputs." >&2; \
	  echo "       check .env (AWS_PROFILE), run 'make whoami' and 'make init'." >&2; exit 1; }

##@ Dev environment
# Check before make expands any recipes that read Terraform outputs or call Python.
.PHONY: check-python
check-python:
	$(if $(shell ./scripts/dev-python.sh 2>/dev/null),,$(error Run 'make dev-code' or 'make dev' to set up Python in .venv))

.PHONY: dev
dev: ## Create/refresh .venv with pinned tools: Python packages, Terraform, AWS CLI, SSM plugin (run first)
	./scripts/dev-setup.sh

.PHONY: dev-code
dev-code: ## Python packages only (enough for make validate-code): no Terraform, AWS CLI or SSM plugin
	./scripts/dev-setup.sh --code-only

.PHONY: dev-lock
dev-lock: check-python ## Re-pin requirements-dev.txt from requirements-dev.in
	$(VENV)/bin/pip-compile --quiet --strip-extras --output-file requirements-dev.txt requirements-dev.in

.PHONY: whoami
whoami: ## Show which AWS identity make will use
	$(VENV)/bin/aws sts get-caller-identity --query Arn --output text

##@ Public export
.PHONY: export
export: check-python ## On the host: build the sanitized public copy + report in ~/export-build (OUT=dir; export/README.md)
	$(VENV)/bin/python export/build.py $(if $(OUT),--out "$(OUT)")

##@ Infrastructure
.PHONY: bootstrap
bootstrap: tf-cache ## One-time: create the S3 bucket for Terraform state
	$(TERRAFORM) -chdir=terraform/bootstrap init
	$(TERRAFORM) -chdir=terraform/bootstrap apply

.PHONY: init
init: tf-cache ## terraform init against the remote backend (needs backend.hcl)
	$(TF) init -backend-config=backend.hcl

.PHONY: plan
plan: tf-cache ## terraform plan
	$(TF) plan

.PHONY: apply
apply: $(if $(filter prod deploy,$(ENV) $(MAKECMDGOALS)),python-tf-cache,tf-cache) ## terraform apply (infra + upload host/ bundle + config)
ifeq ($(ENV),prod)
	bash ./scripts/apply-prod.sh "$(TERRAFORM)" "$(TF_DIR)"
	$(DEPLOY_SETUP) sync --if-enabled "$(TF_DIR)/terraform.tfvars"
else
	$(TF) apply
endif

.PHONY: deploy
deploy: apply host-ids ## Apply, then make the running host pull the new bundle/config (NOW=1: restart even mid-session)
	$(EXEC) agentctl update $(if $(NOW),--now)

##@ Power (instance stops; data volume and logins persist)
.PHONY: start
start: aws-host-ids ## Start the instance
	$(AWS) ec2 start-instances --instance-ids $(INSTANCE_ID) --query 'StartingInstances[0].CurrentState.Name' --output text

.PHONY: stop
stop: aws-host-ids ## Stop the instance (compute billing stops; ~$3/mo for disks remains)
	$(AWS) ec2 stop-instances --instance-ids $(INSTANCE_ID) --query 'StoppingInstances[0].CurrentState.Name' --output text

.PHONY: state
state: aws-host-ids ## Show instance power state
	@$(AWS) ec2 describe-instances --instance-ids $(INSTANCE_ID) --query 'Reservations[0].Instances[0].State.Name' --output text

##@ Agent
.PHONY: login
login: aws-host-ids ## Interactive one-time subscription login for the current provider
	$(call ssm_run,sudo agentctl login)

.PHONY: status
status: aws-host-ids ## Service + provider auth status
	$(call ssm_run,sudo agentctl status)

.PHONY: attach
attach: aws-host-ids ## Attach to the agent's tmux session (detach: Ctrl-b d)
	$(call ssm_run,sudo agentctl attach)

.PHONY: logs
logs: aws-host-ids ## Recent service logs
	$(call ssm_run,sudo agentctl logs)

.PHONY: repo-add
repo-add: host-ids ## Give the agent one GitHub repo: REPO=owner/name (deploy key + clone)
	@[ -n "$(REPO)" ] || { echo "usage: make repo-add REPO=owner/name" >&2; exit 1; }
	./scripts/repo-add.sh "$(EXEC)" "$(REPO)"

.PHONY: shell
shell: aws-host-ids ## Plain shell on the host via SSM
	$(AWS) ssm start-session --target $(INSTANCE_ID)

##@ Apps with secrets (host/apps/<app>.json, run by ra-app; README: "Apps with secrets")
.PHONY: app-add
app-add: host-ids ## Read-only deploy key for an app's repo + propose its first commit: APP=name
	@[ -n "$(APP)" ] || { echo "usage: make app-add APP=name" >&2; exit 1; }
	./scripts/app-add.sh "$(EXEC)" "$(APP)"

.PHONY: app-secret
app-secret: host-ids ## Store one app secret, encrypted in transit: APP=name NAME=secret FILE=path
	@[ -n "$(APP)" ] && [ -n "$(NAME)" ] && [ -n "$(FILE)" ] || { echo "usage: make app-secret APP=name NAME=secret FILE=path" >&2; exit 1; }
	./scripts/app-secret.sh $(VENV)/bin/aws $(REGION) $(INSTANCE_ID) "$(APP)" "$(NAME)" "$(FILE)"

.PHONY: app-status
app-status: host-ids ## Pinned commit, secrets (names only) and last runs of an app: APP=name
	@[ -n "$(APP)" ] || { echo "usage: make app-status APP=name" >&2; exit 1; }
	$(EXEC) /usr/local/bin/ra-app "$(APP)" status

##@ Model gateway (LiteLLM on the host; docs/setup/model-gateway.md)
.PHONY: gateway-secret
gateway-secret: host-ids ## Store a model provider key root-only on the host, sealed in transit: NAME=openai_api_key [FILE=path]
	@[ -n "$(NAME)" ] || { echo "usage: make gateway-secret NAME=openai_api_key|vllm_api_key [FILE=path]" >&2; exit 1; }
	./scripts/gateway-secret.sh $(VENV)/bin/aws $(REGION) $(INSTANCE_ID) "$(NAME)" "$(FILE)"

.PHONY: gpu-key
gpu-key: gpu-ids ## Copy the GPU box's vLLM API key to the gateway (vllm_api_key), sealed box -> host; the box must run
	./scripts/gpu-key.sh $(VENV)/bin/aws $(REGION) $(INSTANCE_ID) "$(GPU_BOX)"

.PHONY: gateway-status
gateway-status: host-ids ## Model gateway: units, health, aliases, which keys are set (names only)
	$(EXEC) /usr/local/bin/agentctl gateway status

##@ GPU model box from the laptop (docs/setup/gpu-model.md; bypasses the host's ra-gpu and its daily cap)
# The box's instance id from the gpu_model output (empty when gpu_model_enabled = false).
GPU_BOX = $(eval GPU_BOX := $(shell $(TF_ENV) $(TF) output -json gpu_model 2>/dev/null | "$(VENV)/bin/python" -c 'import json,sys; v=json.load(sys.stdin); print((v or {}).get("instance_id", ""))' 2>/dev/null))$(GPU_BOX)
# Running On-Demand G and VT instances, in vCPUs (a g6.xlarge needs 4; new accounts have 0).
GPU_QUOTA = --service-code ec2 --quota-code L-DB2E81BA

.PHONY: gpu-ids
gpu-ids: host-ids
	@[ -n "$(GPU_BOX)" ] || { echo "error: no GPU box in the Terraform outputs (gpu_model_enabled = true? make init?)" >&2; exit 1; }

.PHONY: gpu-start
gpu-start: gpu-ids ## Start the GPU box ($0.805/h from now on; it stops itself when idle)
	$(AWS) ec2 start-instances --instance-ids $(GPU_BOX) --query 'StartingInstances[0].CurrentState.Name' --output text

.PHONY: gpu-stop
gpu-stop: gpu-ids ## Stop the GPU box (its disk stays)
	$(AWS) ec2 stop-instances --instance-ids $(GPU_BOX) --query 'StoppingInstances[0].CurrentState.Name' --output text

.PHONY: gpu-status
gpu-status: gpu-ids ## The GPU box's EC2 state (vLLM's health: sudo ra-gpu status on the host)
	@$(AWS) ec2 describe-instances --instance-ids $(GPU_BOX) --output text \
	  --query 'Reservations[0].Instances[0].[InstanceId,InstanceType,State.Name,LaunchTime]'

.PHONY: gpu-quota
gpu-quota: aws-host-ids ## The account's vCPU quota for G instances (a g6.xlarge needs 4) and its increase requests
	@echo "Quota (vCPUs):"; $(AWS) service-quotas get-service-quota $(GPU_QUOTA) --query 'Quota.Value' --output text \
	  || echo "  not applied yet: the default, 0 for a new account"
	@echo "Increase requests (created, vCPUs, status):"; \
	  $(AWS) service-quotas list-requested-service-quota-change-history-by-quota $(GPU_QUOTA) \
	  --query 'RequestedQuotas[].[Created,DesiredValue,Status]' --output text

##@ Wake from phone (Telegram bot / iOS Shortcut)
WAKE = ./scripts/wake-setup.sh $(VENV)/bin/aws $(REGION) "$(call tf_output,wake_url)" "$(call tf_output,wake_secrets_prefix)"

.PHONY: telegram-setup
telegram-setup: host-ids ## Store the Telegram bot token in SSM and register the webhook (FLAGS=--new-token | --new-webhook-secret)
	$(WAKE) telegram $(FLAGS)

.PHONY: wake-shortcut
wake-shortcut: host-ids ## Create the Shortcut token, copy it to the clipboard, show the URL (FLAGS=--rotate)
	$(WAKE) shortcut $(FLAGS)

# Stored under the host's own prefix (/<name>/secrets), which the host role can read. With Telegram deploys on, the
# wake bot may read this one parameter too (for the /deploy buttons), but not the GitHub App key.
.PHONY: github-pr-token
github-pr-token: host-ids ## Store a fine-grained GitHub token so dev jobs can open PRs (README: "Dev jobs")
	./scripts/wake-setup.sh $(VENV)/bin/aws $(REGION) "$(call tf_output,wake_url)" "$(call tf_output,host_secrets_prefix)" github-pr-token

.PHONY: github-app
github-app: host-ids ## Store a GitHub App's ID + private key so dev jobs post as the App bot (README: "Dev jobs")
	./scripts/wake-setup.sh $(VENV)/bin/aws $(REGION) "$(call tf_output,wake_url)" "$(call tf_output,host_secrets_prefix)" github-app

# Lambda-only SecureString + root-only file on the host; signs Telegram taps that approve email to people
# off the ra-email allowlist (README: "Email to anyone else"). Rotates the webhook secret first: the host
# could read it before the IAM Deny, and a forged tap would be signed. Re-run to rotate both.
.PHONY: email-approval-key
email-approval-key: host-ids ## Rotate the webhook secret, then create/rotate the key for Telegram-approved emails
	$(WAKE) telegram --new-webhook-secret
	./scripts/email-approval-key.sh $(VENV)/bin/aws $(REGION) $(INSTANCE_ID) "$(call tf_output,wake_secrets_prefix)"

# Lambda-only SecureString (the host role is denied it): the wake bot creates new private repos with it after
# your Create tap under an agent's `sudo ra-repo request` (README: "New GitHub repos").
.PHONY: github-repo-admin-token
github-repo-admin-token: host-ids ## Store the GitHub admin token the wake bot creates approved private repos with
	$(WAKE) github-repo-admin-token

# Lambda-only SecureString (the host role is denied it): GitHub signs its webhook deliveries with it, and the wake bot
# then asks the host to re-check that repo's open agent PRs for conflicts (README: "PRs that start to conflict").
# One secret for every repo; FLAGS=--rotate makes a new one (then update it in every repo's webhook).
.PHONY: github-webhook
github-webhook: host-ids ## Create the GitHub webhook secret and show the webhook settings for one repo: REPO=owner/name (FLAGS=--rotate)
	@[ -n "$(REPO)" ] || { echo "usage: make github-webhook REPO=owner/name [FLAGS=--rotate]" >&2; exit 1; }
	WEBHOOK_REPOS="$(call tf_output,wake_github_webhook_repos)" $(WAKE) github-webhook "$(REPO)" $(FLAGS)

.PHONY: wake-logs
wake-logs: aws-host-ids ## Recent wake bot logs
	@$(AWS) logs filter-log-events --log-group-name /aws/lambda/$(call tf_output,wake_function_name) \
	  --start-time $$(( ($$(date +%s) - 3600) * 1000 )) --query 'events[].message' --output text \
	  | tr '\t' '\n' | grep -vE '^(START|END|REPORT|Duration|Billed|Memory|Max Memory|Init Duration|$$)'

##@ Browser home line (README: "Home line"; run these on the Mac that runs the proxy)
# Pairs the host with this Mac's proxy over SSM (Diffie-Hellman: the token and the Tailscale auth key never
# cross in the clear) and joins the host to your tailnet; then writes the Mac proxy's config.
.PHONY: home-line-setup
home-line-setup: host-ids ## Join the host to your tailnet + pair it with this Mac's home-line proxy (asks for an auth key)
	./scripts/home-line-setup.sh $(VENV)/bin/aws $(REGION) $(INSTANCE_ID)

.PHONY: home-proxy-install
home-proxy-install: check-python ## On the Mac: install/update the home-line proxy (launchd agent, starts at login)
	./laptop/home-proxy/home-proxy.sh install

.PHONY: home-proxy-uninstall
home-proxy-uninstall: ## On the Mac: stop and remove the home-line proxy (PURGE=1 also deletes its token)
	PURGE=$(PURGE) ./laptop/home-proxy/home-proxy.sh uninstall

.PHONY: home-proxy-status
home-proxy-status: check-python ## On the Mac: is the home-line proxy running, its config (no token), last log lines
	./laptop/home-proxy/home-proxy.sh status

##@ Laptop agent browser (docs/setup/laptop-browser.md; run these on the Mac, after make home-line-setup)
.PHONY: agent-browser-install
agent-browser-install: check-python ## On the Mac: install/update the agent Chrome daemon (launchd agent, own Chrome profile)
	./laptop/agent-browser/agent-browser.sh install

.PHONY: agent-browser-uninstall
agent-browser-uninstall: ## On the Mac: stop and remove the agent Chrome daemon (PURGE=1 also deletes its token + profile)
	PURGE=$(PURGE) ./laptop/agent-browser/agent-browser.sh uninstall

.PHONY: agent-browser-status
agent-browser-status: check-python ## On the Mac: is the agent Chrome daemon running, its config (no token), profile checks, log
	./laptop/agent-browser/agent-browser.sh status

.PHONY: agent-browser-reset
agent-browser-reset: ## On the Mac: stop the daemon and delete the agent Chrome profile (cookies, logins, history)
	./laptop/agent-browser/agent-browser.sh reset

##@ Telegram /deploy (one-time; README: "Deploying from Telegram")
# The SSM path comes from envs/deployer, which exists before Telegram deploys are enabled in prod.
DEPLOY_PREFIX = $(shell $(TF_ENV) $(TERRAFORM) -chdir=terraform/envs/deployer output -raw parameter_prefix 2>/dev/null)
DEPLOY_SETUP  = ./scripts/deploy-setup.sh $(VENV)/bin/aws $(REGION) "$(DEPLOY_PREFIX)"

.PHONY: deploy-key
deploy-key: host-ids ## Read-only GitHub deploy key for CodeBuild, stored in SSM (FLAGS=--rotate)
	$(DEPLOY_SETUP) key $(FLAGS)

.PHONY: deploy-sync
deploy-sync: host-ids ## Copy prod terraform.tfvars to SSM for Telegram deploys (make apply does this too)
	$(DEPLOY_SETUP) sync

# Telegram /deploy takes only commits merged on GitHub (terraform/modules/deployer/check-commits.sh).
.PHONY: deploy-allow
deploy-allow: host-ids ## Let commits not merged on GitHub through Telegram /deploy (SHA="<sha> ..."; no SHA clears)
	$(DEPLOY_SETUP) allow $(SHA)

.PHONY: deploy-mark
deploy-mark: host-ids ## After a laptop deploy of a rewritten main: Telegram /deploy checks from SHA on (SHA=<sha>)
	$(DEPLOY_SETUP) mark $(SHA)

##@ Quality
cli-pin: check-python ## Pin an agent CLI's version + sha256: CLI=claude|codex [VERSION=x.y.z] (default: newest; README "Agent CLI versions")
	@[ -n "$(CLI)" ] || { echo "usage: make cli-pin CLI=claude|codex [VERSION=x.y.z]" >&2; exit 2; }
	$(VENV)/bin/python -I scripts/cli-pin.py pin $(CLI) $(VERSION)

LOCK_PLATFORMS = -platform=darwin_arm64 -platform=darwin_amd64 -platform=linux_arm64 -platform=linux_amd64

.PHONY: lock
lock: tf-cache ## Record provider checksums for laptop, agent host, CI and CodeBuild (run after changing providers)
	for d in terraform/bootstrap terraform/envs/*/; do $(TERRAFORM) -chdir=$$d init -backend=false -input=false >/dev/null && $(TERRAFORM) -chdir=$$d providers lock $(LOCK_PLATFORMS) >/dev/null || exit 1; done

.PHONY: fmt
fmt: tf-cache ## terraform fmt
	$(TERRAFORM) fmt -recursive terraform

validate_step = $(if $(filter 1,$(V)),,@./scripts/validate-step.sh "$(1)")
test_command = env PYTHONPYCACHEPREFIX=$(CURDIR)/.build/pycache $(VENV)/bin/python -m scripts.test_runner

# The two halves of `make validate`, as canned recipes so validate runs them in order in one make (same output as one
# recipe). One recipe line per line, no backslash continuations. validate-terraform needs Terraform and its provider
# downloads (make dev); validate-code needs only the Python packages (make dev-code).
TF_ROOT_MODULES = for dir in terraform/bootstrap terraform/envs/*/; do $(TERRAFORM) -chdir="$$dir" init -backend=false -input=false; $(TERRAFORM) -chdir="$$dir" validate; done
define validate_terraform_steps
$(call validate_step,Terraform format) $(TERRAFORM) fmt -check -recursive terraform
$(call validate_step,Terraform root modules) bash -ec '$(TF_ROOT_MODULES)'
$(call validate_step,Terraform plan tests) $(TERRAFORM) -chdir=terraform/envs/prod test -no-color
endef
define validate_code_steps
@[ -z "$(UNLINTED)" ] || { echo "error: not a shell or python script (shebang?): $(UNLINTED)" >&2; exit 1; }
$(call validate_step,ShellCheck) $(SHELLCHECK) -x $(SH_FILES)
$(call validate_step,Python syntax) env PYTHONPYCACHEPREFIX=$(CURDIR)/.build/pycache $(VENV)/bin/python -m py_compile $(PY_FILES)
$(call validate_step,Ruff) env RUFF_CACHE_DIR=$(CURDIR)/.build/ruff-cache $(RUFF) check --quiet --select F,E9 . $(PY_FILES)
$(call validate_step,unittest) $(test_command)
endef

# The dev job runner looks for a literal `validate:` rule (host/lib/devjobs/dev_job_sync.py repo_check): keep it.
.PHONY: validate
validate: python-tf-cache ## Full check: validate-terraform, then validate-code (needs make dev)
	$(validate_terraform_steps)
	$(validate_code_steps)

.PHONY: validate-terraform
validate-terraform: tf-cache ## fmt check + validate every root module (no backend needed) + offline plan tests (needs make dev)
	$(validate_terraform_steps)

.PHONY: validate-code
validate-code: check-python ## Unlinted-file check, ShellCheck, Python syntax, Ruff, offline tests (no Terraform; make dev-code is enough)
	$(validate_code_steps)

.PHONY: test
test: export T := $(T)
test: check-python ## Offline Python tests (T="files, dotted names, or patterns" to select tests)
	set -f; $(test_command) $$T

.PHONY: help
help:
	@awk 'BEGIN{FS=":.*##"} /^##@/{printf "\n%s\n", substr($$0,5)} /^[a-z-]+:.*##/{printf "  %-15s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
