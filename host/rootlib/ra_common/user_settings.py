"""Owner-wide preferences and conditional storage shared by the host and the wake bot."""

import json
import math
import re
from datetime import datetime
from contextlib import nullcontext
from collections.abc import Callable
from dataclasses import dataclass

from ra_common import owner_tz

STATE_KEY = "user-settings/state.json"
PARAMETER = "user-settings"
PROPOSAL_DOMAIN = "ra-settings-request/v1"
COUNT_DOMAIN = "ra-settings-commitment-count/v1"
ADMISSION_DOMAIN = "ra-settings-admission/v1"
HOST_PENDING = ("email", "drive", "calendar", "app", "routing", "home_line")
REQUEST_TTL = 300
CARD_TTL = 86400
NEVER = "never"  # the value of a setting with a `never` text that means "no limit" (e.g. never expire)


MAX_DEV_ROUNDS = 5
APPROVAL = "owner_approval"
DIRECT = "owner_chat"
RESET = object()  # Internal only. Signed requests use a reset flag instead of a value.


@dataclass(frozen=True)
class Setting:
    label: str
    value_type: type
    category: str
    risk: str
    effective: str
    invalid_message: str
    default: object = None
    default_source: str = "registry"  # otherwise the install descriptor key, with default as fallback
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple = ()
    validator: Callable[[object], bool] | None = None  # open sets such as installed IANA zones
    scope: str = ""
    commitment: str = ""
    never: str = ""  # set: the setting also takes NEVER, shown as "never (<this text>)"
    purpose: str = ""  # otherwise use the label and quota scope


REGISTRY = {}


def register(settings):
    """Register a domain's keys once, in this module shared by the host and Lambda."""
    if REGISTRY.keys() & settings.keys():
        raise ValueError("Duplicate setting.")
    REGISTRY.update(settings)


def quota(label, default, minimum, maximum, scope, *, source="registry", commitment="",
          category="quota", effective="next admission"):
    value_type = type(default)
    return Setting(label, value_type, category, APPROVAL, effective,
                   f"Use {'a whole number' if value_type is int else 'a number'} from {minimum} to {maximum}.",
                   default, source, minimum, maximum, scope=scope, commitment=commitment)


def on_off(label, purpose=""):
    return Setting(label, str, "exposure", APPROVAL, "next chat turn", "Use on or off.", "on",
                   choices=("on", "off"), purpose=purpose)


def days_or_never(label, default, minimum, maximum, scope, never):
    """A whole number of days, or NEVER (stored as the string). default: an int or NEVER."""
    return Setting(label, int, "retention", APPROVAL, "next board read",
                   f"Use a whole number from {minimum} to {maximum}, or {NEVER}.", default,
                   minimum=minimum, maximum=maximum, scope=scope, never=never)


def display_count(label, default, minimum, maximum, purpose="", *, effective="next conversation list"):
    return Setting(label, int, "display", DIRECT, effective,
                   f"Use a whole number from {minimum} to {maximum}.", default,
                   minimum=minimum, maximum=maximum, purpose=purpose)


register({
    "timezone": Setting("Time zone", str, "scheduling", APPROVAL, "next turn, tool or new schedule",
                        "Use an IANA time zone such as Asia/Tokyo.", default_source="timezone",
                        validator=owner_tz.valid, purpose="Local time for turns, tools and new schedules"),
})

# Conversation lists have one row of number buttons. Recorded titles have at most 40 characters.
CHAT_DISPLAY = {
    "dev_jobs_recent_count": display_count("Finished dev jobs", 5, 1, 20,
                                          "Number of finished jobs shown after all running and queued jobs",
                                          effective="next job list"),
    "chats_recent_count": display_count("Recent conversations", 5, 1, 8,
                                        "Number of recent conversations shown across chats"),
    "chats_title_chars": display_count("Conversation title characters", 15, 1, 40,
                                       "Characters shown per title in conversation lists"),
}
register(CHAT_DISPLAY)


def policy(key):
    """The trusted declaration is the only grant. Unknown policy never permits a write."""
    spec = REGISTRY.get(key) if isinstance(key, str) else None
    if not spec:
        raise ValueError("Unknown setting.")
    risk = getattr(spec, "risk", None)
    if risk in (APPROVAL, DIRECT):
        return risk
    raise ValueError("Unknown setting policy.")


