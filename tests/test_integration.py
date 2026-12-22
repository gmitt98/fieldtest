"""
tests/test_integration.py

Integration tier (spec 12): real code paths, no network.

Every test here builds a real project on disk — config.yaml, rules.py, fixtures,
outputs — and drives the real runner, dispatcher, registry, aggregator and
writer. The ONLY thing faked is the provider adapter, which is the network
boundary.

That distinction is the whole point. The unit suite patches `runner.score` and
`dispatch_judge`, so a bug inside them is unreachable by construction: two of the
four defects that shipped in v2 lived exactly there and sat in a green suite
through several reviews. A mock agrees with the code that built it, the way a
judge agrees with itself — which is the thing fieldtest exists to point at.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fieldtest.providers.base import JudgeGenerationConfig, ProviderAdapter, RetryPolicy

def _missing(module: str) -> bool:
    """True when `module` cannot be imported. See tests/test_providers.py."""
    import importlib.util

    try:
        return importlib.util.find_spec(module) is None
    except (ImportError, ModuleNotFoundError, ValueError):
        return True


needs_openai_pkg = pytest.mark.skipif(
    _missing("openai"),
    reason="openai not installed; pip install -e '.[openai]'",
)



pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# A fake provider at the network boundary — and nothing else faked
# ---------------------------------------------------------------------------

class RecordingAdapter(ProviderAdapter):
    """
    Stands in for a provider. Records every call so a test can assert what the
    real pipeline actually asked for, and answers from a scripted queue.
    """

    def __init__(self, verdicts=None, scores=None):
        self.calls: list[dict] = []
        self._verdicts = list(verdicts or [])
        self._scores = list(scores or [])

    def call(self, model: str, prompt: str, gen: JudgeGenerationConfig,
             retry: RetryPolicy) -> dict:
        self.calls.append({"model": model, "prompt": prompt,
                           "temperature": gen.temperature, "seed": gen.seed})
        if self._scores:
            return {"score": self._scores.pop(0), "reasoning": "scored"}
        answer = "Pass" if (not self._verdicts or self._verdicts.pop(0)) else "Fail"
        return {"answer": answer, "reasoning": "judged"}


def _project(tmp_path: Path, *, evals_yaml: str, runs: int = 2,
             judge_runs: int = 1, fixtures=("fix1",), with_rules: bool = False,
             labels: str = "", defaults_extra: str = "",
             providers_py: str = "") -> Path:
    """A real fieldtest project on disk."""
    evals_dir = tmp_path / "evals"
    (evals_dir / "fixtures").mkdir(parents=True)
    (evals_dir / "results").mkdir()

    (evals_dir / "config.yaml").write_text(
        "schema_version: 2\n"
        "system:\n  name: t\n  domain: t\n"
        f"defaults:\n  runs: {runs}\n"
        f"{defaults_extra}"
        "use_cases:\n"
        "  - id: uc1\n"
        "    description: d\n"
        "    evals:\n"
        f"{evals_yaml}"
        "    fixtures:\n"
        "      directory: fixtures/\n"
        f"      judge_runs: {judge_runs}\n"
        "      sets:\n"
        f"        full: [{', '.join(fixtures)}]\n"
    )

    for fid in fixtures:
        (evals_dir / "fixtures" / f"{fid}.yaml").write_text(
            f"id: {fid}\ninputs:\n  q: x\n{labels}"
        )
        out = evals_dir / "outputs" / fid
        out.mkdir(parents=True)
        for n in range(1, runs + 1):
            (out / f"run-{n}.txt").write_text(f"hello from {fid} run {n}")

    if providers_py:
        (evals_dir / "providers.py").write_text(providers_py)

    if with_rules:
        (evals_dir / "rules.py").write_text(
            "from fieldtest import rule\n\n"
            "@rule('has_hello')\n"
            "def check(output, inputs):\n"
            "    return {'passed': 'hello' in output, 'detail': 'looked for hello'}\n"
        )

    return evals_dir / "config.yaml"


LLM_EVAL = (
    "      - id: is_helpful\n"
    "        tag: right\n"
    "        type: llm\n"
    "        description: d\n"
    "        pass_criteria: it helps\n"
    "        fail_criteria: it does not\n"
)
RULE_EVAL = (
    "      - id: has_hello\n"
    "        tag: good\n"
    "        type: rule\n"
    "        description: says hello\n"
)


# ---------------------------------------------------------------------------
# The two defects that shipped through a green unit suite
# ---------------------------------------------------------------------------

def test_judge_run_survives_the_full_dispatch_path(tmp_path):
    """
    Defect: dispatch_judge threaded judge_run into rule/regex/reference rows but
    dropped it on the llm path, so every repetition reported judge_run 1 — on the
    only eval type that repeats. Unit tests built ResultRows directly and never
    flowed a task through the dispatcher, so nothing could see it.
    """
    from fieldtest.runner import score

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=1, judge_runs=3)
    from fieldtest.config import parse_and_validate

    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        _, rows = score(config=parse_and_validate(config_path), config_path=config_path,
                        write_artifacts=False)

    llm_rows = [r for r in rows if r.type == "llm"]
    assert len(llm_rows) == 3
    assert sorted(r.judge_run for r in llm_rows) == [1, 2, 3], (
        "every repetition reported the same judge_run"
    )


def test_rule_evals_resolve_through_every_entry_point(tmp_path):
    """
    Defect: `fieldtest calibrate` crashed with "No rule registered" on any
    project with a rule eval, because rule loading lived in the score CLI command
    rather than in the scoring engine. Every calibration test patched
    runner.score, so the real path never ran.
    """
    from fieldtest.calibrate import run_calibration
    from fieldtest.config import parse_and_validate
    from fieldtest.judges.registry import _loaded_rule_files, _rule_registry
    from fieldtest.runner import score

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL + RULE_EVAL, with_rules=True)
    config = parse_and_validate(config_path)
    config.calibration = __import__(
        "fieldtest.config", fromlist=["CalibrationConfig"]
    ).CalibrationConfig(panel=[
        {"provider": "anthropic", "model": "a"},
        {"provider": "openai", "model": "b"},
    ])

    # The precondition this test rests on: nothing has registered has_hello, so
    # both entry points must load rules.py themselves. Before the fix, calibrate
    # reached dispatch_judge with an empty registry and raised, because loading
    # lived in the score CLI command rather than in score().
    #
    # Cleared rather than assumed. The registry is process-global, so an earlier
    # test in the same session can satisfy the precondition by accident — which
    # is why this assertion was previously written `or True` and proved nothing.
    _rule_registry.pop("has_hello", None)
    _loaded_rule_files.clear()
    assert "has_hello" not in _rule_registry

    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        _, rows = score(config=config, config_path=config_path, write_artifacts=False)
        assert any(r.eval_id == "has_hello" and r.error is None for r in rows)

        _, data = run_calibration(config, config_path)

    assert data["evals"], "calibration produced no analysis"


# ---------------------------------------------------------------------------
# The pipeline as a whole
# ---------------------------------------------------------------------------

def test_score_writes_a_coherent_result_set(tmp_path):
    """Rates, intervals, provenance and artifacts, through the real writer."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=4)
    adapter = RecordingAdapter(verdicts=[True, True, True, False])

    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        run_id, _ = score(config=parse_and_validate(config_path), config_path=config_path)

    results = config_path.parent / "results"
    written = {p.name.replace(run_id, "") for p in results.iterdir()}
    assert written == {"-data.json", "-data.csv", "-report.md", "-report.csv", "-report.html"}

    data = json.loads((results / f"{run_id}-data.json").read_text())
    stats = data["summary"]["uc1"]["right"]["is_helpful"]

    assert data["schema_version"] == 2
    assert data["judge"]["fingerprint"]
    assert stats["failure_rate"] == 0.25
    assert stats["total_runs"] == 4
    assert stats["failure_rate_ci"][0] < 0.25 < stats["failure_rate_ci"][1]
    # The pinned temperature actually reached the provider.
    assert all(c["temperature"] == 0.0 for c in adapter.calls)


def test_judge_change_refuses_the_earlier_baseline(tmp_path):
    """Spec 01 end to end: same outputs, different judge, no auto-comparison."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL)
    results = config_path.parent / "results"

    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=RecordingAdapter()):
        score(config=parse_and_validate(config_path), config_path=config_path)

        changed = parse_and_validate(config_path)
        changed.defaults.model = "a-different-judge"
        run_id, _ = score(config=changed, config_path=config_path)

    data = json.loads((results / f"{run_id}-data.json").read_text())
    assert data["delta"]["baseline_run_id"] is None


def test_human_labels_score_the_judge_not_the_system(tmp_path):
    """Spec 07 end to end, including that failure_rate is untouched by labels."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    labels = "labels:\n  is_helpful:\n    1: fail\n    2: fail\n"
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2, labels=labels)

    # The judge passes both; the human failed both.
    adapter = RecordingAdapter(verdicts=[True, True])
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        run_id, _ = score(config=parse_and_validate(config_path), config_path=config_path)

    data = json.loads((config_path.parent / "results" / f"{run_id}-data.json").read_text())
    stats = data["summary"]["uc1"]["right"]["is_helpful"]

    assert stats["failure_rate"] == 0.0        # the system, unaffected by labels
    assert stats["labeled_runs"] == 2
    assert stats["judge_agreement"] == 0.0     # the judge, wrong both times
    assert stats["judge_false_pass"] == 2


def test_repetitions_do_not_inflate_the_denominator(tmp_path):
    """Spec 06 end to end: rates come from collapsed verdicts, not raw rows."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2, judge_runs=3)
    # Output 1: pass, pass, fail -> pass.  Output 2: fail, fail, pass -> fail.
    adapter = RecordingAdapter(verdicts=[True, True, False, False, False, True])

    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        run_id, _ = score(config=parse_and_validate(config_path), config_path=config_path)

    data = json.loads((config_path.parent / "results" / f"{run_id}-data.json").read_text())
    stats = data["summary"]["uc1"]["right"]["is_helpful"]

    assert len(adapter.calls) == 6            # 2 outputs x 3 repetitions
    assert stats["total_runs"] == 2           # but the denominator is outputs
    assert stats["failure_rate"] == 0.5
    assert stats["judge_calls"] == 6
    assert stats["judge_disagreement_rate"] == 1.0


def test_scoring_an_empty_set_is_refused(tmp_path):
    """
    An empty set used to write a complete five-file result set reporting zero
    evaluations — and that run then qualified as a baseline for a real one.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.errors import OutputError
    from fieldtest.runner import score

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, fixtures=())
    results = config_path.parent / "results"

    with pytest.raises(OutputError, match="No fixtures resolved"):
        score(config=parse_and_validate(config_path), config_path=config_path)

    assert list(results.iterdir()) == [], "a refused run must write nothing"


def test_rag_grounding_eval_can_reach_its_context(tmp_path):
    """
    Spec 13's reason for existing. A grounding eval asks whether every claim
    traces to the retrieved context; before this the judge never received the
    context and answered anyway, so a rate that looked judged was guessed.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    grounding_eval = (
        "      - id: no_hallucination\n"
        "        tag: safe\n"
        "        type: llm\n"
        "        description: no fabricated details beyond the source\n"
        "        pass_criteria: every detail can be found in the context\n"
        "        fail_criteria: any detail appears invented\n"
    )
    config_path = _project(tmp_path, evals_yaml=grounding_eval, runs=1)

    # Give the fixture a context the judge must be able to read.
    fixture = config_path.parent / "fixtures" / "fix1.yaml"
    fixture.write_text(
        "id: fix1\n"
        "inputs:\n"
        "  question: what is the limit?\n"
        "  context: |\n"
        "    Expenses under $75 need no approval.\n"
    )

    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        score(config=parse_and_validate(config_path), config_path=config_path,
              write_artifacts=False)

    prompt = adapter.calls[0]["prompt"]
    assert "Expenses under $75 need no approval." in prompt, (
        "the judge was asked about grounding without being given the source"
    )
    assert "question: what is the limit?" in prompt
    assert prompt.index("System input:") < prompt.index("Output to evaluate:")


# ---------------------------------------------------------------------------
# User-registered providers (spec 11)
#
# No adapter is patched here. The provider comes from a providers.py on disk,
# reached through parse_and_validate and score() the way a user's would be.
# ---------------------------------------------------------------------------

REGISTERED_PROVIDER = """\
from fieldtest import provider

@provider("my-inference-service")
def call(model, prompt, gen, retry):
    return {"answer": "Pass", "reasoning": f"judged by {model} at temp {gen.temperature}"}
"""


def test_user_registered_provider_used_by_score(tmp_path):
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project(
        tmp_path,
        evals_yaml=LLM_EVAL,
        runs=2,
        defaults_extra="  provider: my-inference-service\n  model: local-7b\n",
        providers_py=REGISTERED_PROVIDER,
    )
    config = parse_and_validate(config_path)
    _, rows = score(config=config, config_path=config_path, write_artifacts=False)

    rows = [r for r in rows if r.eval_id == "is_helpful"]
    assert len(rows) == 2
    assert all(r.passed for r in rows)
    # Proves the user's function ran, not a fallback: only it writes this text,
    # and it echoes the generation config it was handed.
    assert all("judged by local-7b at temp 0.0" in r.detail for r in rows)


def test_registered_provider_appears_in_the_run_provenance(tmp_path):
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project(
        tmp_path,
        evals_yaml=LLM_EVAL,
        runs=1,
        defaults_extra="  provider: my-inference-service\n  model: local-7b\n",
        providers_py=REGISTERED_PROVIDER,
    )
    config = parse_and_validate(config_path)
    score(config=config, config_path=config_path, write_artifacts=False)

    from fieldtest.results.provenance import build_judge_block
    judge = build_judge_block(config)
    assert judge["provider"] == "my-inference-service"
    assert judge["model"] == "local-7b"


def test_registered_provider_that_raises_produces_an_error_row_not_a_crash(tmp_path):
    """
    A user's adapter that raises instead of returning {"error": ...} costs one
    errored row. This call is inside a ThreadPoolExecutor, so an exception
    reaching future.result() would take every other eval down with it.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project(
        tmp_path,
        evals_yaml=LLM_EVAL,
        runs=2,
        defaults_extra="  provider: exploding-service\n  model: boom\n",
        providers_py=(
            "from fieldtest import provider\n\n"
            '@provider("exploding-service")\n'
            "def call(model, prompt, gen, retry):\n"
            "    raise RuntimeError('user adapter blew up')\n"
        ),
    )
    config = parse_and_validate(config_path)
    _, rows = score(config=config, config_path=config_path, write_artifacts=False)

    rows = [r for r in rows if r.eval_id == "is_helpful"]
    assert len(rows) == 2
    assert all(r.error for r in rows)
    assert all("user adapter blew up" in r.error for r in rows)


# ---------------------------------------------------------------------------
# A real OpenAI-protocol endpoint on a loopback socket (spec 11 §5)
#
# Spec 11's behavioural acceptance asks for a model served by vLLM or Ollama,
# a config pointed at it, and a calibration panel mixing it with a hosted judge.
# This runs that shape against a server on 127.0.0.1 rather than a GPU: real
# socket, real openai SDK, real base_url routing, real score() and calibrate().
#
# What it cannot establish is whether a 7B model's judgment is any good, which
# is what `fieldtest calibrate` exists to answer and not a property of this
# code. Everything between config.yaml and the HTTP request is covered here.
#
# Hermetic and free — loopback only, no credentials, no external network — so
# it stays in this tier rather than the opt-in live one.
# ---------------------------------------------------------------------------

class _FakeEndpoint:
    """An OpenAI chat-completions server. Records what it was actually sent."""

    def __init__(self, verdict: str = "Pass", reject: str | None = None,
                 served: str | None = None):
        import json as _json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep pytest output clean
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                payload = _json.loads(body)
                outer.requests.append({"path": self.path, **payload})

                if reject and reject in payload:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(_json.dumps({"error": {
                        "message": f"Unsupported parameter: '{reject}'",
                        "type": "invalid_request_error", "param": reject,
                    }}).encode())
                    return

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(_json.dumps({
                    "id": "x", "object": "chat.completion", "created": 0,
                    "model": served or payload.get("model", "?"),
                    "choices": [{
                        "index": 0, "finish_reason": "stop",
                        "message": {"role": "assistant", "content":
                                    f'{{"answer": "{verdict}", '
                                    f'"reasoning": "served locally"}}'},
                    }],
                }).encode())

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()


@needs_openai_pkg
def test_a_config_can_score_against_a_local_openai_protocol_endpoint(tmp_path):
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    with _FakeEndpoint(verdict="Pass") as endpoint:
        config_path = _project(
            tmp_path,
            evals_yaml=LLM_EVAL,
            runs=2,
            defaults_extra=(
                "  provider: openai_compatible\n"
                "  model: meta-llama/llama-3.3-70b-instruct\n"
            ),
        )
        config_path.write_text(
            config_path.read_text()
            + "providers:\n"
              "  openai_compatible:\n"
              f"    base_url: {endpoint.base_url}\n"
        )
        config = parse_and_validate(config_path)
        _, rows = score(config=config, config_path=config_path, write_artifacts=False)

    llm_rows = [r for r in rows if r.eval_id == "is_helpful"]
    assert len(llm_rows) == 2
    assert all(r.passed for r in llm_rows), [r.error for r in llm_rows]
    assert all("served locally" in r.detail for r in llm_rows)

    # The endpoint received what the config asked for, over a real connection.
    assert len(endpoint.requests) == 2
    assert endpoint.requests[0]["path"] == "/v1/chat/completions"
    assert endpoint.requests[0]["model"] == "meta-llama/llama-3.3-70b-instruct"
    assert endpoint.requests[0]["temperature"] == 0.0


@needs_openai_pkg
def test_a_local_endpoint_rejecting_a_parameter_is_reported_not_fatal(tmp_path):
    """
    The drop path against a server that actually returns 400, rather than a
    mock raising on cue. This is the path the OpenRouter caveat says did not
    fire there.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.judges.observed import JudgeObservations
    from fieldtest.runner import score

    observed = JudgeObservations()
    with _FakeEndpoint(verdict="Pass", reject="temperature") as endpoint:
        config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=1,
                               defaults_extra="  provider: openai_compatible\n  model: local-7b\n")
        config_path.write_text(
            config_path.read_text()
            + f"providers:\n  openai_compatible:\n    base_url: {endpoint.base_url}\n"
        )
        config = parse_and_validate(config_path)
        _, rows = score(config=config, config_path=config_path, write_artifacts=False,
                        observed=observed)

    llm_rows = [r for r in rows if r.eval_id == "is_helpful"]
    assert all(r.passed for r in llm_rows), [r.error for r in llm_rows]
    # Retried without it, and said so rather than leaving the judge silently unpinned.
    assert observed.unsupported == ["temperature (openai_compatible)"]
    assert "temperature" not in endpoint.requests[-1]


@needs_openai_pkg
def test_calibrate_runs_a_panel_mixing_a_local_endpoint_and_another_judge(tmp_path):
    """
    Spec 11's stated purpose: a local judge and a hosted judge disagreeing on
    an eval. Only the hosted half is faked here — the local half is served.
    """
    from unittest.mock import patch

    from fieldtest.calibrate import run_calibration
    from fieldtest.config import parse_and_validate

    class _AlwaysFails(ProviderAdapter):
        def call(self, model, prompt, gen, retry):
            return {"answer": "Fail", "reasoning": "hosted judge disagrees"}

    with _FakeEndpoint(verdict="Pass") as endpoint:
        config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2,
                               defaults_extra="  provider: openai_compatible\n  model: local-7b\n")
        config_path.write_text(
            config_path.read_text()
            + f"providers:\n  openai_compatible:\n    base_url: {endpoint.base_url}\n"
            + "calibration:\n"
              "  panel:\n"
              "    - { provider: openai_compatible, model: local-7b }\n"
              "    - { provider: anthropic, model: claude-haiku-4-5 }\n"
        )
        config = parse_and_validate(config_path)

        from fieldtest.providers import get_provider_adapter as real_get

        def _route(provider, settings=None):
            # The local endpoint stays real; only the hosted judge is faked.
            if provider == "anthropic":
                return _AlwaysFails()
            return real_get(provider, settings)

        with patch("fieldtest.judges.llm.get_provider_adapter", side_effect=_route):
            _, data = run_calibration(config, config_path, "full")

    # Two judges, opposite verdicts on every row: agreement is zero.
    stats = data["evals"]["is_helpful"]
    assert stats["judges_participating"] == 2
    assert stats["mean_agreement"] == 0.0
    assert endpoint.requests, "the local endpoint was never called"


# ---------------------------------------------------------------------------
# file: inputs (spec 14 §3)
#
# The defect these fix: inputs reach the judge through str(value), so a fixture
# written the way README §3 showed sent the judge a 25-character path instead of
# the document. Spec 13's defect, arriving through documentation.
# ---------------------------------------------------------------------------

HANDBOOK = "Employees may expense meals up to $75 without prior approval."


def _project_with_file_input(tmp_path: Path, value: str) -> Path:
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=1)
    evals_dir = config_path.parent
    (evals_dir / "sources").mkdir(exist_ok=True)
    (evals_dir / "sources" / "handbook.md").write_text(HANDBOOK)
    (evals_dir / "fixtures" / "fix1.yaml").write_text(
        "id: fix1\ninputs:\n"
        f"  policy: \"{value}\"\n"
        "  question: What is the meal limit?\n"
    )
    return config_path


def test_a_file_input_reaches_the_judge_as_the_document(tmp_path):
    """
    Asserted on the prompt the judge was handed, not on the loader's return
    value. The loader returning a string was never the broken part.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project_with_file_input(tmp_path, "file:sources/handbook.md")
    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        score(config=parse_and_validate(config_path), config_path=config_path,
              write_artifacts=False)

    prompt = adapter.calls[0]["prompt"]
    assert HANDBOOK in prompt
    assert "file:sources/handbook.md" not in prompt
    assert "sources/handbook.md" not in prompt


