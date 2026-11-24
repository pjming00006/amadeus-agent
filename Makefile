SHELL := /bin/bash
.DEFAULT_GOAL := help

# All tools (terraform, aws, shellcheck, session-manager-plugin) come from .venv/.
VENV := $(CURDIR)/.venv
export PATH := $(VENV)/bin:$(PATH)
TERRAFORM  := $(VENV)/bin/terraform
SHELLCHECK := $(VENV)/bin/shellcheck

# Local, gitignored settings (copy .env.example). Holds the AWS *profile name*
# only; the credentials themselves live in ~/.aws/, never in this repo.
-include .env
export AWS_PROFILE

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

define ssm_run
	$(AWS) ssm start-session --target $(INSTANCE_ID) \
	  --document-name AWS-StartInteractiveCommand \
	  --parameters '{"command":["$(1)"]}'
endef

# Fails fast with a clear message instead of running aws with empty --target/--region.
host-ids:
	@[ -n "$(INSTANCE_ID)" ] && [ -n "$(REGION)" ] || { \
	  echo "error: could not read instance_id/region from Terraform outputs." >&2; \
	  echo "       check .env (AWS_PROFILE), run 'make whoami' and 'make init'." >&2; exit 1; }

##@ Dev environment
dev: ## Create/refresh .venv with pinned tools (run first)
	./scripts/dev-setup.sh

dev-lock: ## Re-pin requirements-dev.txt from requirements-dev.in
	$(VENV)/bin/pip-compile --quiet --strip-extras --output-file requirements-dev.txt requirements-dev.in

whoami: ## Show which AWS identity make will use
	$(VENV)/bin/aws sts get-caller-identity --query Arn --output text

##@ Infrastructure
bootstrap: ## One-time: create the S3 bucket for Terraform state
	$(TERRAFORM) -chdir=terraform/bootstrap init
	$(TERRAFORM) -chdir=terraform/bootstrap apply

init: ## terraform init against the remote backend (needs backend.hcl)
	$(TF) init -backend-config=backend.hcl

plan: ## terraform plan
	$(TF) plan

apply: ## terraform apply (infra + upload host/ bundle + config)
	$(TF) apply

deploy: apply host-ids ## Apply, then make the running host pull the new bundle/config
	@id=$$($(AWS) ssm send-command --instance-ids $(INSTANCE_ID) \
	    --document-name AWS-RunShellScript \
	    --parameters 'commands=["agentctl update"]' \
	    --query Command.CommandId --output text) && \
	  echo "waiting for command $$id" && \
	  ($(AWS) ssm wait command-executed --command-id $$id --instance-id $(INSTANCE_ID) || true) && \
	  $(AWS) ssm get-command-invocation --command-id $$id --instance-id $(INSTANCE_ID) \
	    --query '[Status,StandardOutputContent,StandardErrorContent]' --output text

##@ Power (instance stops; data volume and logins persist)
start: host-ids ## Start the instance
	$(AWS) ec2 start-instances --instance-ids $(INSTANCE_ID) --query 'StartingInstances[0].CurrentState.Name' --output text

stop: host-ids ## Stop the instance (compute billing stops; ~$3/mo for disks remains)
	$(AWS) ec2 stop-instances --instance-ids $(INSTANCE_ID) --query 'StoppingInstances[0].CurrentState.Name' --output text

state: host-ids ## Show instance power state
	@$(AWS) ec2 describe-instances --instance-ids $(INSTANCE_ID) --query 'Reservations[0].Instances[0].State.Name' --output text

##@ Agent
login: host-ids ## Interactive one-time subscription login for the current provider
	$(call ssm_run,sudo agentctl login)

status: host-ids ## Service + provider auth status
	$(call ssm_run,sudo agentctl status)

attach: host-ids ## Attach to the agent's tmux session (detach: Ctrl-b d)
	$(call ssm_run,sudo agentctl attach)

logs: host-ids ## Recent service logs
	$(call ssm_run,sudo agentctl logs)

pubkey: host-ids ## Print the host's SSH public key (add as a GitHub deploy key)
	$(call ssm_run,sudo agentctl pubkey)

shell: host-ids ## Plain shell on the host via SSM
	$(AWS) ssm start-session --target $(INSTANCE_ID)

##@ Quality
fmt: ## terraform fmt
	$(TERRAFORM) fmt -recursive terraform

validate: ## fmt check + validate every root module (no backend needed)
	$(TERRAFORM) fmt -check -recursive terraform
	$(TERRAFORM) -chdir=terraform/bootstrap init -backend=false -input=false >/dev/null && $(TERRAFORM) -chdir=terraform/bootstrap validate
	for e in terraform/envs/*/; do $(TERRAFORM) -chdir=$$e init -backend=false -input=false >/dev/null && $(TERRAFORM) -chdir=$$e validate || exit 1; done
	$(SHELLCHECK) -x host/bin/agentctl host/providers/*/provider.sh host/lib/common.sh

help:
	@awk 'BEGIN{FS=":.*##"} /^##@/{printf "\n%s\n", substr($$0,5)} /^[a-z-]+:.*##/{printf "  %-10s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

.PHONY: host-ids dev dev-lock whoami bootstrap init plan apply deploy start stop state login status attach logs pubkey shell fmt validate help