# Whole messages only. Keep the agent free to propose other wording for an owner tap.
DISPLAY_REQUESTS = {
    "dev_jobs_recent_count": r"set /jobs to show ([0-9]+) (?:finished|completed) jobs",
    "chats_recent_count": r"(?:set /chats to show ([0-9]+) (?:recent )?(?:chats|conversations)"
                          r"|\u8bf7?\u628a\s*/chats\s*\u6539\u6210\u663e\u793a(?:\u6700\u8fd1)?\s*([0-9]+)\s*\u4e2a(?:\u5bf9\u8bdd|\u804a\u5929))",
    "chats_title_chars": r"(?:set /chats title length to ([0-9]+)(?: characters)?"
                         r"|\u8bf7?\u628a\s*/chats\s*\u6807\u9898(?:\u957f\u5ea6)?\s*(?:\u8bbe\u4e3a|\u6539\u6210)\s*([0-9]+)\s*\u4e2a?\u5b57(?:\u7b26)?)",
}


def grant_value(value):
    """Keep reset distinct even from a setting whose literal value is 'reset'."""
    if value is RESET:
        return "!reset"
    return f"={value}" if isinstance(value, str) else str(value)


def owner_request(text, date, order):
    """Bind an explicit request to its key, value and place among owner commands."""
    if type(date) is not int or type(order) is not int or date <= 0 or order < 0:
        return None
    for key, spec in REGISTRY.items():
        try:
            if policy(key) != DIRECT:
                continue
        except ValueError:
            continue
        name = re.escape(key)
        raw = r"[0-9]+" if spec.value_type is int and not spec.never else r"[a-z0-9_+.-]+?"
        phrase = DISPLAY_REQUESTS.get(key)
        forms = rf"set {name} to ({raw})|(?P<reset>reset {name}(?: to default)?)"
        if phrase:
            forms += "|" + phrase
        match = re.fullmatch(rf"(?:please )?(?:{forms})[.\u3002]?", text, re.IGNORECASE)
        if match:
            try:
                value = RESET if match["reset"] else parse(key, match[match.lastindex])
            except ValueError:
                return None
            return f"{key}/{grant_value(value)}/{date}/{order}"
    return None


for tool, label, pending, daily in (
    ("email", "Email drafts", 10, 30),
    ("drive", "Drive share requests", 10, 30),
    ("calendar", "Calendar requests", 10, 30),
    ("app", "App requests", 10, 30),
    ("routing", "Routing proposals", 3, 10),
    ("home_line", "Home line requests", 5, 10),
    ("repo", "Repo creation requests", 5, None),
):
    register({f"{tool}_pending": quota(label, pending, 0, 100, "waiting at once", commitment=tool)})
    if daily is not None:
        register({f"{tool}_proposals": quota(label, daily, 0, 500, "proposals per rolling 24 h")})


HOSTED_ALIASES = ("luna", "deepseek-flash", "deepseek-pro")
for alias in HOSTED_ALIASES:
    key = f"model_gateway_daily_usd_{alias}"
    register({key: quota(alias, 2.0, 0, 1000, "USD per calendar day in the installed time zone, per alias",
                         source=key, category="cost", effective="next model request")})