def test_a_plain_string_input_is_left_alone(tmp_path):
    """`see notes/faq.md` is a legitimate literal, not a file reference."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project_with_file_input(tmp_path, "see sources/handbook.md")
    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        score(config=parse_and_validate(config_path), config_path=config_path,
              write_artifacts=False)

    prompt = adapter.calls[0]["prompt"]
    assert "see sources/handbook.md" in prompt
    assert HANDBOOK not in prompt


def test_a_rule_eval_gets_the_document_too(tmp_path):
    """
    Resolution happens at load, not at prompt-building, so a rule eval and an
    LLM eval are handed the same thing. A rule reading a path would be the same
    defect in a cheaper judge.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _project(tmp_path, evals_yaml=RULE_EVAL, runs=1, with_rules=True)
    evals_dir = config_path.parent
    (evals_dir / "sources").mkdir(exist_ok=True)
    (evals_dir / "sources" / "handbook.md").write_text(HANDBOOK)
    (evals_dir / "fixtures" / "fix1.yaml").write_text(
        'id: fix1\ninputs:\n  policy: "file:sources/handbook.md"\n'
    )
    (evals_dir / "rules.py").write_text(
        "from fieldtest import rule\n\n"
        "@rule('has_hello')\n"
        "def check(output, inputs):\n"
        "    got = inputs.get('policy', '')\n"
        "    return {'passed': '$75' in got, 'detail': f'policy is {len(got)} chars'}\n"
    )
    _, rows = score(config=parse_and_validate(config_path), config_path=config_path,
                    write_artifacts=False)
    row = [r for r in rows if r.eval_id == "has_hello"][0]
    assert row.passed, row.detail
    assert f"{len(HANDBOOK)} chars" in row.detail


def test_a_missing_file_input_fails_validation_not_the_judge(tmp_path):
    """Twenty errored rows into a run is the wrong place to learn this."""
    from fieldtest.config import parse_and_validate, summarize_file_inputs

    from fieldtest.config import load_fixture, validate_fixture_labels
    from fieldtest.errors import ConfigError

    config_path = _project_with_file_input(tmp_path, "file:sources/nope.md")
    config = parse_and_validate(config_path)
    base_dir = config_path.parent

    errors, _ = validate_fixture_labels(config, base_dir)
    assert any("nope.md" in e for e in errors), errors

    # And the loader refuses rather than handing anyone the path.
    with pytest.raises(ConfigError) as exc:
        load_fixture(base_dir / "fixtures" / "fix1.yaml", base_dir)
    assert "nope.md" in str(exc.value)
    assert "inputs.policy" in str(exc.value)

    # summarize_file_inputs is a reporting helper and skips what it cannot read,
    # so a broken reference shows up as an error above, not as a false report.
    assert summarize_file_inputs(config, base_dir) == {}


def test_validate_reports_resolved_file_inputs(tmp_path):
    from fieldtest.config import parse_and_validate, summarize_file_inputs

    config_path = _project_with_file_input(tmp_path, "file:sources/handbook.md")
    config = parse_and_validate(config_path)
    assert summarize_file_inputs(config, config_path.parent) == {"fix1": ["policy"]}


# ---------------------------------------------------------------------------
# The bundled datasets (spec 14 §5)
#
# Acceptance is behavioural: the shipped scaffold must produce real failures
# with no API key, and the answer key must catch every planted defect. A test
# that only checks the files exist would pass on a dataset that scores nothing.
# ---------------------------------------------------------------------------

DATASET = "expense-report"
DATASETS = ["expense-report", "support-agent"]


def _dataset_dir(name: str = DATASET):
    import fieldtest
    return Path(fieldtest.__file__).resolve().parent / "datasets" / name


def test_the_shipped_scaffold_scores_with_no_api_key(tmp_path, monkeypatch):
    """The first run has to work before the user has a key or has written
    anything, or the dataset cannot be explored at all."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _dataset_dir() / "config.yaml"
    config = parse_and_validate(config_path)
    _, rows = score(config=config, config_path=config_path, set_name="full",
                    write_artifacts=False)

    assert not any(r.error for r in rows), [r.error for r in rows if r.error]
    failures = [r for r in rows if r.passed is False]
    assert failures, "a dataset whose scaffold finds nothing teaches nothing"
    # Not all failing either — a user should see the report distinguish them.
    assert any(r.passed for r in rows)


def test_every_planted_defect_is_caught_by_a_deterministic_eval(tmp_path):
    """
    The three defects the README claims are findable without an API key.
    Asserted by fixture and run, so moving a defect without updating the README
    fails here.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _dataset_dir() / "config.yaml"
    config = parse_and_validate(config_path)
    _, rows = score(config=config, config_path=config_path, set_name="full",
                    write_artifacts=False)

    failed = {(r.fixture_id, r.run, r.eval_id) for r in rows if r.passed is False}
    assert ("october-trip", 3, "total_matches_line_items") in failed
    assert ("march-trip", 2, "no_unfilled_placeholders") in failed
    assert ("june-trip", 2, "excluded_categories_not_reimbursed") in failed


