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
    ("new", "Fresh conversation (optionally: /new <agent>)"),
    ("agent", "Current agent, conversation, features"),
    ("account", "Personal/alt login per agent (/account <agent> work)"),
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
    ("sendas", "External email From: Bot or Me"),
]

HELP = (
    "Just type to chat with the agent (it wakes the host if needed). "
    "To schedule something, just ask, e.g. \"every weekday at 9 summarize new commits\"; "
    "you'll get a Confirm button. Photos and documents (up to 20 MB) go to the agent too, "
    "saved in ~/files on the host; ask it to send files back or to delete old ones.\n\n"
    "/new [agent] [message]  start a fresh conversation (drops an unfinished reply)\n"
    "/agent  current agent, conversation and what each agent supports\n"
    "/account [<agent> <main|alt>]  which login each agent uses; switch it (new turns, tasks, jobs)\n"
    "/jobs  background dev/review jobs (/job <id> details, /stopjob <id> cancel)\n"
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
    "/sendas  send external email as the bot or as you (your registered alias)"
)


def set_my_commands_json():
    """Body for Telegram's setMyCommands."""
    return json.dumps({"commands": [{"command": c, "description": d} for c, d in MENU]},
                      separators=(",", ":"))


if __name__ == "__main__":
    print(set_my_commands_json())