# host/lib/gateway/gateway_budget.py keeps the same default and range (DEFAULT_MAX_INFLIGHT, MAX_INFLIGHT_RANGE).
register({
    "model_gateway_max_inflight": quota("Hosted model calls", 4, 1, 16,
                                       "in flight at once per alias; more wait up to 2 min",
                                       category="resources", effective="next model request"),
    "telegram_streaming": on_off("Telegram streaming", "Show live reply previews and Stop across Telegram chats"),
    "gpu_runtime_hours": quota("GPU runtime", 4.0, 0.25, 24, "hours per rolling 24 h, set at boot (0 disables cap)",
                               source="gpu_runtime_hours", category="cost", effective="next GPU boot"),
    "mail_auto_turns": quota("Automatic mail turns", 10, 0, 200, "per rolling 24 h"),
    "dev_investigations": quota("Automatic dev failure investigations", 5, 0, 100, "per rolling 24 h"),
    "dev_review_rounds": quota("Dev review rounds", 3, 1, MAX_DEV_ROUNDS,
                               "per job unless specified at start. Review-only jobs get one",
                               effective="next job queued"),
    "dev_jobs_parallel": quota("Parallel dev jobs", 2, 1, 4, "at once, subject to memory and file leases",
                               source="dev_jobs_parallel", category="resources",
                               effective="next queue check. Running jobs continue"),
    "dev_job_timeout_minutes": quota("Dev job timeout", 120, 1, 240, "minutes across all rounds",
                                     category="resources", effective="next job started"),
    "dev_jobs_auto_release_minutes": quota("Dev job file hold", 60, 0, 1440,
                                           "minutes after a run (0 disables expiry)",
                                           source="dev_jobs_auto_release_minutes", category="resources",
                                           effective="next job started. Existing holds keep their deadlines"),
    "tasks_max": quota("Tasks and to-dos", 20, 0, 500, "live, including those awaiting confirmation",
                       source="tasks_max", commitment="schedules"),
    "tasks_min_interval": quota("Recurring schedules", 15, 1, 1440, "minutes between scheduled runs, minimum",
                                commitment="schedules"),
    "followup_pending": quota("Follow-ups", 5, 0, 100, "waiting at once", commitment="schedules"),
    "followup_daily": quota("Follow-ups", 10, 0, 200, "created per owner's local calendar day"),
    "email_total": quota("Outgoing email", 20, 0, 500, "send attempts per rolling 24 h"),
    "email_external": quota("External email", 10, 0, 500, "off-allowlist attempts per rolling 24 h, within total"),
    "mail_refusal_alerts": quota("Mail refusal alerts", 3, 0, 100, "per rolling 24 h"),
    "task_failure_emails": quota("Task failure email", 5, 0, 100, "per rolling 24 h, at most one per task per hour"),
    "decision_wakes": quota("Decision wakes", 6, 0, 100, "per rolling 24 h, at least 10 minutes per conversation"),
    # Chat turns only; host/lib/model_capabilities.py caps it at 2/3 of the profile's observed window.
    "chat_compact_at_tokens": quota("Chat compaction", 200_000, 20_000, 1_000_000,
                                    "target tokens per call for compaction, at most 2/3 of a known window",
                                    category="tokens", effective="next chat turn"),
    "handoff_history_tokens": quota("Handoff history", 100_000, 10_000, 1_000_000,
                                    "tokens of earlier turns carried to a new profile (chars / 4)",
                                    category="tokens", effective="next handoff"),
    # lib/raw_log_retention.py (nightly timer); the transcript store keeps its own 90 days.
    "raw_log_retention_days": quota("Raw CLI logs", 30, 7, 365,
                                    "days each agent CLI's session logs are kept after their last change",
                                    category="retention", effective="next nightly cleanup"),
    "feed_private": on_off("Feed in private chats", "Include the Feed in private chat prompts"),
    "feed_non_private": on_off("Feed in non-private chats", "Include the Feed in non-private chat prompts"),
    # The open-loops board (host/lib/board/, docs/architecture/open-loops.md).
    "board_items_per_turn": quota("Open-loops board", 8, 0, 50, "items shown in each owner turn (0 turns it off)",
                                  category="tokens", effective="next owner turn"),
    "board_owner_ttl_days": days_or_never("Open loops from the owner", NEVER, 1, 365,
                                          "days an owner item is kept after its last update",
                                          "kept until closed"),
    "board_agent_ttl_days": days_or_never("Open loops from the agent", 3, 1, 365,
                                          "days an agent item is kept after its last update",
                                          "kept until closed"),
})

# Protocol and tool ceilings are shared with enforcement. They have no write keys.
CHAT_MESSAGE = 4000
CHAT_CAPTION = 1024
CHAT_FILE = 50 * 1024 * 1024
CHAT_PHOTO = 10 * 1024 * 1024
CHAT_DOWNLOAD = 20 * 1024 * 1024
GITHUB_RATE = 10
GITHUB_RESPONSE = 4 << 20
GITHUB_OUTPUT = 30000
GITHUB_LOG_OUTPUT = 60000
GITHUB_LOGS = 3
GITHUB_LOG_LINE = 400
GITHUB_REQUESTS = 12
GITHUB_EXTENDED_REQUESTS = 20
GPU_STARTS = 12
APPROVAL_DAY = 86400
APPROVAL_HOUR = 3600
PEER_APPROVAL_AGE = 7 * APPROVAL_DAY