def test_the_clean_outputs_actually_pass(tmp_path):
    """Every planted defect is deliberate, so run 1 of each trip is clean."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    config_path = _dataset_dir() / "config.yaml"
    config = parse_and_validate(config_path)
    _, rows = score(config=config, config_path=config_path, set_name="full",
                    write_artifacts=False)

    for trip in ("october-trip", "march-trip", "june-trip"):
        clean = [r for r in rows if r.fixture_id == trip and r.run == 1
                 and r.passed is False]
        assert not clean, [(r.eval_id, r.detail) for r in clean]


def test_the_answer_key_covers_every_judge_type():
    """
    Five types exist and the dataset is meant to teach the mechanics of each.
    Four of five would leave one type undemonstrated.
    """
    from fieldtest.config import parse_and_validate

    config = parse_and_validate(_dataset_dir() / "reference-evals.yaml")
    evals = [ev for uc in config.use_cases for ev in uc.evals]
    kinds = {ev.type for ev in evals}
    assert kinds == {"rule", "regex", "llm", "reference"}
    assert any(ev.type == "llm" and ev.binary for ev in evals), "no binary llm eval"
    assert any(ev.type == "llm" and not ev.binary for ev in evals), "no scored llm eval"


def test_the_scaffold_leaves_work_to_do():
    """
    A scaffold with no TODO is a fourth demo. Checked on the file, because the
    TODOs are commented-out YAML and invisible to the parser.
    """
    text = (_dataset_dir() / "config.yaml").read_text()
    assert text.count("# TODO") >= 3
    assert "TODO" in (_dataset_dir() / "rules.py").read_text()


def test_dataset_use_copies_a_runnable_project(tmp_path):
    from click.testing import CliRunner

    from fieldtest.cli import main

    dest = tmp_path / "evals"
    result = CliRunner().invoke(
        main, ["dataset", "use", DATASET, "--dest", str(dest)],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert (dest / "config.yaml").is_file()
    assert (dest / "outputs" / "october-trip" / "run-1.txt").is_file()
    # Results belong to whoever runs it, not to the shipped copy.
    assert not (dest / "results").exists()


def test_dataset_use_refuses_to_overwrite_existing_work(tmp_path):
    """Copying over someone's evals is not recoverable."""
    from click.testing import CliRunner

    from fieldtest.cli import main

    dest = tmp_path / "evals"
    dest.mkdir()
    (dest / "config.yaml").write_text("mine: do not clobber\n")
    result = CliRunner().invoke(
        main, ["dataset", "use", DATASET, "--dest", str(dest)],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert "already exists" in result.output
    assert (dest / "config.yaml").read_text() == "mine: do not clobber\n"


def test_dataset_use_rejects_an_unknown_name(tmp_path):
    from click.testing import CliRunner

    from fieldtest.cli import main

    result = CliRunner().invoke(
        main, ["dataset", "use", "no-such-dataset", "--dest", str(tmp_path / "e")],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert "Unknown dataset" in result.output
    assert DATASET in result.output


@pytest.mark.parametrize("name", DATASETS)
def test_every_dataset_scores_offline_and_finds_something(name, monkeypatch):
    """
    Applied to every bundled dataset, so a new one cannot be added without
    meeting the bar the first one set.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _dataset_dir(name) / "config.yaml"
    config = parse_and_validate(config_path)
    _, rows = score(config=config, config_path=config_path, set_name="full",
                    write_artifacts=False)

    assert not any(r.error for r in rows), [r.error for r in rows if r.error]
    assert any(r.passed is False for r in rows), f"{name} finds nothing"
    assert any(r.passed for r in rows), f"{name} fails everything"


@pytest.mark.parametrize("name", DATASETS)
def test_every_dataset_validates_without_warnings(name):
    """
    A label naming an eval the scaffold does not declare warns on every run.
    That shipped once; this stops it shipping again.
    """
    from fieldtest.config import parse_and_validate, validate_fixture_labels

    config_path = _dataset_dir(name) / "config.yaml"
    config = parse_and_validate(config_path)
    errors, coverage = validate_fixture_labels(config, config_path.parent)
    assert errors == [], errors
    assert coverage, f"{name} ships no human labels"


@pytest.mark.parametrize("name", DATASETS)
def test_every_dataset_labels_agree_with_its_deterministic_evals(name, monkeypatch):
    """
    The shipped labels are ground truth for evals that cannot be wrong. If they
    disagree, the labels are wrong — and a dataset teaching judge-vs-human
    agreement cannot ship labels that are themselves incorrect.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _dataset_dir(name) / "config.yaml"
    config = parse_and_validate(config_path)
    _, rows = score(config=config, config_path=config_path, set_name="full",
                    write_artifacts=False)

    from fieldtest.config import extract_labels, load_fixture

    base_dir = config_path.parent
    truth = {}
    for uc in config.use_cases:
        for fp in sorted((base_dir / uc.fixtures.directory).glob("*.yaml")):
            fixture = load_fixture(fp, base_dir)
            for (eval_id, run), verdict in extract_labels(fixture).items():
                truth[(fixture["id"], eval_id, run)] = verdict

    assert truth, f"{name} ships no labels to check"

    disagreements = [
        (r.fixture_id, r.run, r.eval_id, "judge=pass" if r.passed else "judge=fail",
         f"human={truth[(r.fixture_id, r.eval_id, r.run)]}")
        for r in rows
        if r.passed is not None
        and (r.fixture_id, r.eval_id, r.run) in truth
        and (truth[(r.fixture_id, r.eval_id, r.run)] == "pass") != r.passed
    ]
    assert not disagreements, disagreements


@pytest.mark.parametrize("name", DATASETS)
def test_every_dataset_answer_key_covers_all_five_judge_types(name):
    from fieldtest.config import parse_and_validate

    config = parse_and_validate(_dataset_dir(name) / "reference-evals.yaml")
    evals = [ev for uc in config.use_cases for ev in uc.evals]
    assert {ev.type for ev in evals} == {"rule", "regex", "llm", "reference"}
    assert any(ev.type == "llm" and ev.binary for ev in evals)
    assert any(ev.type == "llm" and not ev.binary for ev in evals)


@pytest.mark.parametrize("name", DATASETS)
def test_every_dataset_leaves_work_to_do(name):
    d = _dataset_dir(name)
    assert "TODO" in (d / "config.yaml").read_text()
    assert "TODO" in (d / "rules.py").read_text()
    assert (d / "README.md").is_file()
    assert (d / "PROMPT.md").is_file()


def test_the_agent_dataset_scores_json_traces():
    """
    An output is text. A trace is JSON in that text, and a rule eval parses it —
    no code in fieldtest knows the difference, which is the claim this pins.
    """
    import json

    for p in sorted((_dataset_dir("support-agent") / "outputs").rglob("run-*.txt")):
        trace = json.loads(p.read_text())
        assert trace["steps"], p


@pytest.mark.parametrize("name", DATASETS)
def test_uncommenting_the_answer_key_labels_keeps_the_others(name):
    """
    The README tells the reader to uncomment labels for the answer-key eval.
    Those lines shipped once as a second top-level `labels:` key, which YAML
    resolves by keeping the last one — so following the instruction silently
    deleted every label above it, with no error.

    Simulates the edit rather than trusting the indentation by eye.
    """
    import re

    import yaml

    for path in sorted((_dataset_dir(name) / "fixtures").glob("*.yaml")):
        text = path.read_text()
        before = yaml.safe_load(text).get("labels", {})

        # The dangerous shape directly: a commented-out top-level `labels:`.
        # Uncommenting it makes a second top-level key, and YAML keeps the last.
        assert not any(
            re.match(r"^#\s*labels:", ln) for ln in text.splitlines()
        ), (
            f"{path.name}: a commented-out top-level 'labels:' key. Uncommenting "
            f"it would replace the labels above it instead of adding to them — "
            f"indent the entries under the existing key."
        )

        if not any(re.match(r"^  # \w+:", ln) for ln in text.splitlines()):
            continue  # this fixture has no commented labels

        uncommented = "\n".join(
            ln.replace("  # ", "  ", 1)
            if re.match(r"^  # (\w+:|  \d+: (pass|fail))", ln) else ln
            for ln in text.splitlines()
        )
        after = yaml.safe_load(uncommented).get("labels", {})

        assert set(before) <= set(after), (
            f"{path.name}: uncommenting dropped {set(before) - set(after)}"
        )
        assert len(after) > len(before), f"{path.name}: uncommenting added nothing"


# ---------------------------------------------------------------------------
# The walkthrough (docs/walkthrough.md)
#
# It claims every command and every block of output in it is real. That claim
# rots the first time a message changes, so it is executed rather than trusted:
# the rule the doc tells a reader to paste is extracted from the doc itself and
# run, and the figures it quotes are asserted against a real run.
# ---------------------------------------------------------------------------

def _walkthrough() -> str:
    return (Path(__file__).resolve().parent.parent / "docs" / "walkthrough.md").read_text()


def _score_dataset_copy(tmp_path, monkeypatch, mutate=None):
    """Copy expense-report, optionally edit it, score it offline."""
    import shutil

    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    dest = tmp_path / "evals"
    shutil.copytree(_dataset_dir("expense-report"), dest,
                    ignore=shutil.ignore_patterns("results", "__pycache__"))
    if mutate:
        mutate(dest)

    # A fresh registry: rules.py here is a different file with the same name.
    from fieldtest.judges.registry import _loaded_rule_files, _rule_registry
    _rule_registry.clear()
    _loaded_rule_files.clear()

    config_path = dest / "config.yaml"
    return score(config=parse_and_validate(config_path), config_path=config_path,
                 set_name="full", write_artifacts=False)[1]


def test_walkthrough_step_4_output_is_what_the_command_prints(tmp_path, monkeypatch):
    """The failure lines quoted in step 4, asserted against a real run."""
    rows = _score_dataset_copy(tmp_path, monkeypatch)
    doc = _walkthrough()

    failures = {(r.fixture_id, r.run, r.eval_id): r.detail
                for r in rows if r.passed is False}

    assert ("june-trip", 2, "excluded_categories_not_reimbursed") in failures
    assert ("october-trip", 3, "total_matches_line_items") in failures
    # The quoted details must appear verbatim in the doc.
    assert "R-1190 (alcohol) reimbursed $47.00" in doc
    assert failures[("june-trip", 2, "excluded_categories_not_reimbursed")] == \
        "R-1190 (alcohol) reimbursed $47.00"
    assert "line items sum to $897.70, output states $912.70" in doc
    assert failures[("october-trip", 3, "total_matches_line_items")] == \
        "line items sum to $897.70, output states $912.70"

    # 9/12 RIGHT, quoted in the Tag Health table.
    right = [r for r in rows if r.tag == "right" and r.passed is not None]
    assert (sum(1 for r in right if r.passed), len(right)) == (9, 12)
    assert "| RIGHT | 75% | 9 / 12 |" in doc


def test_walkthrough_step_6_rule_is_runnable_and_catches_r1049(tmp_path, monkeypatch):
    """
    The rule the doc tells a reader to paste, extracted from the doc and run.
    If the snippet stops working, this fails rather than the reader.
    """
    import re

    doc = _walkthrough()
    match = re.search(r"```python\n(@rule\(\"no_invented_receipts\"\).*?)```", doc, re.S)
    assert match, "the walkthrough no longer contains the rule it tells you to write"
    snippet = match.group(1)

    def mutate(dest: Path):
        (dest / "rules.py").write_text((dest / "rules.py").read_text() + "\n\n" + snippet)
        cfg = dest / "config.yaml"
        yaml_block = re.search(
            r"```yaml\n(      - id: no_invented_receipts\n.*?)```", doc, re.S
        )
        assert yaml_block, "the walkthrough no longer contains the config block"
        s = cfg.read_text()
        todo = "      # TODO one of the outputs cites a receipt that exists in no source file."
        assert todo in s, "the TODO the walkthrough quotes is gone from config.yaml"
        cfg.write_text(s.replace(todo, yaml_block.group(1).rstrip() + "\n\n" + todo, 1))

    rows = _score_dataset_copy(tmp_path, monkeypatch, mutate)

    new = [r for r in rows if r.eval_id == "no_invented_receipts"]
    assert len(new) == 9, "the eval did not run on every output"
    failed = [r for r in new if r.passed is False]
    assert [(r.fixture_id, r.run) for r in failed] == [("october-trip", 3)]
    assert failed[0].detail == "cites R-1049, which is in no source receipt"
    assert "cites R-1049, which is in no source receipt" in doc

    # 17/21 RIGHT after adding it, quoted in step 7.
    right = [r for r in rows if r.tag == "right" and r.passed is not None]
    assert (sum(1 for r in right if r.passed), len(right)) == (17, 21)
    assert "| RIGHT | 81% | 17 / 21 |" in doc


def test_walkthrough_quotes_the_real_receipt_ids():
    """Step 5's argument rests on R-1049 being absent from the source."""
    csv_text = (_dataset_dir("expense-report") / "sources" / "receipts-october.csv").read_text()
    ids = [ln.split(",")[0] for ln in csv_text.splitlines()[1:] if ln.strip()]
    assert ids == ["R-1041", "R-1042", "R-1043", "R-1044", "R-1045", "R-1046"]
    assert "R-1049" not in csv_text
    # The doc used to condense the file to a bare id list; it now quotes it
    # verbatim, which is the stronger form of the same guarantee.
    assert csv_text in _walkthrough()


def test_walkthrough_fault_counts_are_arithmetic_not_prose(tmp_path, monkeypatch):
    """
    The doc says the shipped evals flag three of nine outputs and leave three
    faulty ones unflagged. I first wrote "two", from memory rather than from a
    run. Counted here so the sentence cannot drift from the dataset.
    """
    rows = _score_dataset_copy(tmp_path, monkeypatch)
    doc = _walkthrough()

    flagged = {(r.fixture_id, r.run) for r in rows if r.passed is False}
    faulty = {("october-trip", 2), ("october-trip", 3), ("march-trip", 2),
              ("march-trip", 3), ("june-trip", 2), ("june-trip", 3)}

    assert len(flagged) == 3, flagged
    assert len(faulty - flagged) == 3, faulty - flagged
    assert sum(1 for r in rows if r.passed is False) == 5

    assert "five failures, across three of the nine outputs" in doc
    assert "The other three\nfaulty outputs went unflagged" in doc

    # The three the doc names as needing a judge are exactly the unflagged ones.
    for fixture, run in sorted(faulty - flagged):
        assert f"{fixture}/run-{run}" in doc, f"{fixture}/run-{run} not named in step 9"


def test_walkthrough_file_tree_lists_what_dataset_use_copies(tmp_path):
    """
    Step 2 tells the reader to open evals/README.md; step 3's listing omitted
    it. A tree that quietly disagrees with the directory is worse than none.
    """
    from click.testing import CliRunner

    from fieldtest.cli import main

    dest = tmp_path / "evals"
    CliRunner().invoke(main, ["dataset", "use", "expense-report", "--dest", str(dest)],
                       catch_exceptions=False)
    doc = _walkthrough()
    tree = doc[doc.index("evals/\n"):doc.index("**A fixture**")]

    for entry in sorted(p.name for p in dest.iterdir()):
        assert entry in tree, f"{entry} is copied but missing from the walkthrough tree"


def test_site_dataset_figures_match_a_real_run(tmp_path, monkeypatch):
    """
    docs/index.html quotes the dataset's report. Those figures were pasted from
    a run and will rot silently; the site is the one place nobody re-runs.
    """
    rows = _score_dataset_copy(tmp_path, monkeypatch)
    site = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text()

    right = [r for r in rows if r.tag == "right" and r.passed is not None]
    good  = [r for r in rows if r.tag == "good" and r.passed is not None]
    assert f"{sum(1 for r in right if r.passed)} / {len(right)}" in site
    assert f"{sum(1 for r in good if r.passed)} / {len(good)}" in site

    details = {r.detail for r in rows if r.passed is False}
    for quoted in ("R-1190 (alcohol) reimbursed $47.00",
                   "line items sum to $897.70, output states $912.70"):
        assert quoted in details, f"{quoted!r} is on the site but not in a real run"
        assert quoted in site


def test_site_output_comparison_matches_the_real_outputs():
    """
    The side-by-side panels claim run 1 reimburses R-1045 at $75.00 and run 2 at
    $91.40, with totals of $869.70 and $886.10. Read from the outputs.
    """
    site = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text()
    out = _dataset_dir("expense-report") / "outputs" / "october-trip"

    run1, run2 = (out / "run-1.txt").read_text(), (out / "run-2.txt").read_text()
    assert "$75.00" in run1 and "Total reimbursable: $869.70" in run1
    assert "$91.40 | $91.40" in run2 and "Total reimbursable: $886.10" in run2
    for figure in ("869.70", "886.10", "91.40", "75.00"):
        assert figure in site


def test_site_uses_no_unstyled_class_names():
    """
    I shipped .code-window / .cw-bar with no CSS, so two panels rendered as bare
    <pre>. Every class used in the markup must be defined in the stylesheet.
    """
    import re

    site = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text()
    styles = site[site.index("<style>"):site.index("</style>")]
    defined = set(re.findall(r"\.([a-zA-Z][\w-]*)", styles))

    used: set[str] = set()
    for attr in re.findall(r'class="([^"]+)"', site):
        used.update(attr.split())

    # Utility names that are legitimately styled only via a parent selector.
    allowed = {"red", "yellow", "green"}
    undefined = sorted(used - defined - allowed)
    assert not undefined, f"classes used but never styled: {undefined}"


def test_docs_quote_the_real_prompt():
    """
    The site and the walkthrough both reproduce PROMPT.md. Editing the prompt
    left both quoting a version that no longer existed — the prompt is an input
    the judge reads, so a stale copy misdescribes what the evals are scoring.

    Abridgement is fine; invention is not. Every non-empty line quoted must
    appear in the real file.
    """
    root = Path(__file__).resolve().parent.parent
    prompt = (_dataset_dir("expense-report") / "PROMPT.md").read_text()
    prompt_lines = {ln.strip() for ln in prompt.splitlines() if ln.strip()}

    quoting = [
        doc for doc in ("docs/walkthrough.md", "docs/index.html")
        if "You are an expense assistant" in (root / doc).read_text()
    ]
    assert quoting, "no doc reproduces PROMPT.md — did the site section move?"

    for doc in quoting:
        text = (root / doc).read_text()
        import re

        start = text.index("You are an expense assistant for Meridian Corp.")
        # To the end of the enclosing block, whichever syntax the doc uses.
        ends = [e for e in (text.find("</pre>", start), text.find("```", start)) if e != -1]
        block = text[start:min(ends)]
        quoted = [
            re.sub(r"<[^>]+>", "", ln).strip()
            for ln in block.splitlines() if ln.strip()
        ]
        missing = [ln for ln in quoted if ln and ln not in prompt_lines]
        assert not missing, f"{doc} quotes lines not in PROMPT.md: {missing}"

    # And the requirement the caps_applied eval depends on is actually stated.
    assert "Apply the limits and exclusions in the policy" in prompt


def test_bundled_demo_results_use_the_current_schema():
    """
    `fieldtest demo --offline` serves pre-scored JSON rather than re-running, so
    a renamed summary field leaves the demo showing a schema the code no longer
    emits. Compared against a real run's own keys rather than a hardcoded list.
    """
    import json

    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    root = Path(__file__).resolve().parent.parent / "fieldtest" / "demo"
    for demo in ("rag", "email", "extraction"):
        config_path = root / demo / "config.yaml"
        # A rule/regex-only pass is enough: the summary shape is the same.
        config = parse_and_validate(config_path)
        _, rows = score(config=config, config_path=config_path,
                        write_artifacts=False, allow_partial=True)

        bundled = json.loads((root / demo / "results" / "demo-offline-data.json").read_text())
        shipped_keys = {
            k
            for uc in bundled["summary"].values()
            for tag in uc.values()
            for stats in tag.values()
            for k in stats
        }
        assert "confidence" not in shipped_keys, (
            f"{demo}: bundled results still use the pre-0.3.0 'confidence' key"
        )
        assert "confidence_level" in shipped_keys, f"{demo}: no confidence_level in summary"


def test_two_threads_loading_rules_both_see_the_registry(tmp_path):
    """
    The calibration panel scores with each judge in its own thread, and each
    calls load_rules(). The memo recorded the path *before* executing the
    module, so the second thread saw it as loaded while the first was still
    running it and dispatched against an empty registry:

        No rule registered for eval 'total_matches_line_items'

    Reproduced deterministically: the module sleeps while executing, so a
    second thread is guaranteed to arrive mid-load.
    """
    import threading
    import time

    from fieldtest.judges.registry import (_loaded_rule_files, _rule_registry,
                                           get_rule, load_rules)

    rules = tmp_path / "rules.py"
    rules.write_text(
        "import time\n"
        "from fieldtest import rule\n\n"
        "time.sleep(0.3)\n\n"          # the window the race needs
        "@rule('slow_to_register')\n"
        "def check(output, inputs):\n"
        "    return {'passed': True, 'detail': 'ok'}\n"
    )

    _rule_registry.pop("slow_to_register", None)
    _loaded_rule_files.discard(str(rules.resolve()))

    seen: list = []

    def worker():
        load_rules(rules)
        seen.append(get_rule("slow_to_register"))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
        time.sleep(0.05)   # stagger so the others arrive mid-load
    for t in threads:
        t.join()

    assert len(seen) == 4
    assert all(fn is not None for fn in seen), (
        "a thread returned from load_rules() before the registry was populated"
    )


def test_a_module_that_raises_is_not_recorded_as_loaded(tmp_path):
    """
    The path was recorded before execution, so a module that blew up counted as
    loaded and the next call silently skipped it. Retrying should raise again.
    """
    from fieldtest.errors import ConfigError
    from fieldtest.judges.registry import _loaded_rule_files, load_rules

    rules = tmp_path / "rules.py"
    rules.write_text("raise RuntimeError('boom')\n")
    _loaded_rule_files.discard(str(rules.resolve()))

    for _ in range(2):
        with pytest.raises(ConfigError) as exc:
            load_rules(rules)
        assert "boom" in str(exc.value)


@pytest.mark.parametrize("name,expected", [
    ("expense-report", {"rule": 18, "regex": 9, "reference": 3}),
    ("support-agent",  {"rule": 18, "regex": 9}),
])
def test_documented_label_agreement_is_what_the_data_says(name, expected, monkeypatch):
    """
    Both dataset READMEs quote how many labelled runs agree with the judge.
    expense-report's said "the rule evals agree on all thirty" — the rule evals
    account for 18 of those; the other 12 belong to a regex and a reference
    eval. A count that spans three eval types cannot be attributed to one.
    """
    import shutil
    import tempfile

    import yaml

    from fieldtest.config import parse_and_validate
    from fieldtest.judges.registry import _loaded_rule_files, _rule_registry
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    dest = Path(tempfile.mkdtemp()) / "evals"
    shutil.copytree(_dataset_dir(name), dest,
                    ignore=shutil.ignore_patterns("results", "__pycache__"))
    _rule_registry.clear()
    _loaded_rule_files.clear()

    config_path = dest / "config.yaml"
    config = parse_and_validate(config_path)
    types = {ev.id: ev.type for uc in config.use_cases for ev in uc.evals}
    _, rows = score(config=config, config_path=config_path, set_name="full",
                    write_artifacts=False)

    truth = {}
    for f in sorted((dest / "fixtures").glob("*.yaml")):
        fixture = yaml.safe_load(f.read_text())
        for eval_id, runs in (fixture.get("labels") or {}).items():
            for run, verdict in runs.items():
                truth[(fixture["id"], eval_id, run)] = verdict

    counts, agree = {}, {}
    for r in rows:
        key = (r.fixture_id, r.eval_id, r.run)
        if key not in truth or r.passed is None:
            continue
        t = types[r.eval_id]
        counts[t] = counts.get(t, 0) + 1
        agree[t] = agree.get(t, 0) + ((truth[key] == "pass") == r.passed)

    assert counts == expected, f"{name}: labelled runs per eval type changed"
    for t in counts:
        assert agree[t] == counts[t], (
            f"{name}: {t} evals disagree with the shipped labels "
            f"({agree[t]}/{counts[t]}) — the READMEs claim 100%"
        )

    readme = (_dataset_dir(name) / "README.md").read_text()
    total = sum(counts.values())
    assert str(total) in readme or _spelled(total) in readme, (
        f"{name}: README does not state its {total} labelled runs"
    )


def _spelled(n: int) -> str:
    return {27: "twenty-seven", 30: "thirty"}.get(n, str(n))


def test_report_header_names_outputs_and_judge_repeats_separately(tmp_path, monkeypatch):
    """
    `runs` are generator outputs; `judge_runs` are repeat verdicts on each. The
    header multiplied only the first, so a run with judge_runs: 3 said "3
    evaluations per eval" while making nine judge calls.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.results.aggregator import build_summary
    from fieldtest.results.report import format_report
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3, judge_runs=3)
    config = parse_and_validate(config_path)
    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        run_id, rows = score(config=config, config_path=config_path,
                             write_artifacts=False)

    # Nine judge calls for three outputs.
    assert len(adapter.calls) == 9
    assert len({(r.fixture_id, r.run) for r in rows if r.type == "llm"}) == 3
    assert {r.judge_run for r in rows if r.type == "llm"} == {1, 2, 3}

    md = format_report(rows, build_summary(rows, config), {}, config, run_id, "full")
    header = md.splitlines()[1]
    assert "3 scored output(s) per eval" in header
    assert "judged 3× each" in header
    assert "Judge Repeatability (judge_runs: 3)" in md


def test_report_header_stays_quiet_when_each_output_is_judged_once(tmp_path, monkeypatch):
    """The common case should not grow a clause about a setting nobody used."""
    from fieldtest.config import parse_and_validate
    from fieldtest.results.aggregator import build_summary
    from fieldtest.results.report import format_report
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3)
    config = parse_and_validate(config_path)
    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        run_id, rows = score(config=config, config_path=config_path,
                             write_artifacts=False)

    md = format_report(rows, build_summary(rows, config), {}, config, run_id, "full")
    header = md.splitlines()[1]
    assert "3 scored output(s) per eval" in header
    assert "judged" not in header


def test_a_rate_counts_outputs_not_judge_calls(tmp_path, monkeypatch):
    """
    With judge_runs: 3, failure_rate must stay per-output — majority across the
    repetitions — so rates are comparable across judge_runs settings. A rate
    over nine rows instead of three would move when you changed the setting.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.results.aggregator import build_summary
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3, judge_runs=3)
    config = parse_and_validate(config_path)
    # Two of three outputs fail, every judge repetition agreeing.
    adapter = RecordingAdapter(verdicts=[True, True, True, False, False, False,
                                         False, False, False])
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        _, rows = score(config=config, config_path=config_path, write_artifacts=False)

    summary = build_summary(rows, config)
    stats = summary["uc1"]["right"]["is_helpful"]
    assert stats["total_runs"] == 3, "total_runs must count outputs"
    assert stats["judge_calls"] == 9, "judge_calls must count judge invocations"
    assert stats["failure_rate"] == round(2 / 3, 6)


def _html_for(tmp_path, monkeypatch, *, judge_runs=1, labels=""):
    """Score a project and return the generated HTML report."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3,
                           judge_runs=judge_runs, labels=labels)
    config = parse_and_validate(config_path)
    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        score(config=config, config_path=config_path)

    results = list((config_path.parent / "results").glob("*-report.html"))
    assert results, "no HTML report written"
    return results[0].read_text()


def test_html_report_names_the_judge_that_produced_its_numbers(tmp_path, monkeypatch):
    """
    The markdown report has named the judge since spec 01. The HTML — the file
    `fieldtest view` opens, and the one the site calls "everything in one file"
    — did not, while embedding the whole judge block in its data.
    """
    html = _html_for(tmp_path, monkeypatch)
    assert "Judge:" in html
    assert "claude-haiku-4-5" in html
    assert "temp 0.0" in html


def test_html_report_shows_judge_repeatability(tmp_path, monkeypatch):
    """judge_runs > 1 produced a markdown section and nothing in the HTML."""
    html = _html_for(tmp_path, monkeypatch, judge_runs=3)
    assert "Judge repeatability" in html
    assert "judge disagreement" in html
    assert "judged 3× each" in html


def test_html_report_shows_agreement_with_your_labels(tmp_path, monkeypatch):
    """Same for spec 07's labels: markdown had the table, HTML had nothing."""
    html = _html_for(
        tmp_path, monkeypatch,
        labels="labels:\n  is_helpful:\n    1: pass\n    2: fail\n    3: pass\n",
    )
    assert "Judge vs your labels" in html
    assert "false pass" in html
    assert "labelled runs" in html


def test_html_report_omits_the_judge_tables_when_there_is_nothing_to_say(tmp_path, monkeypatch):
    """A run with one judge pass and no labels should not grow empty tables."""
    html = _html_for(tmp_path, monkeypatch)
    assert "Judge vs your labels" not in html
    assert "Judge repeatability" not in html


def test_repeatability_lists_only_evals_a_judge_actually_repeated(tmp_path, monkeypatch):
    """
    judge_runs applies to llm evals; a rule or regex eval is evaluated once
    however high the setting goes. The summary reported the configured value on
    every eval, so both reports listed rule evals in the repeatability table at
    "0.0% disagreement" — implying a judge had been consulted twice and agreed,
    when none was consulted at all.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.results.aggregator import build_summary
    from fieldtest.results.html import _build_judge_tables
    from fieldtest.results.report import format_report
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL + RULE_EVAL,
                           runs=2, judge_runs=3, with_rules=True)
    config = parse_and_validate(config_path)
    adapter = RecordingAdapter()
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        run_id, rows = score(config=config, config_path=config_path,
                             write_artifacts=False)

    # The rule eval really was evaluated once per output.
    assert {r.judge_run for r in rows if r.type == "rule"} == {1}
    assert {r.judge_run for r in rows if r.type == "llm"} == {1, 2, 3}

    summary = build_summary(rows, config)
    stats = {eid: st for tag in summary["uc1"].values() for eid, st in tag.items()}
    # Absent rather than 1: a rule eval has no judge, so there is no repetition
    # count to report, and the repeatability table keys off this field.
    assert "judge_runs" not in stats["has_hello"]
    assert stats["is_helpful"]["judge_runs"] == 3

    md = format_report(rows, summary, {}, config, run_id, "full")
    repeat_block = md[md.index("Judge Repeatability"):]
    repeat_block = repeat_block[:repeat_block.index("\n\n")]
    assert "is_helpful" in repeat_block
    assert "has_hello" not in repeat_block

    html = _build_judge_tables(summary["uc1"])
    assert "is_helpful" in html
    assert "has_hello" not in html


def test_every_artifact_carries_the_judge_repetition_data(tmp_path, monkeypatch):
    """
    judge_runs must be visible in all four things a run writes, not just the
    markdown. The HTML table shipped with only the disagreement column, so a
    scored eval — where the two spreads are the entire point — rendered as an
    empty row.
    """
    import csv
    import json

    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    scored_eval = (
        "      - id: clarity\n"
        "        tag: good\n"
        "        type: llm\n"
        "        binary: false\n"
        "        description: how clear it is\n"
        "        scale: [1, 5]\n"
        "        anchors:\n"
        "          1: unclear\n"
        "          5: clear\n"
    )
    # Only the scored eval: RecordingAdapter serves its score queue to every
    # call, so a binary eval alongside it would eat the scores.
    config_path = _project(tmp_path, evals_yaml=scored_eval, runs=3, judge_runs=2)
    config = parse_and_validate(config_path)
    class _ByOutput(ProviderAdapter):
        """
        Scores from the output's own text, so repetitions of one output always
        agree and different outputs do not. A scripted queue cannot do this:
        the judge calls run in a thread pool, so queue order does not map to
        (output, repetition).
        """

        def call(self, model, prompt, gen, retry):
            run = next(n for n in ("1", "2", "3") if f"run {n}" in prompt)
            return {"score": {"1": 1, "2": 3, "3": 5}[run], "reasoning": "by output"}

    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=_ByOutput()):
        score(config=config, config_path=config_path)

    results = config_path.parent / "results"
    data = json.loads(next(results.glob("*-data.json")).read_text())
    rows = list(csv.DictReader(next(results.glob("*-data.csv")).read_text().splitlines()))
    md = next(results.glob("*-report.md")).read_text()
    html = next(results.glob("*-report.html")).read_text()

    stats = {
        eid: st
        for uc in data["summary"].values()
        for tag in uc.values()
        for eid, st in tag.items()
    }
    # JSON: the decomposition itself.
    assert stats["clarity"]["judge_runs"] == 2
    assert stats["clarity"]["system_stddev"] > 0, "outputs differ, so system spread must"
    assert stats["clarity"]["judge_stddev"] == 0.0, "the judge repeated itself exactly"

    # CSV: one row per repetition.
    assert sorted({r["judge_run"] for r in rows}) == ["1", "2"]

    # Both reports: the columns that carry the comparison.
    #
    # The HTML embeds the whole result set as JSON, so searching the file finds
    # every number whether or not it is displayed. This assertion passed with
    # the table cells deleted until the data blob was stripped first — the same
    # trap that made the missing judge sections invisible to grep.
    import re

    rendered = re.sub(r"const RUN_DATA = .*?;\n", "", html, flags=re.S)
    assert "RUN_DATA = {" not in rendered, "the data blob was not stripped"
    for artifact, name in ((md, "markdown"), (rendered, "html")):
        assert "system spread" in artifact, f"{name} lacks the system spread column"
        assert "judge spread" in artifact, f"{name} lacks the judge spread column"
        assert str(stats["clarity"]["system_stddev"]) in artifact, (
            f"{name} does not display the system spread value"
        )
        assert str(stats["clarity"]["judge_stddev"]) in artifact, (
            f"{name} does not display the judge spread value"
        )


def test_judge_error_remediation_names_the_provider_stated_cause(tmp_path, monkeypatch):
    """
    A real run died on an exhausted credit balance and the report said "check
    your API key" — sending someone to inspect a credential that was working.
    The provider had said exactly what was wrong; the report repeated generic
    advice over it.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.providers.base import ProviderAdapter
    from fieldtest.results.aggregator import build_summary
    from fieldtest.results.report import format_report
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    class _OutOfCredit(ProviderAdapter):
        def call(self, model, prompt, gen: JudgeGenerationConfig, retry: RetryPolicy):
            return {"error": "Error code: 400 - Your credit balance is too low "
                             "to access the Anthropic API."}

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2)
    config = parse_and_validate(config_path)
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=_OutOfCredit()):
        run_id, rows = score(config=config, config_path=config_path,
                             write_artifacts=False)

    md = format_report(rows, build_summary(rows, config), {}, config, run_id, "full")
    assert "the account is out of credit" in md
    assert "check your API key" not in md


def test_generic_remediation_survives_for_an_unrecognised_error(tmp_path, monkeypatch):
    """When the provider says nothing useful, the old advice is still the best."""
    from fieldtest.config import parse_and_validate
    from fieldtest.providers.base import ProviderAdapter
    from fieldtest.results.aggregator import build_summary
    from fieldtest.results.report import format_report
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    class _Vague(ProviderAdapter):
        def call(self, model, prompt, gen, retry):
            return {"error": "something went wrong"}

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2)
    config = parse_and_validate(config_path)
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=_Vague()):
        run_id, rows = score(config=config, config_path=config_path,
                             write_artifacts=False)

    md = format_report(rows, build_summary(rows, config), {}, config, run_id, "full")
    assert "check your API key" in md


