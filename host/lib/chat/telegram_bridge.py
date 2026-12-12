#!/usr/bin/env python3
"""Telegram chat bridge (runs on the host as the agent user, via systemd): startup and wiring only.

Long-polls the SQS queue that the wake-bot Lambda fills with Telegram messages, runs the chosen agent headless,
and replies through the Bot API. Outbound traffic only; no inbound ports.

main() checks the chat config, builds the Telegram client and its channel (lib/chat/telegram_notices.py) and starts
the platform-neutral queue loop (lib/chat/chat_bridge.py Bridge), which runs turns through lib/chat/turn_core.py.
SIGTERM (deploy restart, power-off) drains it: lib/chat/bridge_workers.py DRAIN_SECONDS.
"""

import pathlib
import signal
import sys
import threading
import time

import boto3

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # host/lib (run as a script from its package dir)
import host_config  # same directory
import idle_stop
from chat import chat_decisions, chat_titles, gpu_idle_notice, group_cards, overview, turn_core
from chat.chat_bridge import Bridge
from devjobs import pr_sync

RA_NAME = host_config.ra_name()

ssm = boto3.client("ssm")
sqs = boto3.client("sqs")
log = host_config.log


def load_chat_config():
    """The /<name>/chat config, or None when the wake bot isn't deployed."""
    try:
        return host_config.chat_config(ssm)
    except ssm.exceptions.ParameterNotFound:
        return None


def main():
    policy = host_config.instance_policy().load()
    required = (policy or {}).get("channels", {}).get("telegram") is True
    cfg = load_chat_config()
    if not cfg:
        if required:
            log(f"Telegram is enabled. Set up the /{RA_NAME}/chat parameter and its bot token.")
            return 1
        log(f"no /{RA_NAME}/chat parameter (wake bot not deployed); idling")
        time.sleep(600)
        return 0
    if required and (not cfg.get("queue_url") or not cfg.get("bot_token_parameter")
                     or not host_config.chat_users(cfg)):
        log(f"Telegram is enabled. Check the queue, bot token and allowed users in /{RA_NAME}/chat.")
        return 1
    token = host_config.bot_token(cfg, ssm)
    if required and not token.strip():
        log("Telegram is enabled. Set its bot token in SSM.")
        return 1
    turn_core._runtime_settings = True
    import host_status  # same directory
    from chat.telegram_api import Telegram
    from chat.telegram_notices import TelegramNotices
    bridge = Bridge(TelegramNotices(Telegram(token), cfg), sqs, cfg["queue_url"],
                    set(host_config.chat_users(cfg)), turn_core.load_state(),
                    marker_path=idle_stop.MARKER, activity=host_status.default_agent_activity,
                    owner=next(iter(host_config.chat_users(cfg)), None), keep_awake=True)
    chat_titles.set_client(bridge.groups)  # "[Chat: …]" lines: group titles via getChat
    bridge.start()
    chat_decisions.start(bridge, cfg)  # decisions made while the bridge was down (a deploy restarts it)
    bridge.init_ci(bridge.activity_bucket, turn_core.STATE_FILE.with_name("ci-receipts.json"))
    gpu_idle_notice.start(bridge)  # heads-up before the GPU box stops itself as idle
    bridge.group_cards = group_cards.GroupCards(bridge)
    overview.start(bridge)  # the pinned overview in the owner's private chat: first refresh on the next tick
    log(f"bridge up: queue {cfg['queue_url']}, agents {turn_core.chat_agents()}, default {turn_core.default_agent()}")
    threading.Thread(target=pr_sync.scan_all, args=(bridge.notices, bridge.owner), daemon=True).start()  # + webhook rescans

    def refresh_allowed():
        # Picks up allowlist changes from `make apply` without a restart.
        bridge.allowed = set(host_config.chat_users(load_chat_config() or cfg))

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())  # systemd stop: deploy restart, power-off
    bridge.run(refresh_allowed, stop)
    bridge.drain()
    return 0


if __name__ == "__main__":
    sys.exit(main())