SYSTEM_CEILINGS = (
    f"Telegram text · {CHAT_MESSAGE} characters per bridge message",
    f"Telegram captions · {CHAT_CAPTION} characters",
    f"Telegram files · {CHAT_FILE >> 20} MiB outgoing, {CHAT_DOWNLOAD >> 20} MiB incoming",
    f"Telegram photos · {CHAT_PHOTO >> 20} MiB outgoing",
    f"GitHub tool · {GITHUB_RATE} runs per rolling minute",
    f"GitHub tool · {GITHUB_RESPONSE >> 20} MiB per response, {GITHUB_OUTPUT:,} characters of output per run",
    f"GitHub requests · {GITHUB_REQUESTS} per run, {GITHUB_EXTENDED_REQUESTS} for PRs, checks and logs",
    f"GitHub logs · {GITHUB_LOGS} job logs per run, {GITHUB_LOG_LINE} characters per line, {GITHUB_LOG_OUTPUT:,} total",
    f"GPU starts · {GPU_STARTS} attempts per rolling 24 h",
    f"Approval expiry · {APPROVAL_DAY // 3600} h for normal email, Drive, calendar, repo and app updates",
    f"Approval expiry · {PEER_APPROVAL_AGE // APPROVAL_DAY} days for peer email drafts, 5 min to 24 h for app actions",
    f"Approval expiry · {APPROVAL_HOUR // 3600} h for routing and home line proposals and signed tool decisions",
)


def display_value(value):
    return str(value).removesuffix(".0") if type(value) is float else str(value)


def limit_text(key, value):
    """A quota's value with its scope ("3 days ..."); a NEVER value as "never (<its text>)"."""
    spec = REGISTRY[key]
    if spec.never and value == NEVER:
        return f"{NEVER} ({spec.never})"
    return f"{display_value(value)} {spec.scope}"


def limit_lines(snapshot, *, compact=False):
    lines = []
    for key, (value, source) in snapshot.items():
        spec = REGISTRY[key]
        if spec.scope:
            title = key if compact else spec.label
            suffix = "" if compact else f"\n{key}"
            lines.append(f"{title} · {limit_text(key, value)} ({source}){suffix}")
    return lines


def parse(key, raw):
    policy(key)
    spec = REGISTRY[key]
    if not isinstance(raw, str):
        raise ValueError(spec.invalid_message)
    if spec.never and raw.strip().lower() == NEVER:
        return NEVER
    try:
        value = spec.value_type(raw)
    except (ValueError, TypeError):
        raise ValueError(spec.invalid_message) from None
    return validate(key, value)


def rolling_reset(times, limit, window=86400):
    """When the next slot opens, including when a reduction leaves several entries over quota."""
    if 0 < limit <= len(times):
        return sorted(times)[len(times) - limit] + window
    return None


def local_reset(epoch, zone):
    return datetime.fromtimestamp(epoch, zone).strftime("%a %b %d %H:%M %Z") if epoch is not None else None


def host_value(key, snapshot, fallback=None):
    """Read an operational setting. Supply a fallback only where offline operation is intentional."""
    try:
        store, state = snapshot()
        return store.effective(key, state)[0]
    except Exception:  # noqa: BLE001 (both SDK and configuration failures)
        if fallback is not None:
            return fallback
        from ra_common import Failed
        raise Failed(f"{REGISTRY[key].label} limit is unavailable. Try again.") from None


class CommitmentConflict(ValueError):
    def __init__(self, key, value, reason):
        super().__init__(f"{REGISTRY[key].label} · {display_value(value)} {REGISTRY[key].scope}. {reason}")


class Conflict(ValueError):
    def __init__(self):
        super().__init__("Settings changed. Try again.")


