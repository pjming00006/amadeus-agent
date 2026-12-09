"""Keep an applied Telegram restriction when deploying a saved prod plan."""

import argparse
import json
import sys

HOST_CONFIG = "module.agent_host.aws_ssm_parameter.config"
HOST_CHAT_POLICY = "module.wake_bot.aws_iam_role_policy.host_chat"
TELEGRAM_DENIES = {
    "ConsumeChatQueue", "RequestTasks", "DenyHostTelegramParameters", "DenyRecursiveHostParameterRead",
}


def access(config):
    return json.loads((config or {}).get("value") or "{}").get("host_telegram_access")


def denies(policy):
    statements = json.loads((policy or {}).get("policy") or "{}").get("Statement", [])
    return {
        statement["Sid"]: statement for statement in statements
        if statement.get("Sid") in TELEGRAM_DENIES and statement["Effect"] == "Deny"
    }


def same_deny(before, after):
    # IAM can reorder actions and resources and represents singleton lists as strings.
    def normalize(statement):
        result = dict(statement)
        for key in ("Action", "Resource"):
            value = result.get(key)
            if isinstance(value, str):
                result[key] = [value]
            elif isinstance(value, list):
                result[key] = sorted(value)
        return result

    return normalize(before) == normalize(after)


def restriction_preserved(plan, allow_access=False):
    changes = {item["address"]: item["change"] for item in plan.get("resource_changes", [])}
    drift = {item["address"]: item["change"]["before"] for item in plan.get("resource_drift", [])}
    config = changes.get(HOST_CONFIG, {})
    policy = changes.get(HOST_CHAT_POLICY, {})
    before = denies(policy.get("before"))
    recorded = denies(drift.get(HOST_CHAT_POLICY))
    was_disabled = any(
        access(previous) is False for previous in (config.get("before"), drift.get(HOST_CONFIG))
    )
    if not (before or recorded or was_disabled):
        return True

    if allow_access and access(config.get("after")) is True:
        return True

    after = denies(policy.get("after"))
    return (
        access(config.get("after")) is False
        and "delete" not in policy["actions"]
        and TELEGRAM_DENIES <= after.keys()
        and all(same_deny(statement, after[sid]) for sid, statement in (before | recorded).items())
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-access", action="store_true")
    args = parser.parse_args()
    try:
        if restriction_preserved(json.load(sys.stdin), args.allow_access):
            return 0
    except (KeyError, TypeError, ValueError, AttributeError):
        print("Can't verify the host's Telegram permissions in the Terraform plan.", file=sys.stderr)
        return 1
    print("This plan would remove or change the host's Telegram restriction. "
          "Choose a switch-aware commit and keep host_telegram_access = false.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
