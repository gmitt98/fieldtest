"""
fieldtest/results/provenance.py

Judge provenance — which instrument produced a run's scores.

A run that does not record its own judge is not self-describing. Changing
defaults.model and rescoring the same outputs/ directory otherwise produces a
diff indistinguishable from a system regression, which is the same class of
defect fixtures.version already exists to prevent.
"""
from __future__ import annotations

import hashlib
import json
from typing import Optional

from fieldtest.config import Config
from fieldtest.judges.observed import JudgeObservations
from fieldtest.providers.base import DEFAULT_MAX_TOKENS

FINGERPRINT_LENGTH = 8


def build_judge_block(
    config: Config,
    observed: Optional[JudgeObservations] = None,
) -> dict:
    """
    The judge configuration for a run: defaults, per-eval overrides, fingerprint.

    `overrides` carries only evals whose provider or model differs from defaults,
    and serializes as {} rather than being omitted, so consumers can index it
    unconditionally.

    `observed` is what the providers did during the run. The rest of the block
    is what was asked for, and the two differ: a judge that dropped temperature
    still recorded 0.0, and one a provider quietly replaced still recorded the
    old name.
    """
    # report.py already declines to name a judge for a rules-only project,
    # for the reason stated there: it would describe an instrument that never
    # ran. This block is that concept's other home, and recording defaults
    # here anyway made `defaults.model` — inert for such a project — invalidate
    # the baseline, so editing a field no eval reads destroyed the regression
    # comparison and blamed a judge the same report declines to name.
    if not any(ev.is_judged for uc in config.use_cases for ev in uc.evals):
        judge = {"judged": False, "overrides": {}, "blinded_evals": []}
        judge["fingerprint"] = judge_fingerprint(judge)
        return judge

    provider = config.defaults.provider
    model    = config.defaults.model

    # Keyed by use case, because eval ids are unique only within one — the
    # same fact aggregator, report and html's fixture matrix were each fixed
    # for. Keyed by bare id, two use cases declaring `quality` collapsed to
    # whichever came last: the run recorded the wrong instrument for the other,
    # and the fingerprint went blind to a judge change in it. `is_judged`
    # rather than `type != "llm"`, matching `blinded` below.
    overrides: dict[str, dict] = {}
    for uc in config.use_cases:
        for ev in uc.evals:
            if not ev.is_judged:
                continue
            entry = {}
            if ev.provider is not None and ev.provider != provider:
                entry["provider"] = ev.provider
            if ev.model is not None and ev.model != model:
                entry["model"] = ev.model
            if entry:
                overrides[f"{uc.id}/{ev.id}"] = entry

    # An eval whose judge cannot see the fixture inputs is being asked a
    # different question, so a run with opt-outs is not comparable to one
    # without. Sorted for a stable hash.
    blinded = sorted(
        f"{uc.id}/{ev.id}"
        for uc in config.use_cases
        for ev in uc.evals
        if ev.is_judged and not ev.judge_sees_inputs
    )

    judge = {
        "provider":    provider,
        "model":       model,
        "temperature": config.defaults.judge_temperature,
        "seed":        config.defaults.judge_seed,
        "overrides":   overrides,
        "blinded_evals": blinded,
    }

    # Same model on two endpoints is two instruments. Without this, a run
    # against llama-3.3-70b on a local vLLM and one against the same name on a
    # hosted endpoint fingerprint identically and find_baseline() compares them.
    endpoints = {
        name: s.base_url
        for name, s in config.providers.items()
        if name == provider or name in {e.get("provider") for e in overrides.values()}
    }
    if endpoints:
        judge["endpoints"] = endpoints
    # Present only when changed from the default, so every existing config keeps
    # the fingerprint it had.
    if config.defaults.judge_max_tokens != DEFAULT_MAX_TOKENS:
        judge["max_tokens"] = config.defaults.judge_max_tokens
    if observed is not None:
        if observed.unsupported:
            judge["unsupported"] = observed.unsupported
        if observed.served:
            judge["served"] = observed.served
    judge["fingerprint"] = judge_fingerprint(judge)
    return judge


def judge_fingerprint(judge: dict) -> str:
    """
    Stable short hash over the full judge configuration.

    Truncated for readability in `fieldtest history`. Collisions are not a
    safety concern: the fingerprint gates a warning, not a correctness decision.
    """
    payload = {
        "provider":    judge.get("provider"),
        "model":       judge.get("model"),
        "temperature": judge.get("temperature"),
        "seed":        judge.get("seed"),
        "overrides":   judge.get("overrides", {}),
        "blinded_evals": judge.get("blinded_evals", []),
    }
    # Added to the payload only when present, so a config that names no endpoint
    # hashes identically with and without this field. That keeps the fingerprint
    # additive: the next provider setting can be added the same way without
    # churning the fingerprint of every config that does not use it.
    endpoints = judge.get("endpoints")
    if endpoints:
        payload["endpoints"] = endpoints
    # Same rule: present only when something was dropped, so every judge that
    # got the parameters it asked for keeps the fingerprint it already had.
    unsupported = judge.get("unsupported")
    if unsupported:
        payload["unsupported"] = unsupported
    if judge.get("max_tokens") is not None:
        payload["max_tokens"] = judge["max_tokens"]
    # `served` is deliberately not here. No run before 0.4.0 recorded it, so
    # hashing it would cost every user their baseline on upgrade to report a
    # change nobody can confirm. same_judge() compares it instead, and only
    # when both runs know the answer.
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:FINGERPRINT_LENGTH]


