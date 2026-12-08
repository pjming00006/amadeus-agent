"""Slack metadata, Socket Mode and thread reply operations for the mention pilot."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import http.client
import time
from urllib.parse import urlencode, urlsplit

from chat.json_http import request_json
from chat.text_turn import Destination, MessageRef


class SlackError(Exception):
    def __init__(self, reason):
        self.reason = reason


class RateLimited(SlackError):
    def __init__(self, delay):
        super().__init__("rate_limited")
        self.delay = delay


@dataclass(frozen=True)
class SlackInstall:
    install_id: str
    workspace_id: str
    app_id: str
    owner_user_id: str
    channels: frozenset[str]

    def allows(self, destination):
        return (destination.install_id == self.install_id and destination.platform == "slack"
                and destination.workspace_id == self.workspace_id and destination.chat_id in self.channels
                and bool(destination.thread_id))


class SlackAPI:
    def __init__(self, install, app_token, bot_token):
        self.install = install
        self.app_token = app_token
        self.bot_token = bot_token
        self.rate_limits = {}
        self.next_post = 0

    async def call(self, method, *, query=None, payload=None, timeout=5):
        delay = self.rate_limits.get(method, 0) - time.monotonic()
        if delay > 0:
            raise RateLimited(delay)
        path = "/api/" + method
        if query:
            path += "?" + urlencode(query)
        try:
            status, retry_after, data = await asyncio.to_thread(
                request_json, "slack.com", path,
                self.app_token if method == "apps.connections.open" else self.bot_token,
                method="GET" if query else "POST", payload=payload, timeout=timeout,
            )
        except (OSError, ValueError, http.client.HTTPException):
            raise SlackError("api_unavailable") from None
        if status == 429:
            try:
                delay = max(1, int(retry_after))
                until = time.monotonic() + delay
            except (TypeError, ValueError, OverflowError):
                # Withhold this request and pause the method without guessing
                # when it is safe to retry this particular delivery.
                self.rate_limits[method] = time.monotonic() + 60
                raise SlackError("invalid_retry_after") from None
            self.rate_limits[method] = until
            raise RateLimited(delay)
        if status != 200 or data.get("ok") is not True:
            error = data.get("error")
            if error in ("missing_scope", "invalid_auth", "not_authed", "token_revoked"):
                raise SlackError(error)
            raise SlackError("api_error")
        return data

    async def verify_install(self):
        auth = await self.call("auth.test")
        bot_id, user_id = auth.get("bot_id"), auth.get("user_id")
        if (auth.get("team_id") != self.install.workspace_id or auth.get("is_enterprise_install") is True
                or not isinstance(bot_id, str) or not bot_id or not isinstance(user_id, str)
                or not user_id or user_id == self.install.owner_user_id):
            raise SlackError("bot_workspace_mismatch")

        bot = (await self.call("bots.info", query={"bot": bot_id})).get("bot")
        if (not isinstance(bot, dict) or bot.get("app_id") != self.install.app_id
                or bot.get("user_id") != user_id or bot.get("deleted") is not False):
            raise SlackError("bot_app_mismatch")

        owner = (await self.call("users.info", query={"user": self.install.owner_user_id})).get("user")
        if (not isinstance(owner, dict) or owner.get("id") != self.install.owner_user_id
                or owner.get("team_id") != self.install.workspace_id or owner.get("is_bot") is not False
                or owner.get("deleted") is not False or owner.get("is_app_user") is True):
            raise SlackError("owner_unverified")
        return user_id

    async def socket_url(self):
        data = await self.call("apps.connections.open")
        url = data.get("url")
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            if (parsed and parsed.scheme == "wss" and (parsed.hostname or "").endswith(".slack.com")
                    and parsed.username is None and parsed.password is None and parsed.port in (443, None)):
                return url
        except ValueError:
            pass
        raise SlackError("invalid_socket_url")

    async def require_internal(self, destination: Destination):
        if not self.install.allows(destination):
            raise SlackError("destination_not_allowed")
        try:
            # Keep mention validation inside Slack's acknowledgement window.
            data = await asyncio.wait_for(
                self.call("conversations.info", query={"channel": destination.chat_id}, timeout=1), 2,
            )
        except (SlackError, TimeoutError):
            raise SlackError("channel_unverified") from None
        channel = data.get("channel")
        if not isinstance(channel, dict) or channel.get("id") != destination.chat_id:
            raise SlackError("channel_unverified")
        if (any(channel.get(flag) is not False for flag in ("is_ext_shared", "is_pending_ext_shared", "is_shared"))
                or any(channel.get(flag) for flag in ("is_ext_ws_shared", "is_org_shared",
                                                          "pending_shared", "pending_connected_team_ids"))):
            raise SlackError("channel_sharing")
        if (not (channel.get("is_channel") is True or channel.get("is_group") is True)
                or channel.get("is_im") or channel.get("is_mpim") or channel.get("is_archived")
                or channel.get("is_frozen") or channel.get("is_member") is False
                or channel.get("context_team_id", self.install.workspace_id) != self.install.workspace_id):
            raise SlackError("channel_ineligible")
        teams = channel.get("shared_team_ids", [])
        if not isinstance(teams, list) or any(team != self.install.workspace_id for team in teams):
            raise SlackError("channel_sharing")

    async def post(self, destination: Destination, text: str, *, before_post: Callable[[], None]) -> MessageRef:
        await asyncio.sleep(max(0, self.next_post - time.monotonic()))
        await self.require_internal(destination)
        # Journal the attempt after eligibility and before the side effect.
        before_post()
        self.next_post = time.monotonic() + 1
        data = await self.call(
            "chat.postMessage",
            payload={"channel": destination.chat_id, "thread_ts": destination.thread_id,
                     "text": text, "mrkdwn": False, "parse": "none", "reply_broadcast": False,
                     "unfurl_links": False, "unfurl_media": False},
        )
        ts = data.get("ts")
        message = data.get("message")
        if (not isinstance(ts, str) or not ts or data.get("channel") != destination.chat_id
                or (isinstance(message, dict) and "thread_ts" in message
                    and message["thread_ts"] != destination.thread_id)):
            raise SlackError("unconfirmed_post")
        return MessageRef(destination, ts)