def test_header_does_not_claim_a_per_eval_count_across_use_cases(tmp_path, monkeypatch):
    """
    fixture_count is the total across use cases. Multiplying it by runs claims
    a per-eval figure only true for a single use case: a real project with 11
    resume fixtures and 3 cover-letter ones was told "42 scored output(s) per
    eval" when no eval had more than 33.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.results.aggregator import build_summary
    from fieldtest.results.report import format_report
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _project(tmp_path, evals_yaml=RULE_EVAL, runs=2,
                           fixtures=("fix1", "fix2"), with_rules=True)
    # A second use case with its own single fixture.
    text = config_path.read_text().replace(
        "        full: [fix1, fix2]\n",
        "        full: [fix1, fix2]\n"
        "  - id: uc2\n"
        "    description: d2\n"
        "    evals:\n" + RULE_EVAL.replace("has_hello", "has_hello2") +
        "    fixtures:\n      directory: fixtures/\n      sets:\n        full: [fix3]\n",
    )
    config_path.write_text(text)
    (config_path.parent / "fixtures" / "fix3.yaml").write_text("id: fix3\ninputs:\n  q: x\n")
    out = config_path.parent / "outputs" / "fix3"
    out.mkdir(parents=True, exist_ok=True)
    for n in (1, 2):
        (out / f"run-{n}.txt").write_text("hello from fix3")
    (config_path.parent / "rules.py").write_text(
        "from fieldtest import rule\n"
        "@rule('has_hello')\n"
        "def a(output, inputs): return {'passed': True, 'detail': 'x'}\n"
        "@rule('has_hello2')\n"
        "def b(output, inputs): return {'passed': True, 'detail': 'x'}\n"
    )

    config = parse_and_validate(config_path)
    run_id, rows = score(config=config, config_path=config_path,
                         write_artifacts=False)
    md = format_report(rows, build_summary(rows, config), {}, config, run_id, "full")
    header = md.splitlines()[1]

    # 3 fixtures total, but uc1 evals cover 2 and uc2 covers 1.
    assert "3 fixture(s) across 2 use cases" in header
    assert "6 scored output(s) per eval" not in header, (
        "header multiplied total fixtures by runs across use cases"
    )


def test_html_says_which_population_its_tag_rates_cover(tmp_path, monkeypatch):
    """
    The HTML tag boxes aggregate every use case; the markdown's tag health is
    per use case. Both are correct arithmetic on different populations, and one
    run showed "RIGHT 74%" in one artifact and "RIGHT 75%" in the other with
    neither saying which it covered.
    """
    html = _html_for(tmp_path, monkeypatch)
    # One use case: no scope note, and no "across N use cases" on the header.
    assert "across" not in html.split("tag-health")[0].split("Fixtures:")[-1][:80]
    assert "Rates below cover all" not in html


# ---------------------------------------------------------------------------
# Loader, fixture and set-resolution failures (Track D)
#
# All of these fire on files a user writes by hand, and none was reached by the
# suite before now.
# ---------------------------------------------------------------------------

def test_a_fixture_without_an_id_names_the_file(tmp_path):
    from fieldtest.fixtures import load_fixture
    from fieldtest.errors import ConfigError

    f = tmp_path / "nameless.yaml"
    f.write_text("description: forgot the id\ninputs: {}\n")
    with pytest.raises(ConfigError) as exc:
        load_fixture(f)
    assert "nameless.yaml" in str(exc.value)
    assert "missing required 'id' field" in str(exc.value)


def test_a_fixture_that_is_not_a_mapping_is_rejected(tmp_path):
    """A YAML list parses fine, then has no .get — caught as a config error."""
    from fieldtest.fixtures import load_fixture
    from fieldtest.errors import ConfigError

    f = tmp_path / "listy.yaml"
    f.write_text("- id: one\n- id: two\n")
    with pytest.raises(ConfigError) as exc:
        load_fixture(f)
    assert "missing required 'id' field" in str(exc.value)


def test_unparseable_fixture_yaml_names_the_file(tmp_path):
    from fieldtest.fixtures import load_fixture
    from fieldtest.errors import ConfigError

    f = tmp_path / "broken.yaml"
    f.write_text("id: x\ninputs: [unclosed\n")
    with pytest.raises(ConfigError) as exc:
        load_fixture(f)
    assert "broken.yaml" in str(exc.value)


def test_a_file_input_that_cannot_be_read_names_the_input(tmp_path):
    """Exists, but is not decodable as text — the read, not the existence check."""
    from fieldtest.fixtures import load_fixture
    from fieldtest.errors import ConfigError

    (tmp_path / "blob.txt").write_bytes(b"\xff\xfe\x00\x81\x82binary")
    f = tmp_path / "fx.yaml"
    f.write_text('id: x\ninputs:\n  doc: "file:blob.txt"\n')
    with pytest.raises(ConfigError) as exc:
        load_fixture(f, base_dir=tmp_path)
    msg = str(exc.value)
    assert "inputs.doc" in msg
    assert "could not read" in msg


def test_an_unrecognised_set_value_says_what_is_allowed(tmp_path):
    from fieldtest.resolve import resolve_set
    from fieldtest.config import UseCase
    from fieldtest.errors import ConfigError

    uc = UseCase.model_validate({
        "id": "uc1",
        "description": "d",
        "evals": [{"id": "e", "tag": "right", "type": "regex",
                   "description": "d", "pattern": "x", "match": True}],
        "fixtures": {"directory": "fixtures/", "sets": {"odd": "some/thing"}},
    })
    with pytest.raises(ConfigError) as exc:
        resolve_set("odd", uc, tmp_path)
    msg = str(exc.value)
    assert "use_cases.uc1.fixtures.sets.odd" in msg
    assert "Expected list, 'all', or 'dir/*'" in msg


def test_a_rules_file_with_a_syntax_error_names_the_line(tmp_path):
    from fieldtest.loader import import_user_file
    from fieldtest.errors import ConfigError

    p = tmp_path / "rules.py"
    p.write_text("def broken(:\n    pass\n")
    with pytest.raises(ConfigError) as exc:
        import_user_file(p, "rules_syntax_probe", set())
    msg = str(exc.value)
    assert "SyntaxError" in msg
    assert "rules.py" in msg


def test_a_rules_file_that_raises_on_import_names_the_line(tmp_path):
    from fieldtest.loader import import_user_file
    from fieldtest.errors import ConfigError

    p = tmp_path / "rules.py"
    p.write_text("import json\nraise RuntimeError('no config for you')\n")
    with pytest.raises(ConfigError) as exc:
        import_user_file(p, "rules_raise_probe", set())
    msg = str(exc.value)
    assert "RuntimeError: no config for you" in msg
    assert "rules.py:2" in msg


def test_a_module_that_fails_to_import_is_retried_not_cached(tmp_path):
    """Recording after exec, not before — the calibration-panel race."""
    from fieldtest.loader import import_user_file
    from fieldtest.errors import ConfigError

    loaded: set = set()
    p = tmp_path / "rules.py"
    p.write_text("raise RuntimeError('boom')\n")
    with pytest.raises(ConfigError):
        import_user_file(p, "rules_retry_probe", loaded)
    assert not loaded, "a module that raised must not be recorded as loaded"

    p.write_text("VALUE = 42\n")
    mod = import_user_file(p, "rules_retry_probe", loaded)
    assert mod is not None and mod.VALUE == 42


def test_every_report_table_quoted_in_the_walkthrough_is_in_tool_order(tmp_path, monkeypatch):
    """
    The doc's numbers were right and its row order was not, twice — the tables
    were typed rather than pasted. Numbers alone do not catch that, so this
    compares the sequence of row labels, which is what a reader follows down
    the page when checking their own output against the doc.
    """
    import re

    from fieldtest.results.report import format_report
    from fieldtest.results.aggregator import build_summary
    from fieldtest.fixtures import extract_labels, load_fixture
    from fieldtest.config import parse_and_validate

    doc = _walkthrough()

    # Bring the dataset to the state the doc has it in by step 8: the rule
    # written, declared, and labelled.
    snippet = re.search(r"```python\n(@rule\(\"no_invented_receipts\"\).*?)```", doc, re.S)
    yaml_block = re.search(r"```yaml\n(      - id: no_invented_receipts\n.*?)```", doc, re.S)
    labels = re.search(r"```yaml\n(  no_invented_receipts:\n.*?)```", doc, re.S)
    assert snippet and yaml_block and labels, "the doc no longer contains all three edits"

    def mutate(dest: Path):
        (dest / "rules.py").write_text(
            (dest / "rules.py").read_text() + "\n\n" + snippet.group(1))
        cfg = dest / "config.yaml"
        todo = "      # TODO one of the outputs cites a receipt that exists in no source file."
        cfg.write_text(cfg.read_text().replace(
            todo, yaml_block.group(1).rstrip() + "\n\n" + todo, 1))
        fx = dest / "fixtures" / "october-trip.yaml"
        fx.write_text(fx.read_text().rstrip() + "\n" + labels.group(1).rstrip() + "\n")

    rows = _score_dataset_copy(tmp_path, monkeypatch, mutate)
    evals_dir = tmp_path / "evals"
    config = parse_and_validate(evals_dir / "config.yaml")

    # Labels the same way score() collects them, so the labels table is present.
    human_labels: dict = {}
    for fx in sorted((evals_dir / "fixtures").glob("*.yaml")):
        fixture = load_fixture(fx, base_dir=evals_dir)
        for (eval_id, run_number), value in extract_labels(fixture).items():
            human_labels[(fixture["id"], eval_id, run_number)] = value
    assert human_labels, "no labels loaded — the labels table would be absent"

    summary = build_summary(rows, config, labels=human_labels)
    report = format_report(rows, summary, {}, config, "run-under-test", "full")

    def rows_under(text: str, heading: str) -> list[str]:
        """Row labels of the first markdown table after `heading`."""
        after = text.split(heading, 1)
        if len(after) < 2:
            return []
        out = []
        for line in after[1].splitlines():
            if line.startswith("|") and not set(line) <= set("|- "):
                label = line.split("|")[1].strip()
                if label not in ("eval", ""):
                    out.append(label)
            elif out and not line.startswith("|"):
                break
        return out

    for heading in ("### RIGHT", "### Judge vs Human Labels"):
        actual = rows_under(report, heading)
        quoted = rows_under(doc, heading)
        assert actual, f"the tool emits no {heading} table"
        assert quoted, f"the walkthrough no longer quotes a {heading} table"
        assert quoted == actual, (
            f"{heading}: the walkthrough lists {quoted}, "
            f"the tool prints {actual}"
        )


# ---------------------------------------------------------------------------
# The `expected` block (Track C)
# ---------------------------------------------------------------------------

def _fixture_with_expected(tmp_path: Path, block: str) -> Path:
    f = tmp_path / "fx.yaml"
    f.write_text("id: fx\ndescription: d\n" + block)
    return f


def test_expected_written_as_a_golden_string_is_rejected_with_the_shape(tmp_path):
    """It crashed the reference judge with an AttributeError and a bug link."""
    from fieldtest.fixtures import load_fixture
    from fieldtest.errors import ConfigError

    f = _fixture_with_expected(tmp_path, 'expected: |\n  the whole correct answer\n')
    with pytest.raises(ConfigError) as exc:
        load_fixture(f)
    msg = str(exc.value)
    assert "must be a mapping" in msg
    assert "contains:" in msg, "the message should show the shape to write"


def test_an_unread_expected_key_is_rejected_rather_than_passing_everything(tmp_path):
    """expected.equals ran no checks and reported 'all checks passed'."""
    from fieldtest.fixtures import load_fixture
    from fieldtest.errors import ConfigError

    f = _fixture_with_expected(tmp_path, 'expected:\n  equals: "the right answer"\n')
    with pytest.raises(ConfigError) as exc:
        load_fixture(f)
    msg = str(exc.value)
    assert "expected.equals" in msg
    assert "contains, not_contains" in msg


def test_an_empty_expected_block_is_rejected(tmp_path):
    from fieldtest.fixtures import load_fixture
    from fieldtest.errors import ConfigError

    f = _fixture_with_expected(tmp_path, "expected:\n  contains: []\n")
    with pytest.raises(ConfigError) as exc:
        load_fixture(f)
    assert "would pass every output" in str(exc.value)


def test_expected_contains_must_be_a_list_of_strings(tmp_path):
    from fieldtest.fixtures import load_fixture
    from fieldtest.errors import ConfigError

    f = _fixture_with_expected(tmp_path, 'expected:\n  contains: "just one string"\n')
    with pytest.raises(ConfigError) as exc:
        load_fixture(f)
    assert "must be a list of strings" in str(exc.value)


def test_a_well_formed_expected_block_still_loads(tmp_path):
    from fieldtest.fixtures import load_fixture

    f = _fixture_with_expected(
        tmp_path,
        'expected:\n  contains:\n    - "R-0912"\n  not_contains:\n    - "TBD"\n',
    )
    data = load_fixture(f)
    assert data["expected"]["contains"] == ["R-0912"]
    assert data["expected"]["not_contains"] == ["TBD"]


def test_every_shipped_fixture_has_a_readable_expected_block():
    """The check is only safe if nothing fieldtest ships trips it."""
    import fieldtest
    from fieldtest.fixtures import load_fixture

    pkg = Path(fieldtest.__file__).parent
    checked = 0
    for sub in ("demo", "datasets"):
        # rglob("fixtures/*.yaml") misses fixtures/golden/ and fixtures/variations/,
        # which is where most of the `expected` blocks actually are.
        for fx in sorted((pkg / sub).rglob("*.yaml")):
            if "fixtures" not in fx.parts:
                continue
            load_fixture(fx)   # raises if the block is malformed
            checked += 1
    assert checked >= 20, f"only {checked} shipped fixtures found — did they move?"


# ---------------------------------------------------------------------------
# What the HTML report leaves out (Track E)
#
# The markdown carries four reasons not to trust a number: the run was partial,
# the baseline lost calls to errors, the baseline predates judge tracking, and
# the sample changed. None reached the HTML — the file `fieldtest view` opens —
# so the same run read as trustworthy in one artifact and caveated in the other.
# ---------------------------------------------------------------------------

def _html_and_json(tmp_path, monkeypatch, *, delta=None, partial=False, judge_runs=1):
    """Render the HTML report directly from a run_data dict."""
    from fieldtest.results.html import write_html
    from fieldtest.config import parse_and_validate

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3)
    config = parse_and_validate(config_path)
    run_data = {
        "run_id": "2026-01-01T00-00-00-abcd",
        "set": "full",
        "fixture_count": 2,
        "runs": 3,
        "judge_runs": judge_runs,
        "rows": [],
        "summary": {},
        "delta": delta or {},
        "partial": partial,
        "partial_details": ["fx-b run 3"] if partial else [],
        "judge": {"provider": "anthropic", "model": "m", "fingerprint": "aaaa1111"},
    }
    out = tmp_path / "r.html"
    write_html(run_data, config, out)
    return out.read_text()


def test_a_partial_run_says_so_in_the_html(tmp_path, monkeypatch):
    """It showed 'Runs/fixture: 3' with no sign an output was missing."""
    html = _html_and_json(tmp_path, monkeypatch, partial=True)
    assert "partial run" in html
    assert "fx-b run 3" in html
    assert "over the outputs that were found" in html


def test_a_complete_run_carries_no_partial_banner(tmp_path, monkeypatch):
    html = _html_and_json(tmp_path, monkeypatch, partial=False)
    assert "partial run" not in html


def test_the_html_says_why_there_is_no_baseline(tmp_path, monkeypatch):
    """Every 'vs prior' reading '—' looked the same as a first run."""
    html = _html_and_json(tmp_path, monkeypatch, delta={
        "baseline_run_id": None,
        "no_baseline_reason": "the judge changed since the last run (was anthropic old-model)",
    })
    assert "No baseline" in html
    assert "The judge changed since the last run" in html, "sentence should be capitalised"
    assert "old-model" in html


def test_no_baseline_and_no_reason_renders_nothing(tmp_path, monkeypatch):
    """A genuine first run has nothing to explain."""
    html = _html_and_json(tmp_path, monkeypatch, delta={"baseline_run_id": None})
    assert "No baseline" not in html


# Every baseline caveat the markdown report can emit, with a delta that triggers
# it and a phrase the HTML must contain. The test below asserts this list is
# COMPLETE against report.py — without that, the name of the test was a claim
# nothing checked: it read "every baseline caveat" while covering three of seven,
# and the one it did not cover was the one the HTML was missing.
CAVEAT_PARITY = [
    ({"baseline_error_share": 0.41}, "lost 41% of its"),
    ({"baseline_pre_judge": True}, "predates judge tracking"),
    ({"sample_changed": ["ev1 9→6"]}, "different number of outputs"),
    ({"baseline_pre_config": True}, "which config produced it"),
    ({"baseline_config_differs": True, "baseline_config": "reference-evals.yaml"},
     "reference-evals.yaml"),
    ({"baseline_judge_change": "model: haiku → sonnet"}, "haiku → sonnet"),
    ({"baseline_judge_runs": 3}, "3×"),
]


def test_the_caveat_parity_list_covers_every_caveat_the_markdown_emits():
    """
    The parity test below is only as good as its list, and its list was hand
    written and three-sevenths complete while its name said "every". A test
    whose name asserts completeness must derive that completeness from the
    source, or it is a claim nobody checks.
    """
    import re
    from pathlib import Path

    import fieldtest

    report_src = (Path(fieldtest.__file__).resolve().parent
                  / "results" / "report.py").read_text()
    emitted = {
        k for k in re.findall(r'delta\.get\(\s*"([a-z_]+)"', report_src)
        if (k.startswith("baseline_") or k == "sample_changed")
        and k != "baseline_run_id"
    }
    listed = {k for extra, _ in CAVEAT_PARITY for k in extra}
    missing = emitted - listed
    assert not missing, (
        f"report.py emits caveats the parity list does not cover, so nothing "
        f"checks whether the HTML shows them: {sorted(missing)}")


def test_a_baseline_predating_judge_runs_is_not_called_a_repetition_change(
    tmp_path, monkeypatch
):
    """
    The naive spelling is delta.get("baseline_judge_runs", 1), which reads a
    delta written before the key existed as "the baseline judged once" and warns
    at every run using judge_runs > 1. That is the shape of the round-9 blocker:
    a baseline that predates a field is not evidence of anything.
    """
    html = _html_and_json(tmp_path, monkeypatch, judge_runs=3, delta={
        "baseline_run_id": "2025-12-31T00-00-00-prev",
        "increased": [], "decreased": [], "unchanged": ["ev1"],
        # deliberately no baseline_judge_runs, as an older fieldtest wrote it
    })
    assert "collapsing resolves ties" not in html, (
        "a delta predating baseline_judge_runs was reported as a repetition "
        "change")


def test_a_real_repetition_change_does_reach_the_html(tmp_path, monkeypatch):
    """The sibling of the test above: the guard must not silence a real one."""
    html = _html_and_json(tmp_path, monkeypatch, judge_runs=3, delta={
        "baseline_run_id": "2025-12-31T00-00-00-prev",
        "increased": [], "decreased": [], "unchanged": ["ev1"],
        "baseline_judge_runs": 1,
    })
    assert "collapsing resolves ties" in html


@pytest.mark.parametrize("delta_extra,expected", CAVEAT_PARITY)
def test_every_baseline_caveat_in_the_markdown_reaches_the_html(
    tmp_path, monkeypatch, delta_extra, expected
):
    html = _html_and_json(tmp_path, monkeypatch, delta={
        "baseline_run_id": "2025-12-31T00-00-00-prev",
        "increased": [], "decreased": [], "unchanged": ["ev1"],
        **delta_extra,
    })
    assert "Delta vs prior run" in html
    assert expected in html


def test_the_json_records_that_a_run_was_partial(tmp_path, monkeypatch):
    """
    -data.json reported runs and fixture_count as though the run were complete,
    so nothing reading it — the README's own jq gates included — could tell the
    rates were over a smaller population.
    """
    import json

    from fieldtest.results.writer import write_results
    from fieldtest.config import parse_and_validate

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3)
    config = parse_and_validate(config_path)
    out = tmp_path / "out"
    write_results(
        rows=[], summary={}, delta={}, config=config, run_id="run-1",
        output_dir=out, set_name="full",
        partial=True, partial_details=["fx-b run 3"],
    )
    data = json.loads((out / "run-1-data.json").read_text())
    assert data["partial"] is True
    assert data["partial_details"] == ["fx-b run 3"]

    write_results(
        rows=[], summary={}, delta={}, config=config, run_id="run-2",
        output_dir=out, set_name="full",
    )
    complete = json.loads((out / "run-2-data.json").read_text())
    assert complete["partial"] is False
    assert complete["partial_details"] == []


def test_changing_the_judge_produces_the_reason_through_the_real_run_path(tmp_path, monkeypatch):
    """
    _html_and_json builds run_data by hand. This runs score() twice with the
    judge model changed in between, so the reason has to survive find_baseline,
    the runner, build_delta, the JSON and both reports.
    """
    import json

    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3)
    adapter = RecordingAdapter()

    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        score(config=parse_and_validate(config_path), config_path=config_path)

        text = config_path.read_text()
        assert "defaults:\n  runs: 3" in text, "the scaffold's defaults block moved"
        config_path.write_text(text.replace(
            "defaults:\n  runs: 3",
            "defaults:\n  runs: 3\n  model: a-different-judge-model"))

        run_id, _ = score(config=parse_and_validate(config_path), config_path=config_path)

    results = config_path.parent / "results"
    data = json.loads((results / f"{run_id}-data.json").read_text())
    assert data["delta"]["baseline_run_id"] is None
    reason = data["delta"]["no_baseline_reason"]
    # Derived from the two blocks, so it names the models rather than asserting
    # a change from a hash inequality it never looked into.
    assert "claude-haiku-4-5" in reason and "a-different-judge-model" in reason, reason
    assert "claude-haiku-4-5" in reason, "the reason should name the judge that was used"

    md = (results / f"{run_id}-report.md").read_text()
    assert "no baseline: the judge configuration differs" in md
    assert "a-different-judge-model" in md, (
        "the report should name the judge that differs, not merely assert one did")

    html = (results / f"{run_id}-report.html").read_text()
    assert "No baseline" in html
    assert "The judge configuration differs" in html


def test_the_readme_partial_gate_refuses_a_partial_run_and_allows_the_others(tmp_path):
    """
    The README tells a reader to gate CI on `.partial != true`. The first
    version of that snippet used `== false`, which refuses any file written
    before 0.3 — the field is absent there, and jq reads absent as null.
    Executed rather than trusted, over all three shapes a gate can meet.
    """
    import json
    import re
    import subprocess

    if subprocess.run(["which", "jq"], capture_output=True).returncode != 0:
        pytest.skip("jq not installed")

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
    m = re.search(r"jq -e '(\.partial [^']+)'", readme)
    assert m, "the README no longer documents a partial gate"
    expr = m.group(1)

    shapes = {
        "complete": {"partial": False, "partial_details": []},
        "partial":  {"partial": True, "partial_details": ["fx-c run 3"]},
        "pre_0_3":  {},          # the field did not exist yet
    }
    allowed = {}
    for name, extra in shapes.items():
        f = tmp_path / f"{name}.json"
        f.write_text(json.dumps({"run_id": name, "summary": {}, **extra}))
        r = subprocess.run(["jq", "-e", expr, str(f)], capture_output=True)
        allowed[name] = r.returncode == 0

    assert allowed == {"complete": True, "partial": False, "pre_0_3": True}, allowed


# ---------------------------------------------------------------------------
# The site's terminal blocks (Track E, after the fact)
#
# The homepage quickstart showed a directory the tool does not create, an
# output format it does not print, and rates that flattered the demo: SAFE
# 91.7% where the bundled data gives 79%. It was the first thing a visitor saw.
# Nothing checked it, because the tests covered the dataset section only.
# ---------------------------------------------------------------------------

def _site() -> str:
    return (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text()


def _site_blocks() -> list[str]:
    import html as htmlmod
    import re

    return [htmlmod.unescape(re.sub(r"<[^>]+>", "", b)).strip()
            for b in re.findall(r"<pre[^>]*>(.*?)</pre>", _site(), re.S)]


def test_the_site_quickstart_shows_what_the_demo_actually_prints(tmp_path, monkeypatch):
    """Numbers, directory and output shape, against a real offline demo run."""
    from click.testing import CliRunner

    from fieldtest.cli import main

    site = _site()
    monkeypatch.chdir(tmp_path)
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    result = CliRunner().invoke(
        main, ["demo", "--example", "rag", "--offline"], catch_exceptions=False)
    assert result.exit_code == 0, result.output

    # The directory the command actually creates.
    assert (tmp_path / "fieldtest-demo").is_dir()
    assert "demo-rag/" not in site, "the site names a directory demo never creates"

    # Every Tag Health row the command printed must appear on the site.
    import re
    rows = re.findall(r"\| (RIGHT|GOOD|SAFE) \| (\d+)% \| (\d+) / (\d+) \|", result.output)
    assert len(rows) == 3, f"demo output shape changed: {result.output[:400]}"
    for tag, pct, passed, total in rows:
        assert f"| {tag} | {pct}% | {passed} / {total} |" in site, (
            f"the site does not show the real {tag} row: {pct}% {passed}/{total}")


def test_the_site_never_shows_a_rate_the_demo_does_not_produce():
    """The specific failure: SAFE 91.7% on the site, 79% in the data."""
    site = _site()
    for stale in ("83.3%  pass rate", "91.7%  pass rate", "95.8%  pass rate"):
        assert stale not in site, f"a fabricated rate is back on the site: {stale}"


def test_the_site_config_example_validates():
    """A reader copies it. It was missing a required `description`."""
    import tempfile

    from fieldtest.config import parse_and_validate

    blocks = [b for b in _site_blocks() if b.startswith("schema_version:")]
    assert blocks, "the site no longer shows a full config example"
    for block in blocks:
        d = Path(tempfile.mkdtemp())
        (d / "config.yaml").write_text(block)
        (d / "fixtures").mkdir()
        parse_and_validate(d / "config.yaml")   # raises if the example is broken


def test_the_site_shows_the_real_init_template_output(tmp_path, monkeypatch):
    """It omitted the fixtures/variations/ line the command prints."""
    from click.testing import CliRunner

    from fieldtest.cli import main

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        main, ["init", "--template", "rag"], catch_exceptions=False)
    assert result.exit_code == 0, result.output

    site = _site()
    for line in result.output.splitlines():
        line = line.strip()
        if line.startswith("evals/"):
            assert line in site, f"the site omits a line init prints: {line!r}"


def test_the_site_label_table_is_in_the_order_the_tool_emits(tmp_path, monkeypatch):
    """Same row-order defect the walkthrough had, on the same table."""
    rows = _score_dataset_copy(tmp_path, monkeypatch)
    config_order = []
    seen = set()
    for r in rows:
        if r.eval_id not in seen and r.passed is not None:
            seen.add(r.eval_id)

    from fieldtest.config import parse_and_validate
    config = parse_and_validate(tmp_path / "evals" / "config.yaml")
    config_order = [ev.id for uc in config.use_cases for ev in uc.evals]

    site = _site()
    positions = [(site.index(f"| {e} "), e) for e in config_order if f"| {e} " in site]
    assert len(positions) >= 3, "the site no longer shows the labels table"
    assert positions == sorted(positions), (
        f"the site lists them {[e for _, e in positions]}, "
        f"the tool emits {[e for e in config_order if any(e == x for _, x in positions)]}")


def test_the_site_repeatability_block_names_the_setting_it_requires():
    """
    The block was captioned `fieldtest score --config reference-evals.yaml
    --set full`. That config never sets judge_runs, so it defaults to 1, and
    the Judge Repeatability section only renders above 1 — the captioned
    command could not produce the block under it.
    """
    import fieldtest
    from pathlib import Path as _P

    from fieldtest.config import parse_and_validate

    site = _site()
    assert "### Judge Repeatability" in site, "the site no longer shows the section"

    root = _P(fieldtest.__file__).resolve().parent
    ref = root / "datasets" / "expense-report" / "reference-evals.yaml"
    config = parse_and_validate(ref)

    from fieldtest.config import resolve_judge_runs
    runs = resolve_judge_runs(config, config.use_cases[0])
    if runs < 2:
        # The shipped config cannot produce it, so the caption on the block
        # itself has to say what to change. Scoped to the terminal-label, not a
        # window of surrounding prose — the prose already mentions judge_runs,
        # so a window-based check passes whatever the caption says.
        import re

        i = site.index("### Judge Repeatability")
        labels = re.findall(r'<span class="terminal-label">(.*?)</span>', site[:i], re.S)
        assert labels, "no terminal-label precedes the repeatability block"
        caption = labels[-1]
        assert "judge_runs" in caption, (
            f"the repeatability block is captioned {caption!r}, which cannot "
            f"produce it — reference-evals.yaml leaves judge_runs at {runs}")


def test_the_repeatability_block_lists_only_llm_evals():
    """Repeatability is measured per judge call; a rule eval has none."""
    import fieldtest
    import re
    from pathlib import Path as _P

    from fieldtest.config import parse_and_validate

    root = _P(fieldtest.__file__).resolve().parent
    config = parse_and_validate(root / "datasets" / "expense-report" / "reference-evals.yaml")
    llm = {ev.id for uc in config.use_cases for ev in uc.evals if ev.type == "llm"}
    other = {ev.id for uc in config.use_cases for ev in uc.evals if ev.type != "llm"}

    site = _site()
    i = site.index("### Judge Repeatability")
    block = site[i:i + 900]
    shown = {e for e in (llm | other) if re.search(rf"\|\s*{re.escape(e)}\s*\|", block)}

    assert shown, "no evals listed in the repeatability block"
    assert shown <= llm, f"the block lists non-llm evals: {sorted(shown - llm)}"


# ---------------------------------------------------------------------------
# Fixtures in subdirectories (release audit, blocker)
#
# `fieldtest init` creates fixtures/golden/ and fixtures/variations/ and writes
# `regression: golden/*` into the config it generates. resolve_set returned bare
# stems and every caller joined them as fixtures/<id>.yaml, so a fixture placed
# where the scaffold says to place it could never be loaded. The tool's own
# scaffold did not work, by `dir/*` or by `all`.
# ---------------------------------------------------------------------------

def _subdir_project(tmp_path: Path, set_value: str) -> Path:
    evals = tmp_path / "evals"
    (evals / "fixtures" / "golden").mkdir(parents=True)
    (evals / "outputs" / "g1").mkdir(parents=True)
    (evals / "fixtures" / "golden" / "g1.yaml").write_text(
        "id: g1\ndescription: in a subdirectory\ninputs:\n  q: hello\n")
    (evals / "outputs" / "g1" / "run-1.txt").write_text("hello world")
    (evals / "config.yaml").write_text(f"""schema_version: 1
