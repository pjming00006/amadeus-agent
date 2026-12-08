"""Correspondent approval buttons shared by the Telegram bridge and wake bot.

A card whose email replies to one the owner sent from a conversation (ra_common.delegations) gets RESUME_BUTTONS:
Resume Conversation first, on its own row; every other card (and the fallback card when that conversation can't
take the reply) gets PEER_BUTTONS. The callback letters are signed with the action (ra-mail CARD_ACTIONS):
r resume, p a fresh conversation ("process"), h later, i ignore. OLD_LABELS: what cards shown before the rename
carry ("Process"), still accepted for the same action.
"""

PEER_BUTTONS = ((("p", "New Conversation"), ("h", "Later"), ("i", "Ignore")),)
RESUME_BUTTONS = ((("r", "Resume Conversation"),),) + PEER_BUTTONS
OLD_LABELS = {"p": "Process"}

# Peer card delivery can append this footer after the exact approval preview.
FALLBACK_PREFIX = "↪️ Sent here: "
