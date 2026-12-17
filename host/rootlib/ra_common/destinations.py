"""Stable routing references shared by the host and the wake bot. No runtime settings or credentials."""

from dataclasses import dataclass
import re

ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")
CHAIN = "chain"
CHAT = "chat"
FALLBACK_MODES = ("down", "top", "none")
MAX_CHAIN = 24
BINDINGS = re.compile(r"^ACCOUNT_BINDINGS=(single|multi)\s*$", re.M)
ACCOUNT = re.compile(r"[a-z][a-z0-9]{0,15}")  # an account name: a dir suffix and a profile ID part
FALLBACK_ACCOUNTS = ("main",)  # an install without agent_settings.accounts has one login per provider
MULTI_ACCOUNT_AGENTS = ("claude", "codex")  # the built-in profiles with one ID per configured account
CHAT_MODELS = re.compile(r'^CHAT_MODELS="([a-z0-9=_. -]*)"\s*$', re.M)
MODEL_WORD = re.compile(r"[a-z0-9]+")
MODEL_ALIAS = re.compile(r"[a-z0-9_.-]{1,96}")


def binding_kind(provider_text):
    """The provider's declared login capability, if any."""
    match = BINDINGS.search(provider_text)
    return match[1] if match else None


def chat_models(provider_text):
    """Map declared chat model words to aliases in order, keeping the first valid declaration."""
    match = CHAT_MODELS.search(provider_text or "")
    models = {}
    for pair in match[1].split() if match else ():
        word, _, alias = pair.partition("=")
        if MODEL_WORD.fullmatch(word) and MODEL_ALIAS.fullmatch(alias):
            models.setdefault(word, alias)
    return models


@dataclass(frozen=True)
class Ref:
    id: str


@dataclass(frozen=True)
class Destination:
    ref: Ref
    agent: str
    account: str | None
    alias: str | None = None
    name: str | None = None
    sandbox: str | None = None
    review_model: str | None = None

    @property
    def label(self):
        return self.name or (f"{self.agent} ({self.account})" if self.account else self.agent)

    def binding(self, default_account):
        """The login this profile uses: its account, else the install's default (first) account."""
        return self.account or default_account


def builtin(id_, agent, account=None, alias=None, name=None):
    return Destination(Ref(id_), agent, account, alias, name)


def parse_accounts(value):
    """agent_settings.accounts as a tuple of names, order kept: a comma-separated string (like every
    agent_settings value) or a list. Invalid names and repeats are dropped; none left -> FALLBACK_ACCOUNTS.
    The first name is the default account."""
    items = value.split(",") if isinstance(value, str) else value if isinstance(value, (list, tuple)) else ()
    names = [str(v).strip() for v in items if isinstance(v, str)]
    return tuple(dict.fromkeys(n for n in names if ACCOUNT.fullmatch(n))) or FALLBACK_ACCOUNTS


def builtins(accounts):
    """The built-in profiles for an install with these accounts (parse_accounts). IDs are persisted:
    <agent>-<account> for each multi-account agent and account, then the gateway profiles. Display names,
    login bindings and aliases may evolve independently."""
    return {
        d.ref: d for d in (
            *(builtin(f"{agent}-{account}", agent, account) for agent in MULTI_ACCOUNT_AGENTS for account in accounts),
            builtin("deepseek-flash", "deepseek", alias="deepseek-flash", name="DeepSeek Flash"),
            builtin("deepseek-pro", "deepseek", alias="deepseek-pro", name="DeepSeek Pro"),
            builtin("local", "local"),
        )
    }


def install_builtins():
    """builtins() for this install's configured accounts. Host code and root tools only: the wake bot has no
    install config and always passes a registry."""
    from ra_common import account_list

    return account_list.builtins()


def resolve(ref, registry=None):
    """Registry entries supplied by the caller must come from trusted configuration."""
    return (install_builtins() if registry is None else registry).get(ref)


def find(agent, account, alias=None, *, registry=None):
    return next((d for d in (install_builtins() if registry is None else registry).values()
                 if (d.agent, d.account, d.alias) == (agent, account, alias)), None)