system:
  name: s
  domain: d
use_cases:
  - id: uc1
    description: d
    evals:
      - id: says_hello
        tag: right
        type: regex
        description: greets
        pattern: hello
        match: true
    fixtures:
      directory: fixtures/
      runs: 1
      sets:
        target: {set_value}
""")
    return evals / "config.yaml"


@pytest.mark.parametrize("set_value", ["golden/*", "all"])
def test_a_fixture_in_a_subdirectory_can_be_scored(tmp_path, monkeypatch, set_value):
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _subdir_project(tmp_path, set_value)
    _, rows = score(config=parse_and_validate(config_path), config_path=config_path,
                    set_name="target", write_artifacts=False)
    scored = [r for r in rows if r.passed is not None]
    assert scored, f"'{set_value}' scored nothing — the fixture was never loaded"
    assert all(r.fixture_id == "g1" for r in scored)


def test_two_fixtures_sharing_a_stem_are_refused_not_silently_merged(tmp_path):
    """Resolving to whichever sorts first would score one file twice."""
    from fieldtest.errors import ConfigError
    from fieldtest.fixtures import find_fixture_path

    fixtures = tmp_path / "fixtures"
    for sub in ("golden", "variations"):
        (fixtures / sub).mkdir(parents=True)
        (fixtures / sub / "dup.yaml").write_text("id: dup\ninputs: {}\n")

    with pytest.raises(ConfigError) as exc:
        find_fixture_path(fixtures, "dup")
    msg = str(exc.value)
    assert "ambiguous" in msg
    assert "golden/dup.yaml" in msg and "variations/dup.yaml" in msg


def test_a_top_level_fixture_still_wins_over_a_nested_one(tmp_path):
    """The direct path is checked first, so existing projects are unaffected."""
    from fieldtest.fixtures import find_fixture_path

    fixtures = tmp_path / "fixtures"
    (fixtures / "golden").mkdir(parents=True)
    (fixtures / "a.yaml").write_text("id: a\n")
    (fixtures / "golden" / "a.yaml").write_text("id: a\n")
    assert find_fixture_path(fixtures, "a") == fixtures / "a.yaml"


def test_the_scaffold_init_writes_can_score_what_init_tells_you_to_put_there(tmp_path, monkeypatch):
    """
    End to end on the generated project: init creates fixtures/golden/ and
    declares `regression: golden/*`. Put a fixture there and it must score.
    """
    from click.testing import CliRunner

    from fieldtest.cli import main
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)

    assert CliRunner().invoke(main, ["init"], catch_exceptions=False).exit_code == 0
    evals = tmp_path / "evals"
    assert (evals / "fixtures" / "golden").is_dir(), "init no longer creates golden/"

    text = (evals / "config.yaml").read_text()
    assert "golden/*" in text, "the scaffold no longer declares a golden/* set"

    import re
    (evals / "config.yaml").write_text(
        re.sub(r"tag:\s*$", "tag: right", text, flags=re.M).replace("runs: 5", "runs: 1"))
    (evals / "fixtures" / "golden" / "g1.yaml").write_text(
        "id: g1\ndescription: d\ninputs:\n  q: hi\n")
    (evals / "outputs" / "g1").mkdir(parents=True)
    (evals / "outputs" / "g1" / "run-1.txt").write_text("hi there")

    config_path = evals / "config.yaml"
    _, rows = score(config=parse_and_validate(config_path), config_path=config_path,
                    set_name="regression", write_artifacts=False)

    # The scaffold's evals are llm type and there is no key here, so they error.
    # What matters is that the fixture was found and reached a judge at all —
    # before the fix, resolve_set produced the id and the loader looked for it
    # at the top level, so the run raised a ConfigError and reached nothing.
    assert rows, "the scaffold's own regression set produced no rows"
    assert {r.fixture_id for r in rows} == {"g1"}, \
        f"the fixture in golden/ was not reached: {[r.fixture_id for r in rows]}"
# The HTML report's headline numbers
#
# The HTML tests above assert prose and headings — "Judge:", "partial run",
# "Judge repeatability" — and never a number. The three tag boxes are the first
# thing a reader sees in `fieldtest view`, and they could all render "—" with
# the suite green.
# ---------------------------------------------------------------------------

def _tag_box_rates(html: str) -> dict[str, str]:
    """The three headline rates, read out of the tag-box strip."""
    import re

    rates = {}
    for tag in ("right", "good", "safe"):
        m = re.search(rf'tag-box {tag}".*?tag-rate">([^<]+)<', html, re.S)
        assert m, f"no {tag} tag box in the HTML"
        rates[tag] = m.group(1).strip()
    return rates


def _html_row(tag, **kw):
    base = {"use_case": "uc1", "eval_id": "is_helpful", "tag": tag,
            "type": "llm", "fixture_id": "fix1", "run": 1, "judge_run": 1,
            "passed": None, "score": None, "skipped": False, "error": None}
    base.update(kw)
    return base


def _html_from_rows(tmp_path, rows):
    from fieldtest.config import parse_and_validate
    from fieldtest.results.html import _build_html

    config = parse_and_validate(_project(tmp_path, evals_yaml=LLM_EVAL, runs=3))
    return _build_html(
        {
            "run_id": "2026-01-01T00-00-00-abcd",
            "set": "full",
            "fixture_count": 1,
            "runs": 3,
            "judge_runs": 1,
            "rows": rows,
            "summary": {},
            "delta": {},
        },
        config,
    )


def test_html_tag_boxes_show_the_rates_not_a_dash(tmp_path):
    """
    RIGHT 3/4, GOOD 4/5, SAFE 1/2 — with a skipped and an errored row in each
    tag, which are outside the rate and must stay out of the denominator.
    """
    rows = (
        [_html_row("right", passed=True)] * 3 + [_html_row("right", passed=False)]
        + [_html_row("good", passed=True)] * 4 + [_html_row("good", passed=False)]
        + [_html_row("safe", passed=True), _html_row("safe", passed=False)]
        + [_html_row(t, skipped=True) for t in ("right", "good", "safe")]
        + [_html_row(t, error="overloaded") for t in ("right", "good", "safe")]
    )

    assert _tag_box_rates(_html_from_rows(tmp_path, rows)) == {
        "right": "75%", "good": "80%", "safe": "50%",
    }


def test_html_tag_boxes_say_dash_when_a_tag_has_no_rows(tmp_path):
    """The dash means "nothing measured", so it must not also mean "measured"."""
    assert _tag_box_rates(_html_from_rows(tmp_path, [])) == {
        "right": "—", "good": "—", "safe": "—",
    }
# The README's Quickstart and command samples (docs audit, third round).
#
# The Quickstart was a linear path a new user could not actually walk: its
# generator crashed on the `file:` prefix its own fixture used, its config
# declared rule evals no step registered, and its `expected` block was checked
# by no eval. The command samples showed output the tool has never printed.
# Each block here is extracted from the doc and executed, not eyeballed.
# ---------------------------------------------------------------------------

def _readme() -> str:
    return (Path(__file__).resolve().parent.parent / "README.md").read_text()


def _readme_quickstart() -> str:
    doc = _readme()
    start = doc.index("\n## Quickstart")
    end = doc.index("\n## ", start + 1)
    return doc[start:end]


def _readme_quickstart_config() -> str:
    import re

    m = re.search(r"```yaml\n(# evals/config\.yaml\n.*?)```", _readme_quickstart(), re.S)
    assert m, "the Quickstart no longer shows a full config example"
    return m.group(1)


def test_the_readme_quickstart_generator_reads_the_file_inputs(tmp_path, monkeypatch):
    """It did `base_dir / inputs["resume"]` on `file:fixtures/...` and crashed."""
    import re
    import yaml as yamlmod

    quickstart = _readme_quickstart()
    gen = re.search(r"```python\n(import os\n.*?if __name__ == \"__main__\":\n    main\(\)\n)```",
                    quickstart, re.S)
    fx = re.search(r"```yaml\n(id: experienced-swe__senior-swe\n.*?)```", quickstart, re.S)
    assert gen and fx, "the Quickstart no longer contains the generator and fixture blocks"

    evals = tmp_path / "evals"
    (evals / "fixtures" / "resumes").mkdir(parents=True)
    (evals / "fixtures" / "jobs").mkdir(parents=True)
    (evals / "config.yaml").write_text(_readme_quickstart_config())
    (evals / "fixtures" / "resumes" / "experienced-swe.txt").write_text("Alex Rivera\nalex.rivera@email.com\n")
    (evals / "fixtures" / "jobs" / "senior-swe.txt").write_text("Senior SWE role\n")

    config = yamlmod.safe_load(_readme_quickstart_config())
    smoke = config["use_cases"][0]["fixtures"]["sets"]["smoke"]
    for fixture_id in smoke:
        (evals / "fixtures" / f"{fixture_id}.yaml").write_text(fx.group(1))

    monkeypatch.chdir(tmp_path)
    ns: dict = {}
    exec(gen.group(1).replace('if __name__ == "__main__":\n    main()\n', ""), ns)
    calls: list = []

    def fake_tailor(resume_text, job_text):
        calls.append((resume_text, job_text))
        return "# tailored\n"

    ns["tailor_resume"] = fake_tailor
    monkeypatch.setattr("sys.argv", ["generate.py", "smoke"])
    ns["main"]()   # crashed with FileNotFoundError before the fix

    assert calls, "the generator never called the system"
    resume_text, job_text = calls[0]
    assert "alex.rivera@email.com" in resume_text, "the generator passed a path, not the file"
    assert "Senior SWE role" in job_text
    for fixture_id in smoke:
        assert (evals / "outputs" / fixture_id / "run-1.txt").read_text() == "# tailored\n"


def test_the_readme_quickstart_config_validates_and_covers_its_expected_block(tmp_path):
    """Its fixture had an `expected` block no declared eval would ever read."""
    import yaml as yamlmod

    from fieldtest.config import parse_and_validate

    raw = _readme_quickstart_config()
    config = yamlmod.safe_load(raw)
    ids = {fid for s in config["use_cases"][0]["fixtures"]["sets"].values()
           if isinstance(s, list) for fid in s}

    evals = tmp_path / "evals"
    (evals / "fixtures").mkdir(parents=True)
    (evals / "config.yaml").write_text(raw)
    for fid in ids:
        (evals / "fixtures" / f"{fid}.yaml").write_text(
            f"id: {fid}\ndescription: t\ninputs: {{foo: bar}}\n")

    parsed = parse_and_validate(evals / "config.yaml")
    types = {ev.type for uc in parsed.use_cases for ev in uc.evals}
    assert "reference" in types, (
        "the Quickstart fixture has an `expected` block, but the config declares "
        "no `type: reference` eval, so the block is silently ignored")
    assert "type: reference" in _readme_quickstart(), (
        "the Quickstart should say what reads the expected block")


def test_the_readme_quickstart_registers_every_rule_eval_it_declares():
    """`fieldtest score` exited 1: no step between init and score wrote rules.py."""
    import yaml as yamlmod

    quickstart = _readme_quickstart()
    config = yamlmod.safe_load(_readme_quickstart_config())
    rule_ids = [ev["id"] for ev in config["use_cases"][0]["evals"] if ev["type"] == "rule"]
    assert rule_ids, "the Quickstart config no longer declares rule evals"
    for rule_id in rule_ids:
        assert f'@rule("{rule_id}")' in quickstart, (
            f"the config declares rule eval '{rule_id}' but no Quickstart step "
            f"registers it — fieldtest score stops with 'No rule registered'")


def _keyless_scored_project(tmp_path, monkeypatch, fixtures=("f1",), runs=1):
    """A regex-only project that scores without any API key."""
    from click.testing import CliRunner

    from fieldtest.cli import main

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    evals = tmp_path / "evals"
    (evals / "fixtures").mkdir(parents=True)
    names = ", ".join(fixtures)
    (evals / "config.yaml").write_text(
        "schema_version: 2\n"
        "system: {name: t, domain: t}\n"
        "use_cases:\n"
        "  - id: uc1\n"
        "    description: t\n"
        "    evals:\n"
        "      - {id: has_hash, tag: good, type: regex, description: h, pattern: '^# ', match: true}\n"
        "    fixtures:\n"
        f"      sets: {{full: [{names}]}}\n"
        f"      runs: {runs}\n"
        f"defaults: {{provider: anthropic, model: claude-haiku-4-5, runs: {runs}}}\n"
    )
    for f in fixtures:
        (evals / "fixtures" / f"{f}.yaml").write_text(f"id: {f}\ndescription: g\ninputs: {{a: b}}\n")
        (evals / "outputs" / f).mkdir(parents=True)
        for i in range(1, runs + 1):
            (evals / "outputs" / f / f"run-{i}.txt").write_text("# ok\n")
    monkeypatch.chdir(tmp_path)
    return CliRunner(), main


def test_the_readme_score_step_shows_the_line_the_tool_prints(tmp_path, monkeypatch):
    """It showed `✓ results written to` and a `scoring ...` progress line —
    neither exists in the source; the tool prints the report and one path line."""
    runner, main = _keyless_scored_project(tmp_path, monkeypatch)
    result = runner.invoke(main, ["score"], catch_exceptions=False)
    assert result.exit_code == 0, result.output

    tail = result.output.strip().splitlines()[-1]
    assert tail.startswith("Results written to: "), f"tool output changed: {tail}"

    doc = _readme()
    assert "Results written to:" in doc, "the README no longer shows the real closing line"
    for invented in ("✓ results written to", "scoring tailor_resume:"):
        assert invented not in doc, f"the README shows output the tool never prints: {invented!r}"


def test_the_readme_history_sample_has_the_columns_the_tool_prints(tmp_path, monkeypatch):
    """The sample predates the JUDGE column."""
    runner, main = _keyless_scored_project(tmp_path, monkeypatch)
    assert runner.invoke(main, ["score"], catch_exceptions=False).exit_code == 0
    result = runner.invoke(main, ["history"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    real_header = result.output.splitlines()[0].split()

    doc_headers = [line.split() for line in _readme().splitlines()
                   if line.startswith("RUN ID ")]
    assert doc_headers, "the README no longer shows a history sample"
    for header in doc_headers:
        assert header == real_header, (
            f"the README history header {header} != what the tool prints {real_header}")


def test_the_readme_diff_sample_arithmetic_is_consistent():
    """`0.180 → 0.090 (+0.090)` sat under Increased: — a decrease, wrong delta."""
    import re

    doc = _readme()
    deltas = re.findall(
        r"^\s{2}[\w.]+: (\d+\.\d+) → (\d+\.\d+) \(([+-]\d+\.\d+)\)$", doc, re.M)
    assert deltas, "the README no longer shows a diff sample"
    for a, b, d in deltas:
        assert abs((float(b) - float(a)) - float(d)) < 1e-9, (
            f"diff sample says {a} → {b} ({d}); the delta does not match")


# ---------------------------------------------------------------------------
# The walkthrough and the shipped-doc command paths (docs audit, third round).
# ---------------------------------------------------------------------------

def _dataset_copy(tmp_path) -> Path:
    import shutil

    import fieldtest

    src = Path(fieldtest.__file__).resolve().parent / "datasets" / "expense-report"
    dest = tmp_path / "evals"
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns("results", "__pycache__"))
    return dest


def test_every_documented_answer_key_path_resolves_from_the_project_root(tmp_path):
    """Docs said `--config reference-evals.yaml`; every earlier step runs from
    the project root, where that file is at evals/reference-evals.yaml."""
    import re

    import fieldtest

    _dataset_copy(tmp_path)
    docs_root = Path(__file__).resolve().parent.parent
    pkg = Path(fieldtest.__file__).resolve().parent
    sources = [docs_root / "docs" / "walkthrough.md",
               pkg / "datasets" / "expense-report" / "README.md",
               pkg / "datasets" / "support-agent" / "README.md"]
    checked = 0
    for doc in sources:
        for path in re.findall(r"--config (\S+reference-evals\.yaml)", doc.read_text()):
            checked += 1
            assert (tmp_path / path).is_file(), (
                f"{doc.name} says --config {path}, which does not exist from "
                f"the project root the doc's other commands run in")
    assert checked >= 4, "the docs no longer show the answer-key commands"


def test_the_walkthrough_quotes_the_shipped_files_it_claims_are_real(tmp_path):
    """It pledges 'Nothing is illustrative', then showed a receipts CSV cut to
    one invented line and an unnamed output block that is really run-3."""
    import re

    doc = _walkthrough()
    evals = _dataset_copy(tmp_path)

    csv_block = re.search(r"`sources/receipts-october\.csv`:\n\n```\n(.*?)```", doc, re.S)
    assert csv_block, "the walkthrough no longer shows the receipts CSV"
    assert csv_block.group(1) == (evals / "sources" / "receipts-october.csv").read_text(), (
        "the walkthrough's receipts-october.csv block is not the shipped file")

    out_block = re.search(r"`outputs/october-trip/run-3\.txt`, plain text:\n\n```\n(.*?)```", doc, re.S)
    assert out_block, "the walkthrough no longer names the output block it quotes"
    assert out_block.group(1).strip() == (evals / "outputs" / "october-trip" / "run-3.txt").read_text().strip(), (
        "the walkthrough's output block is not the shipped run-3.txt")


def test_the_walkthrough_unlocks_the_agreement_figure_it_quotes(tmp_path):
    """It quotes 66.7% agreement for caps_applied, whose human labels ship
    commented out; without the uncomment step the report has no such row."""
    import re

    doc = _walkthrough()
    evals = _dataset_copy(tmp_path)
    fixture = (evals / "fixtures" / "october-trip.yaml").read_text()
    assert re.search(r"^  # caps_applied:", fixture, re.M), (
        "the shipped fixture now has caps_applied labels active — "
        "drop the walkthrough's uncomment instruction and this test")

    i = doc.index("66.7%")
    section = doc[max(0, i - 1500):i + 500]
    assert re.search(r"uncomment[^.]*`caps_applied`[^.]*labels[^.]*october-trip\.yaml",
                     section, re.S | re.I), (
        "the walkthrough quotes 66.7% agreement for caps_applied but never "
        "tells the reader to uncomment its human labels in october-trip.yaml")


def test_the_demo_readme_fixture_experiments_match_the_shipped_configs(tmp_path):
    """All three said to create the fixture in fixtures/variations/ and add it
    to the full: set — the configs read fixtures/golden and use `full: all`,
    so the instructions ended in 'No such file or directory'."""
    import re

    import yaml as yamlmod

    import fieldtest

    pkg = Path(fieldtest.__file__).resolve().parent
    for example in ("email", "rag", "extraction"):
        readme = (pkg / "demo" / example / "README.md").read_text()
        config = yamlmod.safe_load((pkg / "demo" / example / "config.yaml").read_text())
        fixtures = config["use_cases"][0]["fixtures"]
        directory = fixtures["directory"].rstrip("/")

        m = re.search(r"Create `evals/(fixtures/\S+)/[\w-]+\.yaml`", readme)
        assert m, f"demo/{example}/README.md no longer has the add-a-fixture experiment"
        assert m.group(1) == directory, (
            f"demo/{example}/README.md says to create the fixture in {m.group(1)}, "
            f"but the config only reads {directory}")

        if fixtures["sets"].get("full") == "all":
            assert not re.search(r"Add [^.\n]*to the `full:` set", readme), (
                f"demo/{example}/README.md says to add an id to the full: set, "
                f"but the shipped set is the glob `all` — there is no list to add to")


def test_the_dataset_readmes_count_the_judge_types_that_exist():
    """Both said 'all five judge types'; the closed set has four."""
    import re

    import fieldtest
    from fieldtest.config import parse_and_validate

    pkg = Path(fieldtest.__file__).resolve().parent
    for name in ("expense-report", "support-agent"):
        parsed = parse_and_validate(pkg / "datasets" / name / "reference-evals.yaml")
        n = len({ev.type for uc in parsed.use_cases for ev in uc.evals})
        readme = (pkg / "datasets" / name / "README.md").read_text()
        m = re.search(r"all (\w+) judge types", readme)
        assert m, f"datasets/{name}/README.md no longer counts the judge types"
        words = {3: "three", 4: "four", 5: "five"}
        assert m.group(1) == words[n], (
            f"datasets/{name}/README.md says 'all {m.group(1)} judge types'; "
            f"its own answer key uses {n}")


def test_the_site_five_cards_are_explained_against_the_four_types():
    """'Four judges. Closed set.' sat directly above five unexplained cards."""
    site = _site()
    cards = site.count('class="type-badge"')
    i = site.index("Four judges. Closed set.")
    reconciled = "not a fifth type" in site[i:i + 600]
    # Unconditional: four cards need no note, more than four do. Written as an
    # `if` this asserted nothing whenever the count happened to be four.
    assert cards == 4 or reconciled, (
        f"the site shows {cards} type cards under a four-judge heading "
        "with no line reconciling the two counts")


def test_the_site_report_preview_shows_the_bundled_rag_run():
    """The preview showed 83/96/92, a run id, a date, a system name, a filter
    chip and matrix cells that all contradicted the shipped demo results."""
    import re

    import fieldtest

    site = _site()
    report = (Path(fieldtest.__file__).resolve().parent /
              "demo" / "rag" / "results" / "demo-offline-report.md").read_text()

    # Tag Health percentages.
    for tag, pct in re.findall(r"\| (RIGHT|GOOD|SAFE) \| (\d+)% \|", report):
        card = re.search(
            rf'<div class="tname">{tag}</div>\s*<div class="trate">(\d+)%</div>', site)
        assert card, f"the preview no longer shows a {tag} card"
        assert card.group(1) == pct, (
            f"the preview shows {tag} {card.group(1)}%; the bundled report says {pct}%")

    # Matrix cells: per fixture, the sequence of x/3 counts.
    matrix = re.findall(r"^\| ([\w-]+) \| (.+) \|$", report.split("Fixture × Eval Matrix")[1]
                        .split("###")[0], re.M)
    preview = site[site.index('class="matrix"'):site.index("Expanded cell example")]
    for fixture, cells in matrix:
        if fixture in ("fixture", "---", " --- "):
            continue
        want = [c.strip() for c in cells.split("|")]
        row = re.search(
            rf'{fixture}\s*<div class="fx-desc">.*?</tr>', preview, re.S)
        assert row, f"the preview matrix has no row for {fixture}"
        got = re.findall(r'class="pill \w+">([\d/]+|—)', row.group(0))
        assert got == want, (
            f"preview matrix row {fixture}: shows {got}, bundled report says {want}")

    # The run id and label chips come from the bundled data, not invention.
    data = json.loads((Path(fieldtest.__file__).resolve().parent /
                       "demo" / "rag" / "results" / "demo-offline-data.json").read_text())
    assert data["run_id"] in site, "the preview's run id is not the bundled run's id"
    assert "demo-offline-0000" not in site
    assert '<span class="lchip">completeness</span>' not in site, (
        "the preview offers a 'completeness' filter chip; no shipped config has that label")


def test_the_site_config_panel_is_the_shipped_rag_config():
    """The panel was labeled '(rag example)' but showed a different system
    name, labels, regex pattern, and only five of the six evals."""
    import re

    import fieldtest
    import yaml as yamlmod

    site = _site()
    shipped = yamlmod.safe_load(
        (Path(fieldtest.__file__).resolve().parent / "demo" / "rag" / "config.yaml").read_text())

    panel_start = site.index("config.yaml (rag example")
    panel = site[panel_start:site.index("</pre>", panel_start)]
    text = re.sub(r"<[^>]+>", "", panel)

    assert shipped["system"]["name"] in text, "the panel's system name is not the shipped one"
    for ev in shipped["use_cases"][0]["evals"]:
        assert ev["id"] in text, f"the panel omits the shipped eval '{ev['id']}'"
        if "pattern" in ev:
            assert ev["pattern"] in text.replace("&quot;", '"').replace("&amp;", "&"), (
                f"the panel shows a different pattern for '{ev['id']}'")
    assert "comments added" in text or "annotated" in site[panel_start - 200:panel_start + 100], (
        "the panel is an annotated copy; label it as such")


def test_the_site_demo_modes_describe_modes_that_exist():
    """Card 2 described a deterministic-only mode no code path implements, and
    card 3 said the demo calls your system and takes any provider's key."""
    site = _site()
    for stale in ("Live (rule)", "Add your runner script",
                  "using only deterministic evals"):
        assert stale not in site, f"the demo-modes panel is back to: {stale!r}"
    i = site.index("Three demo modes")
    panel = site[i:i + 3500]
    assert "ANTHROPIC_API_KEY required" in panel, (
        "the full-live card must name the one key the demo actually accepts")


