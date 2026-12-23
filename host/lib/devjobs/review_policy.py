"""Select review rules and grade finding facts using the target branch's review policy."""

import json
import re

from devjobs.dev_job_leases import matches_path
from devjobs.dev_job_pr import SEVERITIES, blocking_findings
from ra_common import overrides

POLICY_PATH = "docs/REVIEW-POLICY.md"
POLICY_BLOCK = re.compile(r"^```json review-policy\n(.*?)\n```$", re.M | re.S)
RULE_BULLET = re.compile(r"^- \*\*(R-[A-Z]+-\d+) · ", re.M)
STRUCTURED_FIELDS = {"effect", "trigger", "rule"}
TRIGGERS = ("normal", "rare", "owner_only_rare")
OWNER_DECISION = r"Owner decision(?: \d{4}-\d{2}-\d{2})?: "
BRIEF_RISK = r"[^.!?;:\s][^.!?;:]*"
BRIEF_ACCEPTANCE = re.compile(
    rf"(?:[-*] )?(?:(?:{OWNER_DECISION})?(?:Grade|Accept) {BRIEF_RISK} as"
    rf"|{OWNER_DECISION}(?:The|This|That) {BRIEF_RISK} is) (?:a )?follow-?up\.?", re.I
)
BRIEF_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def brief_accepts(task, quote):
    if not isinstance(quote, str) or not BRIEF_ACCEPTANCE.fullmatch(quote):
        return False
    fence = ""
    quoted = False
    for line in task.splitlines():
        marker = BRIEF_FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
            quoted = False
        elif line.lstrip().startswith(">"):
            # A block quote's paragraph can continue without the > marker.
            quoted = True
        elif not line.strip():
            quoted = False
        elif not quoted and line == quote:
            return True
    return False


def apply_overrides(result, record, note):
    """Grade the findings the owner decided on as decided, after any policy grade. A finding names its decision by
    quoting it in owner_override; only root's record counts, so an unknown quote changes nothing. A merge conflict
    always blocks. That the quote fits the finding is only the reviewer's claim, so no finding disappears: each keeps
    the owner's line (owner_decision), and an ignored one moves to result["set_aside"], published after the findings.
    A blocker goes no lower than a listed followup, and result["blockers_lowered"] counts those."""
    decided = {overrides.key(f["finding"]): f for f in record["findings"]}
    kept, aside, lowered = [], [], 0
    for index, finding in enumerate(result["findings"], 1):
        match = decided.get(overrides.key(finding.pop("owner_override", None)))
        if finding.get("policy_case") == "merge_conflict" or finding.get("file") == "merge":
            match = None
        decision = match and match["decision"]
        if match:
            finding["owner_decision"] = f"{decision}: {match['finding']}"
        if decision == "followup" or (decision == "ignore" and finding.get("severity") == "blocker"):
            lowered += finding.get("severity") == "blocker"
            finding["severity"], decision = "followup", "followup"
        elif decision == "fix" and finding.get("severity") in ("minor", "followup"):
            finding["severity"] = "major"
        if decision:
            note(f"Review finding {index} graded by owner override: {decision}.")
        (aside if decision == "ignore" else kept).append(finding)
    result["findings"] = kept
    if aside:
        result["set_aside"] = aside
    if lowered:
        result["blockers_lowered"] = lowered
    result["verdict"] = "changes" if blocking_findings(result) else "approve"


def load(git, base, head, changed_paths=None):
    """The policy on commit `base` (so a proposed edit can't change its own review rules) and the rules that apply to
    the change: (None, ()) when the base has none. git(*args) runs in a checkout that has both commits. ValueError,
    KeyError or TypeError: the base's policy is invalid."""
    if not git("ls-tree", base, "--", POLICY_PATH):
        return None, ()
    source = git("show", f"{base}:{POLICY_PATH}")
    if not POLICY_BLOCK.search(source):
        return None, ()  # the base may still have only the prose policy
    policy = ReviewPolicy(source)
    if changed_paths is None:
        changed_paths = git("diff", "--name-only", "--no-renames", "-z", f"{base}...{head}").split("\0")[:-1]
    return policy, policy.select(changed_paths)


