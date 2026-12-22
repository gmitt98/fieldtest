"""
fieldtest/judges/observed.py

What the providers did during one run, as opposed to what the config asked for.
"""
from __future__ import annotations


class JudgeObservations:
    """
    Facts about the judge that are only known once it has answered.

    One per run, carried on the run's own Config. This was a module global,
    which was right while one run happened at a time; calibrate scores its panel
    in parallel, so every judge there cleared and wrote the same record and none
    of them could say what it had dropped.

    Judge calls run on a thread pool. Only set.add() happens during a run, and
    everything is read after the pool has finished.
    """

    def __init__(self) -> None:
        self._dropped: set[tuple[str, str]] = set()
        self._served:  set[tuple[str, str]] = set()

    def dropped(self, param: str, provider: str) -> None:
        self._dropped.add((param, provider))

    def answered(self, provider: str, model: str, served_model: str) -> None:
        self._served.add((f"{provider}/{model}", served_model))

    @property
    def unsupported(self) -> list[str]:
        """Distinct 'param (provider)' entries the providers refused, sorted."""
        return sorted(f"{param} ({provider})" for param, provider in self._dropped)

    @property
    def served(self) -> dict[str, list[str]]:
        """'provider/model' asked for -> names the provider said had answered."""
        out: dict[str, list[str]] = {}
        for asked, name in sorted(self._served):
            out.setdefault(asked, []).append(name)
        return out
