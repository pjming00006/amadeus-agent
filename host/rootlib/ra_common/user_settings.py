"""Owner-wide preferences and conditional storage shared by the host and the wake bot."""

import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass

from ra_common import owner_tz

STATE_KEY = "user-settings/state.json"
PARAMETER = "user-settings"
PROPOSAL_DOMAIN = "ra-settings-request/v1"
REQUEST_TTL = 300
CARD_TTL = 86400


@dataclass(frozen=True)
class Setting:
    label: str
    value_type: type
    validator: Callable[[object], bool]
    default_source: str
    risk: str
    invalid_message: str


REGISTRY = {
    "timezone": Setting("Time zone", str, owner_tz.valid, "timezone", "owner_approval",
                        "Use an IANA time zone such as Asia/Tokyo."),
}


class Conflict(ValueError):
    def __init__(self):
        super().__init__("Settings changed. Try again.")


def validate(key, value):
    spec = REGISTRY.get(key) if isinstance(key, str) else None
    if not spec:
        raise ValueError("Unknown setting.")
    if not isinstance(value, spec.value_type) or not spec.validator(value):
        raise ValueError(spec.invalid_message)
    return value


def host_config(ssm, name):
    parameter = ssm.get_parameter(Name=f"/{name}/{PARAMETER}")
    return json.loads(parameter["Parameter"]["Value"])


def host_store(boto3, region, project):
    """Read the shared runtime store using the host's settings descriptor."""
    from botocore.config import Config

    if not region:
        raise LookupError("No AWS region configured.")
    config = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
    ssm = boto3.client("ssm", region_name=region, config=config)
    descriptor = host_config(ssm, project)
    s3 = boto3.client("s3", region_name=region, config=config)
    return Store(s3, descriptor["bucket"], descriptor)


class Store:
    def __init__(self, s3, bucket, defaults, put=None):
        self.s3 = s3
        self.bucket = bucket
        self.defaults = defaults
        self.put = put

    def read(self):
        """Return state and its ETag. A scoped ListBucket grant can make a missing key return 403."""
        if not self.bucket:
            return {}, None
        from botocore.exceptions import ClientError

        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=STATE_KEY)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404"):
                return {}, None
            if code in ("AccessDenied", "403"):
                found = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=STATE_KEY, MaxKeys=1)
                if not any(item["Key"] == STATE_KEY for item in found.get("Contents", [])):
                    return {}, None
                obj = self.s3.get_object(Bucket=self.bucket, Key=STATE_KEY)
            else:
                raise
        return json.loads(obj["Body"].read()), obj["ETag"]

    def default(self, key):
        return validate(key, self.defaults.get(REGISTRY[key].default_source))

    def snapshot(self, state=None):
        if state is None:
            state, _ = self.read()
        values = state.get("values", {})
        result = {}
        for key in REGISTRY:
            if key in values:
                result[key] = (validate(key, values[key]), "stored")
            else:
                result[key] = (self.default(key), "default")
        return result

    def write(self, state, etag):
        if not self.bucket or self.put is None:
            raise OSError("Settings storage is unavailable.")
        condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        # Make every mutation a new generation, including ones that restore the original value.
        if self.put(STATE_KEY, dict(state, revision=secrets.token_hex(16)),
                    conflict_is_stale=True, **condition) is None:
            raise Conflict()

    def set(self, key, value, order):
        validate(key, value)
        state, etag = self.read()
        if order <= tuple(state.get("command_order", ())) or order[0] < state.get("last_applied_at", 0):
            raise ValueError("This settings command is out of date.")
        state["command_order"] = order
        state.get("pending", {}).pop(key, None)
        state.setdefault("values", {})[key] = value
        self.write(state, etag)

    def stage(self, key, value, request_id, issued, now, trace_id):
        validate(key, value)
        state, etag = self.read()
        order = (issued, request_id)
        if order <= tuple(state.get("proposal_order", ())):
            raise ValueError("This settings request is out of date.")
        current = self.snapshot(state)[key][0]
        if value == current:
            raise ValueError("That value is already in use.")
        proposal = {"id": request_id, "current": current, "value": value, "expires": now + CARD_TTL,
                    "trace_id": trace_id}
        state["proposal_order"] = order
        state.setdefault("pending", {})[key] = proposal
        self.write(state, etag)
        return proposal

    def decide(self, state, etag, key, apply, now):
        """Consume a proposal against the same state the adapter checked for its tap."""
        proposal = state["pending"].pop(key)
        if apply:
            state["last_applied_at"] = now
            state.setdefault("values", {})[key] = validate(key, proposal["value"])
        self.write(state, etag)
