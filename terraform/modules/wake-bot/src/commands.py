"""The Telegram command list the owner sees: the bot menu (MENU) and the /help text (HELP).

Dependency-free (stdlib only, no boto3), so the laptop can run it on its own:
`make telegram-setup` (scripts/wake-setup.sh) runs `python3 -I commands.py` and sends
the JSON it prints to Telegram's setMyCommands. handler.py routes the commands
(its COMMANDS table); tests/test_commands.py checks that MENU, HELP and both
routing tables agree.
"""

import json

# Bot menu, in display order: (command, short description).
MENU = [
    ("new", "Fresh conversation (/new [profile])"),
    ("agent", "Current profile, fallback and readiness"),
    ("profiles", "List, create or rename profiles"),
    ("where", "Which conversation this chat is in"),
    ("chats", "Recent 5 conversations; tap one to switch"),
    ("here", "Reply with /here <text>: answer here, don't switch"),
    ("tasks", "Scheduled tasks"),
    ("cancel", "Delete a task: /cancel <id>"),
    ("at", "One-time task: /at in 2h: <prompt>"),
    ("every", "Recurring: /every weekday 09:00: <prompt>"),
    ("wake", "Start the host"),
    ("status", "Is it running?"),
    ("host", "RAM, disk, load, jobs, auto-stop"),
    ("usage", "Usage limits of each chat agent"),
    ("sleep", "Stop the host"),
    ("bill", "AWS cost this month + forecast"),
    ("deploy", "Show main + one-tap deploy (or /deploy <sha> [now])"),
    ("jobs", "Background dev/review jobs (/job <id>, /stopjob <id>)"),
    ("devchat", "Dev job messages: /devchat here | off (in a group)"),
    ("overview", "Pinned overview: /overview on | off"),
    ("mailchat", "Mail group: /mailchat here | off | status"),
    ("peer", "Mail correspondents: /peer status"),
    ("sendas", "External email From: Bot or Me"),
    ("homeline", "Browser home line: /homeline on | off | status"),
    ("laptop", "Laptop browser for agents: /laptop on | off | status"),
    ("settings", "View or change user settings"),
    ("routes", "Job routing: /routes, /routes set | reset"),
    ("idle", "Idle stop: /idle stop | task | hold MINUTES, /idle reset"),
]

HELP = (
    "ℹ️ Help\n"
    "Just type to chat with the agent (it wakes the host if needed). "
    "To schedule something, just ask, e.g. \"every weekday at 9 summarize new commits\"; "
    "you'll get a Confirm button. Photos and documents (up to 20 MB) go to the agent too, "
    "saved in ~/files on the host; ask it to send files back or to delete old ones. "
    "Replying to an older message continues that message's conversation (you're told when it switches; "
    "tap Stay in Previous to stay).\n\n"
    "/new [PROFILE]  start fresh. Without a name, keep this profile. Use -- before an optional message.\n"
    "/agent  current profile, fallback, readiness and View Capabilities\n"
    "/profiles  list profile names and IDs\n"
    "/profiles create PROFILE NAME | rename PROFILE NAME  request approval\n"
    "/reasoning  show effort, or use once LEVEL [task], set LEVEL or reset\n"
    "/where  the current conversation and its profile\n"
    "/chats  the 5 most recent conversations with their first message; tap a number (or /chats 2) to switch\n"
    "/here [text]  (sent as a reply) answer in the current conversation, with the quote as context; "
    "without text, the quote goes with your next message\n"
    "/jobs  background dev/review jobs (/job <id> details, /stopjob <id> cancel)\n"
    "/devchat here | off  (in a group) send every dev job message there: progress, results, PR sync cards, "
    "failed-job checks; bare /devchat shows where they go\n"
    "/overview on | off  toggle this chat's pin. Private chat: approvals, dev jobs and tasks due in "
    "24 h. Group: current conversation and usage. Bare /overview shows the setting.\n"
    "/tasks  scheduled tasks\n"
    "/cancel <id>  delete a task\n"
    "/at in 2h: <prompt>  one-time task (also: tomorrow 18:00, 2026-12-01 09:00)\n"
    "/every weekday 09:00 until 2026-12-31: <prompt>  recurring task\n"
    "/wake  start the host\n"
    "/status  is it running?\n"
    "/host  RAM, disk, load, jobs and auto-stop (host must be running)\n"
    "/usage  usage limits of each chat agent (host must be running)\n"
    "/sleep  stop the host\n"
    "/bill  AWS account cost this month, top services, forecast\n"
    "/deploy  show main and ship it with one tap (if enabled)\n"
    "/mailchat here | off | status  route mail notifications and turns\n"
    "/peer status | off NAME | on NAME | resume RA-123  manage mail correspondents\n"
    "/sendas  send external email as the bot or as you (your registered alias)\n"
    "/homeline on | off | status  let the browser retry a blocked page once through your Mac (off by default)\n"
    "/laptop on | off | status  let agents use the agent Chrome on your Mac for sites that block the host "
    "(off by default)\n"
    "/settings  show settings and their sources\n"
    "/settings set timezone IANA_NAME  set your time zone\n"
    "/routes  show background routing and profile order\n"
    "/routes set KIND PROFILE | reset KIND  choose where that work starts\n"
    "/routes set chain PROFILE …|empty | reset chain  set or clear the global order\n"
    "/idle stop|task|hold MINUTES | reset [stop|task|hold|all]  change when the host stops itself (current values: /host)"
)


def set_my_commands_json():
    """Body for Telegram's setMyCommands."""
    return json.dumps({"commands": [{"command": c, "description": d} for c, d in MENU]},
                      separators=(",", ":"))


if __name__ == "__main__":
    print(set_my_commands_json())
