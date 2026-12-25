"""The permit that lets an agent put an approved change live, given and taken back by a person.

Default deny holds: with no permit, an approval is refused and nothing is spent. This writes
one exact rule into the workspace's own policies.yaml and takes out only that rule. A rule
someone wrote by hand is theirs, so it is shown here and never changed. The permit approves
nothing: a second admin still decides on every card.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .. import workspaces_tenant as wt
from ..policy import PolicyEngine
from .gate import BridgeStore, GateError, _now

# The agent that drafts each layer. A layer with no agent yet has nothing to permit.
AGENTS = {"silver": "agent:silver-builder"}
NO_WORKSPACE_READ = "I cannot read this workspace's files, so I cannot say what its policy permits"


def rule(layer: str) -> dict[str, str]:
    return {"id": f"bridge-promote-{layer}", "effect": "permit", "principal": AGENTS[layer],
            "action": f"action:bridge.promote.{layer}"}


def state(policies: dict[str, Any], layer: str) -> dict[str, Any]:
    """What the policy says today. A rule with a `when` about one change is judged on its card."""
    decision = PolicyEngine(policies or {}).authorize(
        AGENTS[layer], f"action:bridge.promote.{layer}",
        {"principal": AGENTS[layer], "layer": layer, "tables": [], "now": _now()})
    return {"layer": layer, "agent": AGENTS[layer], "rule": rule(layer), "allowed": decision.allowed,
            "reason": decision.reason, "forbidden": not decision.allowed and bool(decision.matched),
            "given": rule(layer) in ((policies or {}).get("rules") or [])}


def states(org_id: str, slug: str) -> list[dict[str, Any]]:
    """For the board, which must open even when a workspace file is broken."""
    try:
        policies = wt.load_workspace(org_id, slug).policies
    except wt.WorkspaceError:
        return [{"layer": n, "agent": a, "rule": rule(n), "allowed": False, "reason": NO_WORKSPACE_READ,
                 "forbidden": True, "given": False} for n, a in AGENTS.items()]
    return [state(policies, layer) for layer in AGENTS]


def change(org_id: str, slug: str, layer: str, allow: bool, by: str) -> dict[str, Any]:
    """Give the permit or take it back. The audit row comes first: if it cannot be written,
    the policy does not change. Asking for what is already so changes nothing."""
    if layer not in AGENTS:
        raise GateError(f"no agent drafts that layer yet, so there is nothing to permit. Use {' or '.join(AGENTS)}")
    d = wt._existing(org_id, slug)
    with wt.governed_lock(d):
        policies = wt.load_workspace(org_id, slug).policies
        now, ours = state(policies, layer), rule(layer)
        rules = list(policies.get("rules") or [])
        if allow:
            if now["allowed"]:
                return now
            if now["forbidden"]:
                raise GateError(f"your policy says no: {now['reason']}. A forbid always wins, so a permit would change nothing")
            rules.append(ours)
        else:
            if not now["given"]:
                if now["allowed"]:
                    raise GateError(f"your own policy allows this ({now['reason']}). I only take back the permit I wrote")
                return now
            rules = [r for r in rules if r != ours]
        new = {"default": "deny", "rules": rules}
        wt._policies(new)
        store = BridgeStore(d / "bridge")
        status = "given" if allow else "taken back"
        store.audit(kind="permit", actor=by, status=status, layer=layer, rule=ours)
        try:
            _write(d / "policies.yaml", new)
        except OSError:
            store.audit(kind="permit", actor=by, status="failed", layer=layer, reason=f"the permit was not {status}")
            raise
        return state(new, layer)


def _write(path: Path, policies: dict[str, Any]) -> None:
    wt._replace(path, yaml.safe_dump(policies, sort_keys=False))