def validate(key, value):
    policy(key)
    spec = REGISTRY[key]
    if spec.never and value == NEVER:
        return value
    if (type(value) is not spec.value_type and not (spec.value_type is float and type(value) is int)
            or (spec.minimum is not None and not spec.minimum <= value <= spec.maximum)
            or (spec.choices and value not in spec.choices)
            or (spec.validator and not spec.validator(value))):
        raise ValueError(spec.invalid_message)
    return value


def dev_install_default(key, settings):
    """Bound the original agent_settings strings the same way on the host and wake bot."""
    spec = REGISTRY[key]
    try:
        value = int(str(settings.get(key, "")))
    except ValueError:
        return spec.default
    return validate(key, max(spec.minimum, min(spec.maximum, value)))


def host_config(ssm, name):
    parameter = ssm.get_parameter(Name=f"/{name}/{PARAMETER}")
    return json.loads(parameter["Parameter"]["Value"])


def host_store(boto3, region, name):
    """Read the shared runtime store using the host's settings descriptor."""
    from botocore.config import Config

    if not region:
        raise LookupError("No AWS region configured.")
    config = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
    ssm = boto3.client("ssm", region_name=region, config=config)
    descriptor = host_config(ssm, name)
    s3 = boto3.client("s3", region_name=region, config=config)

    def gpu_default():
        if descriptor.get("gpu_runtime_default_parameter"):
            return gpu_install_cap(lambda: ssm.get_parameter(Name=f"/{name}/gpu-model/runtime-default"))
        return None

    return Store(s3, descriptor["bucket"], descriptor,
                 gpu_default=gpu_default)