def _served_changes(current: dict, baseline: dict) -> list[tuple[str, list, list]]:
    """(asked for, baseline answered by, current answered by) where the two differ."""
    cur, base = current.get("served") or {}, baseline.get("served") or {}
    return [
        (asked, base[asked], cur[asked])
        for asked in sorted(set(cur) & set(base))
        if sorted(cur[asked]) != sorted(base[asked])
    ]


def answering_model_unknown(current: dict, baseline: dict) -> bool:
    """
    Whether `baseline` cannot say which model answered a request `current` made.
    False for a run that consulted no judge: it has no answer to be missing.
    """
    if baseline.get("judged") is False:
        return False
    return bool(set(current.get("served") or {}) - set(baseline.get("served") or {}))


def same_judge(current: dict, baseline: dict) -> bool:
    """
    Whether two runs used the same instrument, as far as both can say.

    The fingerprint covers what was configured and what was refused. A provider
    can also answer an unchanged request with a different model — Google routes
    gemini-3.7-flash to 3.8 — which only the replies show.
    """
    return (
        current.get("fingerprint") == baseline.get("fingerprint")
        and not _served_changes(current, baseline)
    )


def describe_judge_change(current: Optional[dict], baseline: Optional[dict]) -> Optional[str]:
    """
    One line naming which judge fields moved between two runs, or None if they
    match or the comparison cannot be made.
    """
    if not current or not baseline:
        return None
    if same_judge(current, baseline):
        return None

    # A run that consulted no judge has no provider, model or temperature, and
    # the field-by-field walk below rendered that as "temperature: 0.0 → None"
    # — three null transitions describing one plain fact. Say the fact.
    # Per the rule find_baseline applies — a judge changed only if both runs
    # consulted one — a one-sided judge is not a judge change, so this returns
    # None and the caller says the accurate thing instead. Rendering it as a
    # "Judge mismatch" had `diff` call two runs incomparable that `score` had
    # just accepted: the walkthrough step that adds your first llm eval.
    if current.get("judged") is False or baseline.get("judged") is False:
        return None

    changes = []
    for field in ("provider", "model", "temperature", "seed"):
        cur, base = current.get(field), baseline.get(field)
        if cur != base:
            changes.append(f"{field}: {base} → {cur}")

    cur_ep, base_ep = current.get("endpoints", {}), baseline.get("endpoints", {})
    if cur_ep != base_ep:
        for name in sorted(set(cur_ep) | set(base_ep)):
            if cur_ep.get(name) != base_ep.get(name):
                changes.append(
                    f"{name} endpoint: {base_ep.get(name, 'unset')} → {cur_ep.get(name, 'unset')}"
                )

    cur_ov, base_ov = current.get("overrides", {}), baseline.get("overrides", {})
    if cur_ov != base_ov:
        changed = sorted(set(cur_ov) | set(base_ov))
        changes.append(f"per-eval overrides changed ({', '.join(changed)})")

    # blinded_evals is in the fingerprint payload, so flipping judge_sees_inputs
    # on one eval rejects the baseline — and with no branch here the user was
    # told only "judge configuration changed", naming nothing. Six of the seven
    # hashed fields could be named; this was the seventh.
    cur_bl, base_bl = current.get("blinded_evals", []), baseline.get("blinded_evals", [])
    if cur_bl != base_bl:
        gained = sorted(set(cur_bl) - set(base_bl))
        lost   = sorted(set(base_bl) - set(cur_bl))
        parts = []
        if gained:
            parts.append(f"{', '.join(gained)} no longer see the inputs")
        if lost:
            parts.append(f"{', '.join(lost)} now see the inputs")
        changes.append("judge input visibility changed: " + "; ".join(parts))

    # "none recorded", not "none": runs before 0.3.2 dropped parameters without
    # writing it down, so absence there does not mean the judge was pinned.
    cur_un, base_un = current.get("unsupported", []), baseline.get("unsupported", [])
    if cur_un != base_un:
        changes.append(
            f"judge parameters ignored by provider: "
            f"{', '.join(base_un) or 'none recorded'} → "
            f"{', '.join(cur_un) or 'none recorded'}"
        )

    cur_mt = current.get("max_tokens", DEFAULT_MAX_TOKENS)
    base_mt = baseline.get("max_tokens", DEFAULT_MAX_TOKENS)
    if cur_mt != base_mt:
        changes.append(f"max_tokens: {base_mt} → {cur_mt}")

    for asked, was, now in _served_changes(current, baseline):
        changes.append(
            f"the provider answered {asked} with {', '.join(was)} then, "
            f"{', '.join(now)} now"
        )

    if not changes:
        # Something in the hashed payload differs that this version cannot name
        # — a field a newer fieldtest wrote, most likely. "judge configuration
        # changed" told the reader nothing they could act on; the hashes at
        # least identify the two runs. Placed here rather than in the caller so
        # score, diff and the HTML report all say the same thing.
        changes.append(
            f"fingerprint {baseline.get('fingerprint')} → "
            f"{current.get('fingerprint')}"
        )

    return ", ".join(changes)
