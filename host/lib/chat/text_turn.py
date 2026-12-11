"""Chat destinations, message references and an authenticated text message, for every channel."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Destination:
    install_id: str
    platform: str
    chat_id: str
    workspace_id: str | None = None
    thread_id: str | None = None


@dataclass(frozen=True)
class AuthenticatedActor:
    install_id: str
    platform: str
    user_id: str
    workspace_id: str | None = None


@dataclass(frozen=True)
class MessageRef:
    destination: Destination
    message_id: str


@dataclass(frozen=True)
class InboundText:
    actor: AuthenticatedActor
    destination: Destination
    text: str
    message: MessageRef | None = None
    reply_to: MessageRef | None = None
    trace_id: str | None = None
    event_id: str | None = None