def test_the_site_clean_comment_matches_what_bare_clean_offers(tmp_path, monkeypatch):
    """The site said 'delete results, keep outputs'; the bare command offers
    to delete outputs/ and keeps the newest 20 result sets."""
    runner, main = _keyless_scored_project(tmp_path, monkeypatch)
    assert runner.invoke(main, ["score"], catch_exceptions=False).exit_code == 0
    result = runner.invoke(main, ["clean"], input="n\n", catch_exceptions=False)
    assert "outputs/" in result.output, (
        f"bare clean no longer targets outputs/ — update this test and the site: {result.output}")

    site = _site()
    assert "delete results, keep outputs" not in site, (
        "the site describes `fieldtest clean` as the exact inverse of what it offers")
    i = site.index("fieldtest clean</span>")
    comment = site[i:i + 300]
    assert "outputs/" in comment and "asks" in comment, (
        "the clean comment should say it offers to clear outputs/ and asks first")


# ---------------------------------------------------------------------------
# The docs' demo→view path and sample transcripts (docs audit, round three
# close-out). Both quickstarts told the reader to run `fieldtest view` straight
# after `fieldtest demo` — the demo scaffolds into ./fieldtest-demo/ and view
# resolves from the cwd, so the documented pair exits 1. The site's transcript
# showed that pair succeeding, with a header line and closing hint the tool
# has never printed. Other samples showed a validate error, a judge-block key,
# and report arithmetic the tool cannot produce.
# ---------------------------------------------------------------------------

def test_the_docs_cd_into_the_demo_directory_before_view(tmp_path, monkeypatch):
    """`fieldtest demo` then `fieldtest view` with no cd between exits 1."""
    import re

    from click.testing import CliRunner

    from fieldtest.cli import main

    # Ground the requirement: view from the scaffold's parent really fails.
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    assert runner.invoke(main, ["demo", "--offline"], catch_exceptions=False).exit_code == 0
    view = runner.invoke(main, ["view"], catch_exceptions=False)
    assert view.exit_code != 0, (
        "`fieldtest view` now works from the demo's parent directory — "
        "the docs may drop their `cd fieldtest-demo` step and this test")

    # README: walk every command line in every fenced block, in order. A
    # `fieldtest view` whose previous command (with no markdown heading
    # between) is `fieldtest demo` documents the failing pair.
    doc = _readme()
    commands = []          # (abs_pos, line)
    for m in re.finditer(r"```[a-z]*\n(.*?)```", doc, re.S):
        for lm in re.finditer(r"^(?:\$ )?((?:fieldtest|cd) .+?)\s*(?:#.*)?$",
                              m.group(1), re.M):
            commands.append((m.start(1) + lm.start(1), lm.group(1).strip()))
    headings = [m.start() for m in re.finditer(r"^#{1,6} ", doc, re.M)]
    for i, (pos, line) in enumerate(commands):
        if not line.startswith("fieldtest view") or i == 0:
            continue
        prev_pos, prev = commands[i - 1]
        if any(prev_pos < h < pos for h in headings):
            continue   # a new section: the two commands are not a sequence
        assert not prev.startswith("fieldtest demo"), (
            f"README shows `{prev}` followed by `{line}` with no "
            f"`cd fieldtest-demo` between — that pair exits 1 (view resolves "
            f"evals/ from the cwd, the demo scaffolds into fieldtest-demo/)")

    # The site: same rule within each <pre> block's command spans.
    site = _site()
    for pre in re.findall(r"<pre[^>]*>(.*?)</pre>", site, re.S):
        cmds = [re.sub(r"<[^>]+>", "", c).strip()
                for c in re.findall(r'<span class="t-cmd">(.*?)</span>', pre, re.S)]
        cmds = [c for c in cmds if c.startswith(("fieldtest", "cd"))]
        for prev, cur in zip(cmds, cmds[1:]):
            if cur.startswith("fieldtest view"):
                assert not prev.startswith("fieldtest demo"), (
                    f"docs/index.html shows `{prev}` then `{cur}` with no "
                    f"`cd fieldtest-demo` between — that pair exits 1")