class ReviewPolicy:
    def __init__(self, text):
        block = POLICY_BLOCK.search(text)
        if not block:
            raise ValueError("Missing review-policy JSON block")
        config = json.loads(block[1])
        self.matrix = config["matrix"]
        self.cases = config["cases"]
        self.strict_marker = config["strict_rare_marker"]
        self.honor_brief_acceptance = config.get("honor_brief_acceptance") is True
        self.rules = config["rules"]

        prose = text[:block.start()]
        assumptions = prose.index("## Operating assumptions")
        areas = prose.index("## Rules by area", assumptions)
        overrides = prose.index("## Task overrides", areas)
        examples = prose.index("## Calibration examples", overrides)
        self.globals = prose[assumptions:areas].strip()
        self.overrides = prose[overrides:examples].strip()
        area_text = prose[areas:overrides]
        bullets = list(RULE_BULLET.finditer(area_text))
        self.area_rules = {bullet[1]: area_text[bullet.start():end].strip()
                           for bullet, end in zip(bullets, [b.start() for b in bullets[1:]] + [len(area_text)])}
        if self.rules.keys() != self.area_rules.keys():
            raise ValueError("Review policy rule IDs must match the area rules")

    def select(self, paths):
        paths = [path.split("/") for path in paths]
        return frozenset(rule for rule, scope in self.rules.items()
                         if scope["global"] or any(matches_path(path, glob.split("/"))
                                                   for glob in scope["globs"] for path in paths))

    def strict_rare(self, task):
        return any(line.strip() == self.strict_marker for line in task.splitlines())

    def prompt(self, selected, task):
        rules = "\n".join(prose for rule, prose in self.area_rules.items() if rule in selected)
        marker = f"\n\nActive task override: {self.strict_marker}" if self.strict_rare(task) else ""
        return (f"\n\n# Review policy for this diff\n\n{self.globals}\n\n## Applicable area rules\n\n"
                f"{rules}\n\n{self.overrides}{marker}\n")

    def grade(self, finding, task):
        """Return the policy severity, or None for a legacy finding."""
        if not STRUCTURED_FIELDS <= finding.keys():
            return None
        effect, trigger = finding["effect"], finding["trigger"]
        case = finding.get("policy_case", "none")
        reason = finding.get("trigger_reason")
        if (not isinstance(effect, str) or effect not in self.matrix or trigger not in TRIGGERS
                or not isinstance(case, str) or (case != "none" and case not in self.cases)
                or (trigger != "normal" and (not isinstance(reason, str) or len(reason.splitlines()) != 1
                                             or not reason.strip()))):
            raise ValueError("Invalid structured finding facts")
        quote = finding.get("accepted_by_brief")
        if self.honor_brief_acceptance and case != "merge_conflict" and brief_accepts(task, quote):
            return "followup"
        override = self.cases.get(case, {})
        effect = override.get("effects", {}).get(effect, effect)
        grades = self.matrix[effect]
        if self.strict_rare(task):
            trigger = "normal"
        # Forced normal grading for wrong-chat delivery yields to the security matrix's owner-only grade.
        if not (case == "wrong_chat" and trigger == "owner_only_rare" and trigger in grades):
            trigger = override.get("trigger", trigger)
        if trigger == "owner_only_rare" and trigger not in grades:
            trigger = "rare"
        severity = grades[trigger]
        return max(severity, override.get("minimum", severity), key=SEVERITIES.index)

    def apply(self, result, selected, task, note):
        for index, finding in enumerate(result["findings"], 1):
            proposed = finding["model_severity"] = finding.get("severity")
            rule = finding.get("rule", "none")
            if rule != "none" and (not isinstance(rule, str) or rule not in selected):
                finding["rule"] = "none"
                note(f"Review finding {index} cites an inapplicable rule.")
            try:
                severity = self.grade(finding, task)
            except ValueError:
                # A malformed finding cannot clear the review gate.
                severity = "blocker" if proposed == "blocker" else "major"
                note(f"Review finding {index} has invalid policy facts.")
            if severity is not None:
                finding["severity"] = severity
                model = proposed if proposed in SEVERITIES else "not supplied"
                differs = " differs" if proposed in SEVERITIES and proposed != severity else ""
                note(f"Review finding {index} severity{differs}: model {model}, policy {severity}.")
        result["verdict"] = "changes" if blocking_findings(result) else "approve"