def task_profile_id(value):
    if value is not None and (not isinstance(value, str) or not ID.fullmatch(value)):
        raise ValueError("Use a valid profile ID.")
    return value


def task_profile_name(id_, name):
    """Optional display metadata from a root-signed task request."""
    return name if id_ and valid_profile_name(name) else None


def task_profile_label(id_, name=None):
    id_ = id_ or "default"
    return f"{name} · {id_}" if name and name != id_ else id_


def task_profile_fields(id_, catalog):
    """Display metadata for a current pin. A null entry marks a retired ID."""
    if not id_ or id_ == "default":
        return {}
    if catalog is None:
        return {"profile_status": "catalog unavailable"}
    if id_ not in catalog:
        return {"profile_status": "unavailable"}
    if catalog[id_] is None:
        return {"profile_status": "retired"}
    if name := task_profile_name(id_, catalog[id_]):
        return {"profile_name": name}
    return {"profile_status": "unavailable"}


def task_list_text(heading, cards, catalog=None):
    """Render current pins into the scheduled task cards supplied by the wake bot."""
    blocks = [heading]
    for text, id_ in cards:
        if id_:
            fields = task_profile_fields(id_, catalog)
            label = task_profile_label(id_, fields.get("profile_name"))
            if status := fields.get("profile_status"):
                label += f" ({status})"
            text += f"\n  Profile: {label}"
        blocks.append(text)
    return "\n\n".join(blocks)


def legacy_task_pin(task, accounts):
    """Keep verified older pins. accounts: the install's (parse_accounts). Explicit default-account logins
    omitted the account field."""
    agent = task.get("agent")
    if not isinstance(agent, str) or not agent or agent == "auto":
        return None
    if re.fullmatch(r"p-[0-9a-f]{24}", agent):
        return agent
    if task.get("account_source") != "explicit":
        return None
    account = task.get("account") or accounts[0]
    registry = builtins(accounts)
    if account == accounts[0] and agent in ("local", "deepseek"):
        target = resolve(Ref("local" if agent == "local" else "deepseek-flash"), registry)
    else:
        target = find(agent, account, registry=registry)
    return target.ref.id if target else None


def legacy_task_account_unverified(task):
    return bool(task.get("account") and task.get("account_source") not in ("explicit", "inherited"))


def chain_ids(value):
    """Validate persisted and signed identity lists without requiring the registry to be available."""
    if not isinstance(value, list) or len(value) > MAX_CHAIN or any(
        not isinstance(id_, str) or not ID.fullmatch(id_) for id_ in value
    ) or len(set(value)) != len(value):
        raise ValueError("use distinct destination IDs")
    return value


def chain_argument(words):
    if list(words) == ["empty"]:
        return ""
    words = list(words)
    if (not 0 < len(words) <= MAX_CHAIN or len({word.lower() for word in words}) != len(words)
            or any(not ID.fullmatch(word.lower()) for word in words)):
        raise ValueError("use profile names or IDs")
    return ",".join(words)


def route_argument(kind, words):
    """Parse a profile and optional fallback mode."""
    words = list(words)
    mode = words.pop().lower() if (len(words) > 1 or kind == CHAT) and words and words[-1].lower() in FALLBACK_MODES else ""
    if kind == CHAT and mode and not words:
        return "", "", mode
    if kind != CHAT and len(words) == 1 and valid_profile_name(words[0]):
        return words[0], "", mode
    raise ValueError("use a profile and optional fallback mode, or a fallback mode for chat")


def valid_profile_name(value):
    return isinstance(value, str) and 0 < len(value) <= 60 and value.strip() == value and value.isprintable()


PROFILE_COMMAND_DOMAIN = "ra-profile-command/v1"


def profile_command_payload(token):
    """Encode the owner request to prepare a profile preview."""
    return "\n".join([token["act"], token["op"], token["source"], token["name"],
                      token["n"], str(token["iat"]), str(token["exp"]), token["u"]])


def profile_command_input(token):
    return f"{PROFILE_COMMAND_DOMAIN}\n{profile_command_payload(token)}".encode("utf-8")