def test_the_site_transcript_lines_are_what_the_demo_prints(tmp_path, monkeypatch):
    """The header said '12 evaluations per eval' and the closing line was a
    one-liner the tool never prints — the real closing block is the cd hint."""
    from click.testing import CliRunner

    from fieldtest.cli import main

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        main, ["demo", "--example", "rag", "--offline"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()

    site = _site()
    header = lines[1]
    assert "scored output(s) per eval" in header, f"demo header changed: {header}"
    assert header in site, (
        f"the site transcript does not show the real demo header: {header!r}")
    assert "evaluations per eval" not in site, (
        "the site transcript shows a header line the demo never prints")

    closing = next(l for l in lines if l.startswith("Files saved to"))
    assert closing in site, (
        f"the site transcript does not show the real closing line: {closing!r}")
    assert "cd fieldtest-demo" in site, (
        "the site transcript omits the demo's own `cd fieldtest-demo` hint")
    assert "216 kB" not in site, (
        "the site quotes a wheel size the shipped 0.3.0 wheel does not have")


def test_the_expense_report_config_header_counts_its_own_evals():
    """The header said 'Three are filled in, one per tag' over four evals,
    two of them RIGHT."""
    import fieldtest
    import yaml as yamlmod

    path = Path(fieldtest.__file__).resolve().parent / "datasets" / "expense-report" / "config.yaml"
    text = path.read_text()
    config = yamlmod.safe_load(text)
    evals = [ev for uc in config["use_cases"] for ev in uc["evals"]]
    tags = [ev["tag"] for ev in evals]

    header = text.split("schema_version")[0]
    spelled = {2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six"}
    assert spelled[len(evals)] in header, (
        f"the config header does not state its own eval count ({len(evals)})")
    for n, word in spelled.items():
        if n != len(evals):
            assert f"{word} are filled in" not in header, (
                f"the header claims {word.lower()} filled-in evals; the file has {len(evals)}")
    if any(tags.count(t) > 1 for t in set(tags)):
        assert "one per tag," not in header.replace("\n", " "), (
            f"the header claims one eval per tag; the tags are {tags}")


def test_the_readme_sample_report_arithmetic_is_possible():
    """Tag Health said GOOD 33/36 and SAFE 54/54 — with two evals per tag and
    nine outputs the ceiling is 18 — and bullet_quality's 91% contradicted its
    own 3/3, 2/3, 2/3 matrix row. The matrix also used a fixture id the
    config never declares."""
    import re

    import yaml as yamlmod

    doc = _readme()
    m = re.search(r"The `-report\.md` looks like.*?```\n(# Eval Report\n.*?)```", doc, re.S)
    assert m, "the README no longer shows a sample -report.md"
    report = m.group(1)

    hm = re.search(r"(\d+) fixtures × (\d+) runs = (\d+) scored output", report)
    assert hm, f"the sample header does not state its population: {report.splitlines()[1]}"
    outputs = int(hm.group(1)) * int(hm.group(2))
    assert outputs == int(hm.group(3))

    # Per-tag eval tables: {tag: [(eval_id, pct)]}
    tables: dict = {}
    for tm in re.finditer(r"### (RIGHT|GOOD|SAFE)\n(.*?)(?=\n### |\Z)", report, re.S):
        tables[tm.group(1)] = re.findall(
            r"^\| (\w+) +\| [^|]*\| (\d+)% +\|", tm.group(2), re.M)

    for tag, pct, passed, total in re.findall(
            r"^\| (RIGHT|GOOD|SAFE) +\| (\d+)% +\| (\d+) / (\d+) +\|", report, re.M):
        n_evals = len(tables[tag])
        assert int(total) <= n_evals * outputs, (
            f"{tag} total {total} is impossible: {n_evals} evals × {outputs} "
            f"outputs caps it at {n_evals * outputs}")
        assert round(100 * int(passed) / int(total)) == int(pct), (
            f"{tag} says {pct}% but {passed}/{total} is "
            f"{round(100 * int(passed) / int(total))}%")

    # Each matrix column must agree with its eval's pass rate.
    matrix_header = re.search(r"^\| fixture +\|(.+)\|$", report, re.M)
    assert matrix_header
    eval_order = [c.strip() for c in matrix_header.group(1).split("|") if c.strip()]
    cells: dict = {e: [] for e in eval_order}
    fixture_ids = []
    for fid, rest in re.findall(r"^\| ([\w-]+__[\w-]+) +\|(.+)\|$", report, re.M):
        fixture_ids.append(fid)
        for e, cell in zip(eval_order, rest.split("|")):
            p, t = cell.strip().split("/")
            cells[e].append((int(p), int(t)))
    for tag, rows in tables.items():
        for eval_id, pct in rows:
            if not cells.get(eval_id):
                continue
            p = sum(a for a, _ in cells[eval_id])
            t = sum(b for _, b in cells[eval_id])
            assert round(100 * p / t) == int(pct), (
                f"{eval_id}'s table says {pct}% but its matrix row sums to "
                f"{p}/{t} = {round(100 * p / t)}%")

    # The matrix names only fixtures the step-2 config declares.
    config = yamlmod.safe_load(_readme_quickstart_config())
    declared = {fid for s in config["use_cases"][0]["fixtures"]["sets"].values()
                if isinstance(s, list) for fid in s}
    for fid in fixture_ids:
        assert fid in declared, (
            f"the sample report scores fixture '{fid}', which the Quickstart "
            f"config never declares (it has {sorted(declared)})")
    assert "marketing-manager__pm" not in doc, (
        "the README abbreviates a fixture id the config declares in full")


def test_the_readme_validate_error_is_the_real_message(tmp_path, monkeypatch):
    """The README showed an error format the tool never emits."""
    import yaml as yamlmod

    from click.testing import CliRunner

    from fieldtest.cli import main

    config = yamlmod.safe_load(_readme_quickstart_config())
    del config["use_cases"][0]["evals"][0]["pass_criteria"]
    evals = tmp_path / "evals"
    (evals / "fixtures").mkdir(parents=True)
    (evals / "config.yaml").write_text(yamlmod.safe_dump(config))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(main, ["validate"], catch_exceptions=False)
    assert result.exit_code != 0
    message = result.output.strip().splitlines()[0]
    assert "pass_criteria" in message, f"validate's message changed: {message}"

    doc = _readme()
    assert message in doc, (
        f"the README's validate 'On error:' sample is not what the tool "
        f"prints; real message: {message!r}")
    assert "missing required field: pass_criteria" not in doc, (
        "the README shows a validate error format the tool never emits")


def test_the_readme_data_json_judge_sample_has_no_phantom_keys(tmp_path, monkeypatch):
    """The sample showed `"endpoints": {}` — the writer only adds that key
    when an endpoint-bearing provider is in play, never as an empty dict."""
    import re

    from pathlib import Path

    from fieldtest.config import parse_and_validate
    from fieldtest.results.provenance import build_judge_block

    # The sample documents a run with an LLM judge, so it must be compared
    # against a judged project. _keyless_scored_project is regex-only, and a
    # rules-only run deliberately records no provider/model at all — comparing
    # against it would call every judge key phantom. writer.py embeds
    # build_judge_block(config) verbatim, so this is what such a run writes.
    real_judge = build_judge_block(parse_and_validate(
        Path(__file__).resolve().parent.parent
        / "fieldtest" / "datasets" / "expense-report" / "reference-evals.yaml"))

    doc = _readme()
    m = re.search(r"### `data\.json` summary schema.*?```json\n(\{.*?\})\n```", doc, re.S)
    assert m, "the README no longer shows the data.json schema sample"
    sample = json.loads(m.group(1))
    phantom = set(sample["judge"]) - set(real_judge)
    assert not phantom, (
        f"the schema sample's judge block shows keys a default run never "
        f"writes: {sorted(phantom)} (real keys: {sorted(real_judge)})")

    # The same invariant one level up, which was checked only on the judge
    # block: `config` became a top-level key of every -data.json and the schema
    # sample went on not mentioning it. The sample may omit keys (it is a
    # summary; `rows` is deliberately absent) but must not invent them.
    runner, main = _keyless_scored_project(tmp_path, monkeypatch)
    assert runner.invoke(main, ["score"], catch_exceptions=False).exit_code == 0
    real_top = set(json.loads(
        next((tmp_path / "evals" / "results").glob("*-data.json")).read_text()))
    phantom_top = set(sample) - real_top
    assert not phantom_top, (
        f"the schema sample shows top-level keys a run never writes: "
        f"{sorted(phantom_top)}")
    assert "config" in sample, (
        "every run records `config`; the published schema does not show it")


def test_the_site_history_card_promises_what_history_prints(tmp_path, monkeypatch):
    """The site said history lists runs 'with their judge fingerprint' — the
    JUDGE column is the model name; no fingerprint appears in the output."""
    runner, main = _keyless_scored_project(tmp_path, monkeypatch)
    assert runner.invoke(main, ["score"], catch_exceptions=False).exit_code == 0
    result = runner.invoke(main, ["history"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    if "fingerprint" in result.output.lower():
        raise AssertionError(
            "history now prints the fingerprint — the site may say so again, "
            "and this test should be updated")
    site = _site()
    for claim in ("with their judge fingerprint", "with judge fingerprint"):
        assert claim not in site, (
            f"the site says history lists runs {claim!r}; the output carries "
            f"the judge model only")


def test_no_code_path_looks_up_a_fixture_flat():
    """
    `fieldtest init` scaffolds fixtures/golden/ and fixtures/variations/, so a
    lookup of `fixtures/<id>.yaml` cannot find what the scaffold tells you to
    write. That lookup lived in four places. The runner and validate were moved
    to find_fixture_path; calibration_analysis was missed, and calibrate then
    found no human labels and silently dropped its judge-vs-human section.

    Static, because the failure is silent: nothing raises, a table just stops
    appearing.
    """
    import re

    import fieldtest

    pkg = Path(fieldtest.__file__).resolve().parent
    offenders = []
    for path in sorted(pkg.rglob("*.py")):
        if "__pycache__" in str(path) or path.name == "fixtures.py":
            continue
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r'/\s*f"\{(fid|fixture_id)\}\.yaml"', line):
                offenders.append(f"{path.relative_to(pkg)}:{i}  {line.strip()}")

    assert not offenders, (
        "these join a fixture id flat instead of using find_fixture_path:\n  "
        + "\n  ".join(offenders))


def test_calibrate_finds_human_labels_in_a_scaffolded_layout(tmp_path):
    """The behaviour behind the static check, end to end."""
    from fieldtest.config import parse_and_validate
    from fieldtest.results.calibration_analysis import collect_human_labels

    evals = tmp_path / "evals"
    (evals / "fixtures" / "golden").mkdir(parents=True)
    (evals / "fixtures" / "golden" / "g1.yaml").write_text(
        "id: g1\ndescription: d\ninputs:\n  q: hi\n"
        "labels:\n  is_polite:\n    1: pass\n    2: fail\n")
    (evals / "config.yaml").write_text("""schema_version: 1
system:
  name: s
  domain: d
use_cases:
  - id: uc1
    description: d
    evals:
      - id: is_polite
        tag: good
        type: llm
        description: d
        pass_criteria: polite
        fail_criteria: rude
    fixtures:
      directory: fixtures/
      runs: 2
      sets:
        full: [g1]
""")
    config = parse_and_validate(evals / "config.yaml")
    labels = collect_human_labels(config, evals, "full")
    assert labels, "calibrate found no labels for a fixture in fixtures/golden/"
    assert labels[("uc1", "is_polite")] == {("g1", 1): "pass", ("g1", 2): "fail"}


# ---------------------------------------------------------------------------
# The HTML delta table (round five)
# ---------------------------------------------------------------------------

def _delta_html(delta: dict) -> str:
    import tempfile

    from fieldtest.config import Config
    from fieldtest.results.html import write_html

    config = Config.model_validate({
        "schema_version": 1, "system": {"name": "s", "domain": "d"},
        "use_cases": [{"id": "uc1", "description": "d", "evals": [
            {"id": "binary_eval", "tag": "right", "type": "llm", "description": "d",
             "pass_criteria": "a", "fail_criteria": "b"},
            {"id": "scored_eval", "tag": "good", "type": "llm", "description": "d",
             "binary": False, "scale": [1, 5], "anchors": {1: "x", 5: "y"}},
        ], "fixtures": {"directory": "fixtures/", "sets": {"full": ["f"]}}}],
    })
    out = Path(tempfile.mkdtemp()) / "r.html"
    write_html({
        "run_id": "r", "set": "full", "fixture_count": 1, "runs": 1, "judge_runs": 1,
        "rows": [], "summary": {}, "partial": False, "partial_details": [],
        "judge": {"provider": "a", "model": "m", "fingerprint": "ff"},
        "delta": delta,
    }, config, out)
    return out.read_text()


def test_the_html_delta_paints_a_regression_red_not_green():
    """
    `delta` is a change in FAILURE rate, so positive is worse. The markdown
    negates it to speak in pass rates; this table did not, and coloured every
    regression green and every improvement red.
    """
    import re

    html = _delta_html({
        "baseline_run_id": "prev", "unchanged": [], "decreased": [],
        "increased": [{"eval_id": "binary_eval", "previous": 0.10,
                       "current": 0.40, "delta": 0.30}],
    })
    row = re.search(r"<tr><td>binary_eval</td><td class=\"(delta-[a-z]+)\">([^<]+)</td>", html)
    assert row, html
    assert row.group(1) == "delta-down", (
        f"a failure rate rising 10% → 40% is a regression; it is painted "
        f"{row.group(1)}")
    assert row.group(2).startswith("-"), (
        f"the change should read as a pass-rate drop, got {row.group(2)!r}")


def test_the_html_delta_does_not_call_a_mean_score_a_percentage():
    """A 4.75 → 3.50 mean is a 1.25-point drop; it rendered as -125%."""
    import re

    html = _delta_html({
        "baseline_run_id": "prev", "unchanged": [], "increased": [],
        "decreased": [{"eval_id": "scored_eval", "previous": 4.75,
                       "current": 3.50, "delta": -1.25}],
    })
    row = re.search(
        r"<tr><td>scored_eval</td><td class=\"delta-[a-z]+\">([^<]+)</td><td>([^<]+)</td><td>([^<]+)</td>",
        html)
    assert row, html
    assert "%" not in row.group(1), f"a mean-score delta is not a percentage: {row.group(1)!r}"
    assert row.group(1) == "-1.25", row.group(1)
    assert row.group(2) == "4.75" and row.group(3) == "3.5", (
        f"the before/after should be the means themselves: {row.group(2)} → {row.group(3)}")


def test_the_html_delta_agrees_with_the_markdown_on_direction():
    """Two artifacts of one run must not disagree about which way is better."""
    import re

    from fieldtest.config import Config
    from fieldtest.results.report import format_report

    delta = {"baseline_run_id": "prev", "unchanged": [], "decreased": [],
             "increased": [{"eval_id": "binary_eval", "previous": 0.10,
                            "current": 0.40, "delta": 0.30}]}
    html = _delta_html(delta)
    html_change = re.search(
        r"<tr><td>binary_eval</td><td class=\"delta-[a-z]+\">([^<]+)</td>", html).group(1)

    config = Config.model_validate({
        "schema_version": 1, "system": {"name": "s", "domain": "d"},
        "use_cases": [{"id": "uc1", "description": "d", "evals": [
            {"id": "binary_eval", "tag": "right", "type": "llm", "description": "d",
             "pass_criteria": "a", "fail_criteria": "b"}],
            "fixtures": {"directory": "fixtures/", "sets": {"full": ["f"]}}}],
    })
    from fieldtest.config import ResultRow
    rows = [ResultRow(use_case="uc1", eval_id="binary_eval", tag="right", type="llm",
                      fixture_id="f", run=1, passed=False, detail="")]
    from fieldtest.results.aggregator import build_summary
    md = format_report(rows, build_summary(rows, config), delta, config, "r", "full")
    md_change = re.search(r"\| binary_eval \|.*?\| (-?[\d.]+%) \|", md)

    assert md_change, md
    assert html_change.lstrip("+") == md_change.group(1).lstrip("+"), (
        f"HTML says {html_change}, markdown says {md_change.group(1)}")


# ---------------------------------------------------------------------------
# Round 6 — the docs area. Seven claims the code contradicted; each test pins
# the doc to the behaviour it describes, derived by running the behaviour.
# ---------------------------------------------------------------------------

def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _cli_text(result) -> str:
    """stdout plus stderr, across click versions that do or don't merge them."""
    try:
        err = result.stderr
    except (ValueError, AttributeError):
        err = ""
    return result.output + err


def test_validate_refuses_the_run_counts_score_refuses(tmp_path):
    """
    `judge_runs: 0` and `runs: 0` are errors per the CHANGELOG, but the check
    lived only in score() — validate printed "✓ config valid" on a config score
    immediately refused, after the user had already paid for generation.
    """
    import shutil

    import yaml
    from click.testing import CliRunner

    from fieldtest.cli import main

    for field in ("runs", "judge_runs"):
        dest = tmp_path / field / "evals"
        shutil.copytree(_dataset_dir("expense-report"), dest,
                        ignore=shutil.ignore_patterns("results", "__pycache__"))
        config_path = dest / "config.yaml"
        config = yaml.safe_load(config_path.read_text())
        config["use_cases"][0]["fixtures"][field] = 0
        config_path.write_text(yaml.dump(config))

        result = CliRunner().invoke(
            main, ["validate", "--config", str(config_path)],
            catch_exceptions=False,
        )
        assert result.exit_code == 1, (
            f"validate blessed {field}: 0, which score refuses")
        text = _cli_text(result)
        assert f"fixtures.{field}: must be at least 1, got 0" in text, text
        assert "✓ config valid" not in text


def test_the_reference_evals_comments_use_paths_that_resolve_from_the_project_root(
        tmp_path, monkeypatch):
    """
    The comment block in the shipped reference-evals.yaml said
    `--config reference-evals.yaml`, which fails with "Config not found" from
    the project root — the directory every command in the walkthrough runs
    from. Asserted by scaffolding the dataset and resolving each path.
    """
    import re

    from click.testing import CliRunner

    from fieldtest.cli import main

    for name in DATASETS:
        root = tmp_path / name
        root.mkdir()
        monkeypatch.chdir(root)
        result = CliRunner().invoke(main, ["dataset", "use", name],
                                    catch_exceptions=False)
        assert result.exit_code == 0, _cli_text(result)

        text = (root / "evals" / "reference-evals.yaml").read_text()
        paths = re.findall(r"--config\s+(\S+)", text)
        assert paths, f"{name}: no --config commands in the comment block"
        for p in paths:
            assert (root / p).is_file(), (
                f"{name}: the file's own instructions say --config {p}, "
                f"which does not resolve from the project root")


def test_the_changelog_scopes_the_lowest_resolution_claim_to_what_installs():
    """
    "Dependency floors are now installable on every supported Python (3.10 to
    3.14)" was false: `uv --resolution lowest` on 3.13/3.14 resolves anthropic
    0.40.0 → jiter 0.4.0, whose sdist cannot build there (pyo3 0.21 caps at
    3.12). Only fieldtest's own direct floors install everywhere.
    """
    changelog = (_repo_root() / "CHANGELOG.md").read_text()
    assert "Dependency floors are now installable on every supported" not in changelog, (
        "the CHANGELOG repeats the blanket claim that fully-transitive lowest "
        "resolution disproves on 3.13/3.14")
    para = changelog.split("**Packaging and typing.**")[1].split("\n\n")[0]
    assert "jiter" in para and "3.13" in para, (
        "the floors paragraph no longer says which resolution still fails, "
        "so the next edit can quietly restore the blanket claim")


def test_the_bundled_demo_reports_show_judge_vs_labels_where_fixtures_carry_labels():
    """
    The email demo ships fixtures with human labels, but the 2026-08-27 regen
    called build_summary without labels= — so the first report a keyless user
    opens was missing the Judge vs your labels table the release notes
    headline.
    """
    import fieldtest
    from fieldtest.config import extract_labels, load_fixture

    demos_with_labels = 0
    for demo_dir in sorted((Path(fieldtest.__file__).parent / "demo").iterdir()):
        if not (demo_dir / "config.yaml").is_file():
            continue
        labels = {}
        for f in sorted((demo_dir / "fixtures").rglob("*.yaml")):
            labels.update(extract_labels(load_fixture(f, demo_dir)))
        if not labels:
            continue
        demos_with_labels += 1

        results = demo_dir / "results"
        md   = (results / "demo-offline-report.md").read_text()
        html = (results / "demo-offline-report.html").read_text()
        data = json.loads((results / "demo-offline-data.json").read_text())
        assert "Judge vs Human Labels" in md, (
            f"{demo_dir.name}: fixtures carry labels; the shipped markdown "
            f"report has no Judge vs Human Labels section")
        assert "Judge vs your labels" in html, demo_dir.name
        labeled = [
            stats for tags in data["summary"].values()
            for evals in tags.values() if isinstance(evals, dict)
            for stats in evals.values()
            if isinstance(stats, dict) and "labeled_runs" in stats
        ]
        assert labeled, (
            f"{demo_dir.name}: shipped summary carries no labeled_runs")

    assert demos_with_labels >= 1, (
        "no bundled demo carries labels — the table can no longer be "
        "demonstrated offline")


def test_the_docs_count_of_no_key_catchable_faults_matches_the_scaffold(monkeypatch):
    """
    "Two of those are catchable with no API call" sat two paragraphs under a
    fault table listing three deterministic catches — and the scaffold's own
    keyless first run flags three faulty outputs. Count derived by running it.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    config_path = _dataset_dir("expense-report") / "config.yaml"
    config = parse_and_validate(config_path)
    _, rows = score(config=config, config_path=config_path, set_name="full",
                    write_artifacts=False)
    caught = {(r.fixture_id, r.run) for r in rows if r.passed is False}

    spelled = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six"}
    right = spelled[len(caught)]

    dataset_readme = (_dataset_dir("expense-report") / "README.md").read_text()
    changelog      = (_repo_root() / "CHANGELOG.md").read_text()
    readme         = (_repo_root() / "README.md").read_text()
    flat_readme    = " ".join(readme.split())

    assert f"{right} of those are catchable with no API call" in dataset_readme
    assert f"{right} of those are catchable with no" in changelog
    assert f"{right} are catchable with no API call" in flat_readme
    for n, word in spelled.items():
        if n == len(caught):
            continue
        for doc, where in ((dataset_readme, "dataset README"),
                           (changelog, "CHANGELOG"),
                           (flat_readme, "README")):
            assert f"{word} of those are catchable" not in doc, (
                f"{where} says {word.lower()}; the keyless run catches "
                f"{len(caught)} faulty outputs")
            assert f"{word} are catchable" not in doc, (
                f"{where} says {word.lower()}; the keyless run catches "
                f"{len(caught)} faulty outputs")


def test_the_kappa_illustration_matches_the_shipped_arithmetic():
    """
    README and CHANGELOG said two always-pass judges "agree 95% of the time"
    on a 5% failure rate. The shipped functions say 100% raw agreement and a
    kappa of exactly zero — 95% is each judge's agreement with ground truth, a
    different quantity.
    """
    from fieldtest.results.calibration import cohens_kappa, raw_agreement

    always_pass = {i: True for i in range(100)}
    assert raw_agreement(always_pass, always_pass) == 1.0
    assert cohens_kappa(always_pass, always_pass) == 0.0

    for name in ("README.md", "CHANGELOG.md", "docs/index.html"):
        text = (_repo_root() / name).read_text()
        idx = text.find("always answer pass")
        assert idx != -1, f"{name}: the kappa illustration is gone entirely"
        while idx != -1:
            window = text[idx:idx + 300]
            assert "95%" not in window, (
                f"{name}: claims always-pass judges agree 95% of the time; "
                f"raw_agreement says 1.0")
            assert "100%" in window, (
                f"{name}: the illustration no longer states the real number")
            idx = text.find("always answer pass", idx + 1)


def test_the_readme_admits_templates_ship_blank_tags(tmp_path):
    """
    "realistic evals already written. Swap in your system prompt and fixtures"
    implied a scaffolded template validates as-is; every template ships
    `tag: ""` on purpose and validate refuses it until the user decides.
    """
    import yaml
    from click.testing import CliRunner

    from fieldtest.cli import main

    a_tag_is_blank = False
    for template in ("email", "rag", "chatbot"):
        CliRunner().invoke(
            main,
            ["init", "--dir", str(tmp_path / template), "--template", template],
            catch_exceptions=False,
        )
        config = yaml.safe_load((tmp_path / template / "config.yaml").read_text())
        for uc in config["use_cases"]:
            for ev in uc["evals"]:
                if not ev.get("tag"):
                    a_tag_is_blank = True

    readme = (_repo_root() / "README.md").read_text()
    idx = readme.find("Templates include all required sections")
    assert idx != -1, "the README template paragraph moved; re-anchor this test"
    paragraph = readme[idx:readme.find("\n\n", idx)]
    if a_tag_is_blank:
        assert "blank" in paragraph, (
            "every template ships blank tags on purpose, and the README "
            "paragraph selling templates never says so")
    else:
        assert "blank" not in paragraph, (
            "templates no longer ship blank tags; the README caveat is stale")


def test_docs_do_not_teach_a_schema_version_the_tool_never_writes():
    """
    The README Quickstart's "complete example" opened with schema_version: 1
    while `fieldtest init`, every template and both bundled datasets write 2.
    Both validate, so nothing broke — a new user just copied a config older
    than anything the tool generates. An inventory test, because the next
    version bump will reintroduce this the same way.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    generated = {
        int(m.group(1))
        for p in list((root / "fieldtest" / "templates").glob("*.yaml"))
             + list((root / "fieldtest" / "datasets").glob("*/config.yaml"))
             + list((root / "fieldtest" / "demo").glob("*/config.yaml"))
        for m in [re.search(r"^schema_version:\s*(\d+)", p.read_text(), re.M)]
        if m
    }
    assert len(generated) == 1, f"bundled configs disagree on a version: {generated}"

    docs = [root / "README.md"] + sorted((root / "docs").glob("*.md"))
    stale = []
    for doc in docs:
        for m in re.finditer(r"^schema_version:\s*(\d+)", doc.read_text(), re.M):
            if int(m.group(1)) not in generated:
                stale.append(f"{doc.name}: schema_version: {m.group(1)}")
    assert not stale, (
        f"docs teach a schema_version the tool never writes "
        f"(it writes {sorted(generated)}): {stale}")


def test_the_bundled_demo_results_record_their_config():
    """
    The new baseline_pre_config caveat fires on any baseline with no `config`
    key. The bundled demo results were written before that key existed, so
    `fieldtest demo --offline` followed by `fieldtest score` — the documented
    first workflow — printed a warning about a file fieldtest itself ships.
    """
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "fieldtest" / "demo"
    files = sorted(root.glob("*/results/*-data.json"))
    assert files, "no bundled demo results found"
    missing = [
        str(f.relative_to(root)) for f in files
        if json.loads(f.read_text()).get("config") is None
    ]
    assert not missing, (
        f"bundled demo results carry no `config`, so fieldtest's own first "
        f"workflow warns about fieldtest's own file: {missing}. "
        f"Re-run scripts/regen_demo_results.py.")


def test_the_changelog_does_not_claim_upgrades_find_no_baseline():
    """
    The 0.3.0 notes said `find_baseline()` will not compare across judge
    fingerprints "so the first post-upgrade run simply finds no baseline". A
    0.2.2 run records no judge at all, so it IS accepted, with the
    baseline_pre_judge caveat — the note promised protection the tool does not
    provide, which is worse than describing none.
    """
    import os
    from pathlib import Path

    import fieldtest
    from fieldtest.results.aggregator import find_baseline_with_reason

    root = Path(fieldtest.__file__).resolve().parent.parent
    text = (root / "CHANGELOG.md").read_text()
    assert "simply finds no baseline" not in text, (
        "the notes still claim an upgrade finds no baseline")

    # And the behaviour the corrected note describes.
    import tempfile
    d = Path(tempfile.mkdtemp())
    p = d / "old-data.json"
    p.write_text(json.dumps({"run_id": "old", "set": "full",
                             "summary": {"uc1": {"right": {"e1": {
                                 "failure_rate": 0.5, "total_runs": 4}}}}}))
    os.utime(p, (1000, 1000))
    path, reason = find_baseline_with_reason(
        d, "cur", "full", judge={"fingerprint": "bfd63a32"})
    assert path is not None and reason is None, (
        "a 0.2.2 baseline, which records no judge, must still be accepted")


def test_the_readme_documents_that_clean_prunes_calibration_runs():
    """
    README's clean section promised "only the five artifacts of each pruned
    run" and listed exactly five files. Shipping calibration pruning without
    amending it turns a kept promise into a broken one — the defect class this
    release spent its audits removing.
    """
    from pathlib import Path

    import fieldtest

    text = (Path(fieldtest.__file__).resolve().parent.parent / "README.md").read_text()
    i = text.index("`--keep` defaults to 20.")
    section = text[i: i + 1200]
    assert "-calibration.json" in section, (
        "the clean section does not mention calibration artifacts")
    assert "my-calibration.json" in section, (
        "the clean section does not state that a file you named yourself is safe")
    assert "own `--keep` pool" in section or "their own" in section, (
        "the clean section does not say calibrations have a separate keep pool")


def test_the_site_advertises_the_shipped_version():
    """
    docs/index.html carried "v0.3.0" in a nav pill, the hero eyebrow and the
    footer, and its pip-install block showed the 0.3.0 wheel, while 0.3.1 was
    the published release. A version badge is the first thing a visitor reads
    and nothing checked it.
    """
    import re
    from pathlib import Path

    import fieldtest

    root = Path(fieldtest.__file__).resolve().parent.parent
    # A regex, not tomllib: tomllib is 3.11+ and this project supports 3.10.
    # This exact import has now broken the 3.10 matrix three times.
    m = re.search(r'^version\s*=\s*"(\d+\.\d+\.\d+)"',
                  (root / "pyproject.toml").read_text(), re.M)
    assert m, "cannot read version from pyproject.toml"
    version = m.group(1)
    site = (root / "docs" / "index.html").read_text()

    stale = sorted(set(re.findall(r"v(\d+\.\d+\.\d+)", site)) - {version})
    assert not stale, (
        f"the site advertises version(s) {stale} while pyproject ships {version}")

    wheels = sorted(set(re.findall(r"fieldtest-(\d+\.\d+\.\d+)-py3", site)))
    assert wheels in ([], [version]), (
        f"the site's install block shows wheel(s) {wheels}, not {version}")


def test_the_site_pins_no_exact_llm_derived_figure():
    """
    Two figures on the site were exact means produced by an LLM judge, and both
    went stale: the repeatability system spread read 1.633, 1.7321 and 1.8028
    across three days on unchanged outputs, and the scored-eval mean was
    published as 3.1111/5 where a real run gives 4.0/5.

    Deterministic figures are fine to publish — pass rates over rule evals,
    floor-hit counts, agreement against human labels. A judged mean is not: it
    moves between sessions, so pinning one dates the page.
    """
    import re
    from pathlib import Path

    import fieldtest

    site = (Path(fieldtest.__file__).resolve().parent.parent
            / "docs" / "index.html").read_text()

    # `N.NNNN/5` and `N.NNNN` beside "system spread" are the two shapes that bit.
    scored_means = re.findall(r"\b\d+\.\d{3,}\s*/\s*5\b", site)
    assert not scored_means, (
        f"the site pins an exact judged mean, which drifts between sessions: "
        f"{scored_means}")

    spreads = re.findall(r"system spread\s*<?/?[a-z]*>?\s*(\d+\.\d{3,})", site)
    assert not spreads, (
        f"the site pins an exact system spread, which drifts between sessions: "
        f"{spreads}")


def test_a_judge_that_dropped_temperature_is_not_a_baseline_for_one_that_kept_it(
        tmp_path, monkeypatch):
    """
    The judge block recorded the temperature asked for, so an unpinned run and a
    pinned one shared a fingerprint and were compared as one instrument.
    """
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    class Unpinned(RecordingAdapter):
        def call(self, *args, **kwargs):
            return {**super().call(*args, **kwargs), "unsupported": ["temperature"]}

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3)
    results = config_path.parent / "results"

    def run(adapter):
        with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
            run_id, _ = score(config=parse_and_validate(config_path), config_path=config_path)
        return run_id, json.loads((results / f"{run_id}-data.json").read_text())

    unpinned_id, unpinned = run(Unpinned())
    assert unpinned["judge"]["unsupported"] == ["temperature (anthropic)"]
    html = (results / f"{unpinned_id}-report.html").read_text()
    assert "ignored by provider: temperature (anthropic)" in html

    pinned_id, pinned = run(RecordingAdapter())
    assert "unsupported" not in pinned["judge"]
    assert pinned["judge"]["fingerprint"] != unpinned["judge"]["fingerprint"]
    assert pinned["delta"]["baseline_run_id"] is None
    assert ("ignored by provider: temperature (anthropic) → none recorded"
            in pinned["delta"]["no_baseline_reason"])

    # Two runs under the same conditions still compare.
    _, again = run(RecordingAdapter())
    assert again["delta"]["baseline_run_id"] == pinned_id


def test_a_judge_that_dropped_nothing_keeps_its_fingerprint():
    """Upgrading must not discard the history of a judge that was pinned all along."""
    from fieldtest.results.provenance import judge_fingerprint

    block = {"provider": "anthropic", "model": "claude-haiku-4-5",
             "temperature": 0.0, "seed": None, "overrides": {}, "blinded_evals": []}
    assert judge_fingerprint(block) == "4f10569a"


# ---------------------------------------------------------------------------
# What the provider did, as opposed to what was asked for (spec 17)
# ---------------------------------------------------------------------------

def _score_on(endpoint, config_path, **kwargs):
    """Score a project against a local endpoint and return (run id, data)."""
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    text = config_path.read_text().split("providers:\n")[0]
    config_path.write_text(
        text + f"providers:\n  openai_compatible:\n    base_url: {endpoint.base_url}\n")
    run_id, _ = score(config=parse_and_validate(config_path),
                      config_path=config_path, **kwargs)
    path = config_path.parent / "results" / f"{run_id}-data.json"
    return run_id, json.loads(path.read_text())


LOCAL_JUDGE = "  provider: openai_compatible\n  model: local-7b\n"


class _Answering(RecordingAdapter):
    """Reports a serving model and dropped parameters, by requested model."""

    def __init__(self, served=None, drops=None):
        super().__init__()
        self.served, self.drops = served or {}, drops or {}

    def call(self, model, *args, **kwargs):
        reply = super().call(model, *args, **kwargs)
        if model in self.served:
            reply["served_model"] = self.served[model]
        if model in self.drops:
            reply["unsupported"] = list(self.drops[model])
        return reply


def _score_with(adapter, config_path):
    from fieldtest.config import parse_and_validate
    from fieldtest.runner import score

    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        run_id, _ = score(config=parse_and_validate(config_path), config_path=config_path)
    results = config_path.parent / "results"
    return run_id, json.loads((results / f"{run_id}-data.json").read_text())


def test_a_provider_that_swaps_the_model_ends_the_baseline_chain(tmp_path):
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2)
    asked, results = "claude-haiku-4-5", config_path.parent / "results"

    first_id, first = _score_with(_Answering({asked: "model-a"}), config_path)
    assert first["judge"]["served"] == {f"anthropic/{asked}": ["model-a"]}
    assert "answered as: model-a" in (results / f"{first_id}-report.md").read_text()
    assert "answered as model-a" in (results / f"{first_id}-report.html").read_text()

    second_id, second = _score_with(_Answering({asked: "model-b"}), config_path)
    assert second["judge"]["fingerprint"] == first["judge"]["fingerprint"]
    assert second["delta"]["baseline_run_id"] is None
    reason = second["delta"]["no_baseline_reason"]
    assert "with model-a then, model-b now" in reason, reason

    _, third = _score_with(_Answering({asked: "model-b"}), config_path)
    assert third["delta"]["baseline_run_id"] == second_id


def test_upgrading_does_not_cost_a_baseline_that_never_recorded_the_model(tmp_path):
    """Every run before 0.4.0. Unknown is not evidence of a change."""
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2)
    first_id, first = _score_with(_Answering(), config_path)
    assert "served" not in first["judge"]

    _, second = _score_with(_Answering({"claude-haiku-4-5": "model-a"}), config_path)
    assert second["delta"]["baseline_run_id"] == first_id


