"""Root-owned named destinations. Only approved ra-routes changes write this file."""

from dataclasses import asdict, dataclass, replace
import json
import os
import re
import secrets

from ra_common import Failed, Refused, account_list, files, routes
from ra_common.destinations import ID, Ref, chat_models
from ra_common.text import hidden_char

PROFILE_ID = re.compile(r"p-[0-9a-f]{24}")
ALIAS = re.compile(r"[A-Za-z0-9_.-]{1,96}")
NATIVE_MODEL_AGENTS = ("claude", "codex")
CODEX_AGENTS = ("codex", "deepseek", "local")
SANDBOX_LEVELS = ("workspace-write", "danger-full-access")
EFFECTIVE_SANDBOX_LEVELS = (*SANDBOX_LEVELS, "read-only")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
# IDs are shared with the capability catalog. The adapter owns the alias for each model word.
LOCAL_DESTINATION_IDS = {"qwen": "local-qwen", "luna": "local-luna",
                         "flash": "local-deepseek-flash", "pro": "local-deepseek-pro"}
FILENAME = "profiles.json"
MAX_PROFILES = 256  # Includes retired IDs, which must never be recycled.
MAX_FILE = 256 * 1024


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    agent: str
    account: str | None
    alias: str | None
    defaults: dict
    revision: int = 1
    retired: bool = False
    sandbox: str | None = None
    review_model: str | None = None

    def record(self):
        data = encode(self)
        if self.review_model is None:
            del data["review_model"]
        return data


def validate_model(agent, account, value):
    if agent not in NATIVE_MODEL_AGENTS or account not in account_list.names():
        raise ValueError("Model pins are supported for Claude and Codex profiles.")
    if value is not None and (not isinstance(value, str) or not MODEL.fullmatch(value)):
        raise ValueError("Use a model name of up to 96 letters, digits, dots, underscores or hyphens, starting with a letter or digit.")
    return value


def validate_sandbox(agent, value):
    if agent not in CODEX_AGENTS:
        raise ValueError("Sandbox settings are supported for Codex, DeepSeek and local profiles.")
    if value is not None and value not in SANDBOX_LEVELS:
        raise ValueError("Use workspace-write or danger-full-access.")
    return value


def effective_sandbox(agent, sandbox, settings, *, readonly=False):
    if agent not in CODEX_AGENTS:
        return None
    if readonly:
        return "read-only"
    legacy = settings.get(f"{agent}_chat_sandbox")
    return sandbox or (legacy if legacy in EFFECTIVE_SANDBOX_LEVELS else "workspace-write")


def sandbox_label(agent, sandbox, settings):
    level = effective_sandbox(agent, sandbox, settings)
    return f" · Sandbox: {level}" if level else ""


def validate_name(value, profiles, id_=None):
    if not isinstance(value, str) or not ID.fullmatch(value.lower()) or not value.isascii():
        raise ValueError("Use 1 to 32 letters, digits, hyphens or underscores, starting with a letter.")
    name = value.casefold()
    reserved = {ref.id for ref in account_list.builtins()} | set(LOCAL_DESTINATION_IDS.values())
    if ((name != id_ and (name in reserved or PROFILE_ID.fullmatch(name)))
            or name == "empty"):
        raise ValueError("That profile name is reserved. Choose another name.")
    if any(not p.retired and p.id != id_ and p.name.casefold() == name for p in profiles.values()):
        raise ValueError("That profile name is already in use.")
    return value


def validate_defaults(value, validate_preferences):
    defaults = validate_preferences(value)
    if "requires" in defaults:
        raise ValueError("Set capability requirements on the task.")
    return defaults


def new_profile(name, target, defaults, profiles, review_model=None):
    if len(profiles) >= MAX_PROFILES:
        raise Refused("The profile registry has reached its limit.")
    id_ = "p-" + secrets.token_hex(12)
    while id_ in profiles:
        id_ = "p-" + secrets.token_hex(12)
    return Profile(id_, name, target.agent, target.account, target.alias, defaults, review_model=review_model)


def active(profiles, id_):
    profile = profiles.get(id_)
    if profile is None:
        raise Refused("This profile ID is unknown.")
    if profile.retired:
        raise Refused("This profile is retired.")
    return profile


def prepare_edit(profile, **changes):
    return replace(profile, revision=profile.revision + 1, **changes)


def apply_edit(profiles, before, after):
    """Compare the approved revision under the same lock used by route changes."""
    current = profiles.get(after.id)
    if current != before:
        raise Refused("The profile changed after this proposal. Ask for a new preview.")
    if current is None and len(profiles) >= MAX_PROFILES:
        raise Refused("The profile registry has reached its limit.")
    if not after.retired and (before is None or before.name != after.name):
        validate_name(after.name, profiles, after.id)
    return profiles | {after.id: after}