def gpu_install_cap(get_parameter):
    """A GPU setup may publish its pre-existing local cap as the install default."""
    from botocore.exceptions import ClientError

    try:
        raw = get_parameter()["Parameter"]["Value"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ParameterNotFound":
            return None
        raise
    if raw == "default":
        return None
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise ValueError("Invalid installed GPU runtime limit.")
    return value


class Store:
    def __init__(self, s3, bucket, defaults, put_versioned=None, check=None, guard=None, gpu_default=None):
        self.s3 = s3
        self.bucket = bucket
        self.defaults = defaults
        self.put_versioned = put_versioned
        self.check = check
        self.guard = guard or (lambda key: nullcontext())
        self.gpu_default = gpu_default

    def read(self, key=STATE_KEY):
        """Return state and its ETag. A scoped ListBucket grant can make a missing key return 403."""
        if not self.bucket:
            return {}, None
        from botocore.exceptions import ClientError

        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404"):
                return {}, None
            if code in ("AccessDenied", "403"):
                found = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=key, MaxKeys=1)
                if not any(item["Key"] == key for item in found.get("Contents", [])):
                    return {}, None
                obj = self.s3.get_object(Bucket=self.bucket, Key=key)
            else:
                raise
        return json.loads(obj["Body"].read()), obj["ETag"]

    def default(self, key):
        spec = REGISTRY[key]
        if key == "gpu_runtime_hours" and self.gpu_default:
            installed = self.gpu_default()
            if installed is not None:
                return installed
        if spec.default_source == "registry":
            return validate(key, spec.default)
        if key in ("dev_jobs_parallel", "dev_jobs_auto_release_minutes"):
            return dev_install_default(key, self.defaults)
        value = self.defaults.get(spec.default_source, spec.default)
        if spec.never and value == NEVER:
            return value
        # Existing install overrides predate the bounds on owner edits.
        if type(value) is spec.value_type or (spec.value_type is float and type(value) is int):
            if spec.value_type is str:
                return validate(key, value)
            if math.isfinite(value) and value >= 0:
                return value
        return spec.default if spec.default is not None else validate(key, value)

    def effective(self, key, state=None):
        if state is None:
            state, _ = self.read()
        values = state.get("values", {})
        if key in values:
            value = values[key]
            # The old registry allowed up to ten. Bound reads only, never new writes.
            if key == "dev_review_rounds" and type(value) is int:
                value = min(value, MAX_DEV_ROUNDS)
            return validate(key, value), "stored"
        return self.default(key), "default"

    def preferences(self):
        """The settings outside the limits view, with their sources, from one read."""
        state, _ = self.read()
        fields = []
        for key, spec in REGISTRY.items():
            if not spec.scope:
                value, source = self.effective(key, state)
                fields.append((spec.label, f"{value} ({source})"))
        return fields

    def snapshot(self, state=None):
        if state is None:
            state, _ = self.read()
        return {key: self.effective(key, state) for key in REGISTRY}

    def _target(self, key, change):
        """Use the same default validation as an unset key, including pre-existing install caps."""
        if change is not RESET:
            return validate(key, change)
        policy(key)
        return self.default(key)

    @staticmethod
    def _update_override(state, key, change):
        if change is RESET:
            state.get("values", {}).pop(key, None)
        else:
            state.setdefault("values", {})[key] = change

    def check_change(self, key, value, state):
        if not REGISTRY[key].commitment:
            return
        current = self.effective(key, state)[0]
        tighter = value > current if key == "tasks_min_interval" else value < current
        if tighter:
            if not self.check:
                raise CommitmentConflict(key, value, "Existing commitments could not be checked. Try again.")
            self.check(key, value)

    def write(self, state, etag):
        if not self.bucket or self.put_versioned is None:
            raise OSError("Settings storage is unavailable.")
        if not self.put_versioned(STATE_KEY, state, etag):
            raise Conflict()

    def set(self, key, value, order):
        self._set(key, value, order)

    def apply_direct(self, key, value, order, request_id, issued, base_etag, now):
        """Only the verified root request can carry an authenticated owner's original order."""
        if policy(key) != DIRECT:
            raise ValueError("This setting requires approval.")
        if not (isinstance(order, list) and len(order) == 2 and all(type(n) is int for n in order)
                and order[0] > 0 and order[1] >= 0):
            raise ValueError("Invalid settings request.")
        if not -30 <= now - order[0] < REQUEST_TTL:
            raise ValueError("This owner message is out of date. Send the request again.")
        self._set(key, value, tuple(order), proposal_order=(issued, request_id), base_etag=base_etag)

    def _set(self, key, value, order, *, proposal_order=None, base_etag=None):
        target = self._target(key, value)
        with self.guard(key):
            state, etag = self.read()
            if proposal_order is not None:
                # A tap has only second precision. Refuse an ambiguous tie with the message.
                if (etag != base_etag or proposal_order <= tuple(state.get("proposal_order", ()))
                        or order[0] == state.get("last_applied_at")):
                    raise Conflict()
                state["proposal_order"] = proposal_order
            if order <= tuple(state.get("command_order", ())) or order[0] < state.get("last_applied_at", 0):
                raise ValueError("This settings command is out of date.")
            self.check_change(key, target, state)
            state["command_order"] = order
            state.get("pending", {}).pop(key, None)
            self._update_override(state, key, value)
            self.write(state, etag)

    def stage(self, key, value, request_id, issued, now, trace_id):
        target = self._target(key, value)
        state, etag = self.read()
        order = (issued, request_id)
        if order <= tuple(state.get("proposal_order", ())):
            raise ValueError("This settings request is out of date.")
        current, source = self.effective(key, state)
        if value is RESET and source == "default":
            raise ValueError("This setting already follows the default.")
        if value is not RESET and target == current:
            raise ValueError("That value is already in use.")
        self.check_change(key, target, state)
        proposal = {"id": request_id, "current": current, "value": target, "expires": now + CARD_TTL,
                    "trace_id": trace_id}
        if value is RESET:
            proposal["reset"] = True
        state["proposal_order"] = order
        state.setdefault("pending", {})[key] = proposal
        self.write(state, etag)
        return proposal

    def decide(self, state, etag, key, apply, now):
        """Consume a proposal against the same state the adapter checked for its tap."""
        with self.guard(key) if apply else nullcontext():
            proposal = state["pending"][key]
            if apply:
                change = RESET if proposal.get("reset") else proposal["value"]
                value = self._target(key, change)
                if value != proposal["value"]:
                    raise Conflict()  # The default changed since the owner saw the preview.
                try:
                    self.check_change(key, value, state)
                except CommitmentConflict:
                    # End the declined card even if its delivery result is lost.
                    state["pending"].pop(key)
                    self.write(state, etag)
                    raise
                state["last_applied_at"] = now
                self._update_override(state, key, change)
            state["pending"].pop(key)
            self.write(state, etag)