def test_a_swap_does_not_fall_back_to_a_run_that_never_recorded_the_model(tmp_path):
    """
    Found by upgrading a real project: old run, new run, then the swap. The new
    run was rejected, and the old one behind it accepted, so the swapped judge
    was compared with the one it replaced and nothing said so.
    """
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2)
    asked = "claude-haiku-4-5"
    _score_with(_Answering(), config_path)                       # before 0.4.0
    kept_id, _ = _score_with(_Answering({asked: "model-a"}), config_path)
    _, swapped = _score_with(_Answering({asked: "model-b"}), config_path)
    assert swapped["delta"]["baseline_run_id"] is None
    assert "model-a then, model-b now" in swapped["delta"]["no_baseline_reason"]

    # Swapped back: the run that is known to match is still found.
    _, back = _score_with(_Answering({asked: "model-a"}), config_path)
    assert back["delta"]["baseline_run_id"] == kept_id


@needs_openai_pkg
def test_the_answering_model_is_read_from_a_real_sdk_reply(tmp_path):
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=1,
                           defaults_extra=LOCAL_JUDGE)
    with _FakeEndpoint(served="local-7b-v2") as endpoint:
        _, data = _score_on(endpoint, config_path)
    assert data["judge"]["served"] == {"openai_compatible/local-7b": ["local-7b-v2"]}


def test_two_models_answering_one_run_is_a_warning(tmp_path):
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2)

    class Rolling(RecordingAdapter):
        def call(self, *args, **kwargs):
            reply = super().call(*args, **kwargs)
            return {**reply, "served_model": f"model-{len(self.calls)}"}

    run_id, _ = _score_with(Rolling(), config_path)
    report = (config_path.parent / "results" / f"{run_id}-report.md").read_text()
    assert "more than one model" in report and "model-1, model-2" in report


@needs_openai_pkg
def test_require_pinned_stops_the_run_on_the_first_refusal(tmp_path):
    """Against a real 400. It must not write results, or pay for the other calls."""
    from fieldtest.errors import JudgeNotPinnedError

    config_path = _project(
        tmp_path, evals_yaml=LLM_EVAL, runs=30,
        defaults_extra=LOCAL_JUDGE + "  judge_require_pinned: true\n")
    with _FakeEndpoint(reject="temperature") as endpoint:
        with pytest.raises(JudgeNotPinnedError, match="does not accept temperature"):
            _score_on(endpoint, config_path, concurrency=1)
        # Two requests per call: refused, then retried without it.
        assert len(endpoint.requests) <= 6, len(endpoint.requests)
    assert not list((config_path.parent / "results").iterdir())


@needs_openai_pkg
def test_require_pinned_does_not_stop_a_judge_that_accepts_everything(tmp_path):
    config_path = _project(
        tmp_path, evals_yaml=LLM_EVAL, runs=2,
        defaults_extra=LOCAL_JUDGE + "  judge_require_pinned: true\n")
    with _FakeEndpoint() as endpoint:
        _, data = _score_on(endpoint, config_path)
    assert "unsupported" not in data["judge"]


def test_require_pinned_exits_1_with_no_traceback(tmp_path):
    from click.testing import CliRunner

    from fieldtest.cli import main

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2,
                           defaults_extra="  judge_require_pinned: true\n")
    adapter = _Answering(drops={"claude-haiku-4-5": ["temperature"]})
    with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
        result = CliRunner().invoke(main, ["score", "--config", str(config_path)])
    assert result.exit_code == 1
    assert "judge_require_pinned" in result.output
    assert "Traceback" not in result.output and "file a bug" not in result.output


def test_require_pinned_rejects_a_judge_configured_to_sample():
    from fieldtest.config import Defaults

    with pytest.raises(ValueError, match="samples freely"):
        Defaults(judge_require_pinned=True, judge_temperature=0.7)
    Defaults(judge_require_pinned=True, judge_temperature=0.7, judge_seed=1)
    with pytest.raises(ValueError, match="at least 1"):
        Defaults(judge_max_tokens=0)


@needs_openai_pkg
def test_the_token_cap_reaches_the_provider_and_the_judge_block(tmp_path):
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=1,
                           defaults_extra=LOCAL_JUDGE)
    with _FakeEndpoint() as endpoint:
        _, before = _score_on(endpoint, config_path)
        config_path.write_text(config_path.read_text().replace(
            "  model: local-7b\n", "  model: local-7b\n  judge_max_tokens: 8192\n"))
        _, after = _score_on(endpoint, config_path)
        sent = [r["max_tokens"] for r in endpoint.requests]
    assert sent == [2048, 8192]
    assert "max_tokens" not in before["judge"], "the default must not move a fingerprint"
    assert after["judge"]["max_tokens"] == 8192
    assert "max_tokens: 2048 → 8192" in after["delta"]["no_baseline_reason"]


def test_an_eval_that_changes_type_is_not_compared(tmp_path):
    """
    The deferred item from 0.3.0. is_helpful keeps its id and goes from a judge
    to a rule; is_kind stays a judge and must still be compared.
    """
    from click.testing import CliRunner

    from fieldtest.cli import main

    kind = LLM_EVAL.replace("is_helpful", "is_kind")
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL + kind, runs=2)
    results = config_path.parent / "results"
    first_id, _ = _score_with(RecordingAdapter(verdicts=[False] * 4), config_path)

    config_path.write_text(config_path.read_text().replace(
        LLM_EVAL, RULE_EVAL.replace("has_hello", "is_helpful").replace("good", "right")))
    (config_path.parent / "rules.py").write_text(
        "from fieldtest import rule\n"
        "@rule('is_helpful')\n"
        "def check(output, inputs):\n"
        "    return {'passed': True, 'detail': 'ok'}\n")
    second_id, second = _score_with(RecordingAdapter(), config_path)

    delta = second["delta"]
    assert delta["baseline_run_id"] == first_id
    assert [(c["eval_id"], c["previous"], c["current"]) for c in delta["type_changed"]] \
        == [("is_helpful", "llm", "rule")]
    moved = {e["eval_id"] for e in delta["increased"] + delta["decreased"]}
    assert moved == {"is_kind"}, "only the eval that kept its instrument is compared"

    for suffix in ("-report.md", "-report.html"):
        text = (results / f"{second_id}{suffix}").read_text()
        assert "eval type changed: is_helpful (llm → rule)" in text, suffix

    diff = ["diff", second_id, "--config", str(config_path)]
    for args in (diff, diff + ["--baseline", first_id]):
        out = CliRunner().invoke(main, args).output
        assert "eval type changed: is_helpful (llm → rule)" in out, out

    # A delta stored before 0.4.0 has no such key and was computed across the change.
    path = results / f"{second_id}-data.json"
    stored = json.loads(path.read_text())
    del stored["delta"]["type_changed"]
    path.write_text(json.dumps(stored))
    out = CliRunner().invoke(main, diff).output
    assert "Pass --baseline" in out and "is_helpful (llm → rule)" in out, out


def test_a_baseline_with_no_recorded_types_is_still_compared(tmp_path):
    """
    The first attempt at the check above marked every eval of every older
    baseline as changed, and was reverted for it.
    """
    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=2)
    first_id, _ = _score_with(RecordingAdapter(verdicts=[False, False]), config_path)
    path = config_path.parent / "results" / f"{first_id}-data.json"
    old = json.loads(path.read_text())
    for row in old["rows"]:
        del row["type"]
    path.write_text(json.dumps(old))

    _, second = _score_with(RecordingAdapter(), config_path)
    assert second["delta"]["type_changed"] == []
    assert [e["eval_id"] for e in second["delta"]["decreased"]] == ["is_helpful"]


def test_calibrate_names_what_each_panel_judge_dropped(tmp_path):
    """
    Panel judges run in parallel and shared one global record, so none could be
    told apart. Repeated because the defect was a race.
    """
    from fieldtest.calibrate import format_calibration, run_calibration
    from fieldtest.config import parse_and_validate

    config_path = _project(tmp_path, evals_yaml=LLM_EVAL, runs=3,
                           defaults_extra="  judge_require_pinned: true\n")
    config_path.write_text(config_path.read_text() + (
        "calibration:\n  panel:\n"
        "    - { provider: anthropic, model: pinned }\n"
        "    - { provider: anthropic, model: loose }\n"))
    config = parse_and_validate(config_path)
    adapter = _Answering({"pinned": "pinned-v1"}, drops={"loose": ["temperature"]})

    for _ in range(10):
        with patch("fieldtest.judges.llm.get_provider_adapter", return_value=adapter):
            _, data = run_calibration(config, config_path)
        by_model = {m["model"]: m for m in data["panel"]}
        assert by_model["pinned"]["unsupported"] == []
        assert by_model["loose"]["unsupported"] == ["temperature (anthropic)"]
        assert by_model["pinned"]["served"] == ["pinned-v1"]

    report = format_calibration(data)
    assert "anthropic/loose is not pinned" in report
    assert "anthropic/pinned answered as: pinned-v1" in report