def decode(record, validate_preferences):
    fields = Profile.__dataclass_fields__.keys()
    optional = {"sandbox", "review_model"}
    if not isinstance(record, dict) or record.keys() - optional != fields - optional:
        raise ValueError("Invalid profile record.")
    p = Profile(**record)
    if (not isinstance(p.id, str) or not (PROFILE_ID.fullmatch(p.id) or Ref(p.id) in account_list.builtins()
                                                    or p.id in LOCAL_DESTINATION_IDS.values())
            or not isinstance(p.agent, str) or not routes.AGENT.fullmatch(p.agent)
            or p.account not in (None, *account_list.names())
            or (p.alias is not None and (not isinstance(p.alias, str) or not ALIAS.fullmatch(p.alias)))
            or type(p.revision) is not int or p.revision < 1
            or type(p.retired) is not bool):
        raise ValueError("Invalid profile record.")
    # Older catalogs allowed display names with spaces and duplicate names.
    if not isinstance(p.name, str) or not 0 < len(p.name) <= 60 or p.name != p.name.strip() or any(
        hidden_char(c) for c in p.name
    ):
        raise ValueError("Invalid profile name.")
    if "sandbox" in record:
        if p.sandbox is None:
            raise ValueError("Use workspace-write or danger-full-access.")
        validate_sandbox(p.agent, p.sandbox)
    if p.review_model is not None:
        if not PROFILE_ID.fullmatch(p.id):
            raise ValueError("Only custom profiles support a review model.")
        validate_model(p.agent, p.account, p.review_model)
    return replace(p, defaults=validate_defaults(p.defaults, validate_preferences))


def encode(profile):
    record = asdict(profile)
    if profile.sandbox is None:
        del record["sandbox"]
    return record


def load(directory, validate_preferences, owner=0):
    path = os.path.join(directory, FILENAME)
    try:
        raw = files.read_private(path, parent=directory, limit=MAX_FILE, exact_owner=owner)
    except FileNotFoundError:
        return {}
    except OSError:
        raise Failed(f"Could not read {path}.") from None
    try:
        data = json.loads(raw)
        if (not isinstance(data, dict) or data.keys() != {"v", "profiles"} or type(data["v"]) is not int
                or data["v"] != 1 or not isinstance(data["profiles"], list) or len(data["profiles"]) > MAX_PROFILES):
            raise ValueError
        records = [decode(p, validate_preferences) for p in data["profiles"]]
        profiles = {p.id: p for p in records}
        if len(profiles) != len(records):
            raise ValueError
        return profiles
    except (ValueError, RecursionError):
        raise Failed(f"{path} contains invalid profiles.") from None


def save(directory, profiles):
    files.ensure_dir(directory, mode=0o755)
    data = {"v": 1, "profiles": [profiles[key].record() for key in sorted(profiles)]}
    files.write_private(os.path.join(directory, FILENAME), json.dumps(data, ensure_ascii=False), mode=0o644)


def builtins(destinations, local_provider):
    """Extend the shared catalog with the local adapter's declared exact aliases."""
    result = {ref: replace(dest, name=ref.id) for ref, dest in destinations.builtins(account_list.names()).items()}
    for model, alias in chat_models(local_provider).items():
        if model in LOCAL_DESTINATION_IDS:
            ref = destinations.Ref(LOCAL_DESTINATION_IDS[model])
            result.setdefault(ref, destinations.Destination(ref, "local", None, alias, ref.id))
    return result


def registry(profiles, destinations, local_provider=None):
    """Extend the routing registry without changing built-in tuple matching."""
    result = builtins(destinations, local_provider)
    for p in profiles.values():
        ref = destinations.Ref(p.id)
        if ref in result:
            dest = result[ref]
            result[ref] = replace(dest, name=p.name, sandbox=p.sandbox if dest.agent == p.agent else None)
        elif not p.retired and PROFILE_ID.fullmatch(p.id):
            result[ref] = destinations.Destination(ref, p.agent, p.account, p.alias, p.name,
                                                   sandbox=p.sandbox, review_model=p.review_model)
    return result


def resolve_name(registry, value, *, missing_ok=False):
    """Resolve a stable ID first, then an unambiguous profile name."""
    if target := registry.get(Ref(value.lower())):
        return target
    matches = [dest for dest in registry.values() if dest.label.casefold() == value.casefold()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise Refused("That profile name is ambiguous. Use its ID.")
    if missing_ok:
        return None
    raise Refused("That profile is unknown or retired.")


def route_references(state, id_):
    kinds = [routes.LABELS[kind] for kind, rule in state["rules"].items() if rule.get("ref") == id_]
    if id_ in (chain := state.get("chain") or ()):
        kinds.append(f"Global chain rank {chain.index(id_) + 1}")
    return kinds


def describe(profile, summarize_defaults, settings):
    model = f" · Model: {profile.alias}" if profile.agent in NATIVE_MODEL_AGENTS and profile.alias else ""
    review = f" · Review model: {profile.review_model}" if profile.review_model else ""
    sandbox = sandbox_label(profile.agent, profile.sandbox, settings)
    inherited = " (default)" if sandbox and profile.sandbox is None else ""
    return f"{profile.name}{model}{review}{sandbox}{inherited} · {summarize_defaults(profile.defaults)}"
