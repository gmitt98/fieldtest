"""
fieldtest/providers/anthropic.py

AnthropicAdapter — v1 judge LLM provider.
Reads ANTHROPIC_API_KEY from env.
"""
from __future__ import annotations

import json
import os

from fieldtest.providers.base import (
    JudgeGenerationConfig,
    ProviderAdapter,
    RetryPolicy,
    _parse_last_json_object,
    call_dropping_unsupported,
    make_is_retryable,
    with_retry,
)


# Sampling parameters anthropic 1.x removed from its typed signature. The API
# still honours them, so they travel in extra_body rather than being dropped.
RELOCATE_TO_EXTRA_BODY = {
    "temperature": "extra_body",
    "top_p":       "extra_body",
    "top_k":       "extra_body",
}


# Sent on every request rather than left to the SDK. Each SDK major sends the API
# version current at its release, so the installed SDK was choosing part of the
# instrument: anthropic 2.x sends 2026-10-21, which answers 400 to temperature on
# every model, and the default judge ran unpinned wherever 2.x was installed.
# 2023-06-01 still honours temperature on the models that accept one.
API_VERSION = "2023-06-01"


class AnthropicAdapter(ProviderAdapter):
    def call(
        self,
        model: str,
        prompt: str,
        gen: JudgeGenerationConfig,
        retry: RetryPolicy,
    ) -> dict:
        """
        Call Anthropic API with prompt. Returns parsed JSON dict.
        Returns {"error": str} on any failure — never raises.
        Anthropic has no seed parameter; a requested seed is dropped and
        reported in "unsupported".

        Retries rate limits, server errors, and HTTP 529. The SDK does not
        auto-retry 529s (unlike 429s), so without this a burst of API load turns
        into judge errors that silently drop out of the pass-rate denominator.
        """
        unsupported = ["seed"] if gen.seed is not None else []

        try:
            import anthropic as _anthropic
        except ImportError as e:
            return {"error": f"anthropic package not installed: {e}"}

        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            return {"error": "ANTHROPIC_API_KEY not set in environment"}

        try:
            client = _anthropic.Anthropic(api_key=api_key)
        except Exception as e:
            return {"error": str(e)}

        # Sampling parameters were removed on the newest models (Sonnet 5, Opus 5,
        # Fable 5, Opus 4.7/4.8): sending temperature returns 400. Spec 02 §2.5
        # already says the right thing to do — drop what the provider does not
        # support, complete the run, and name it once — so this joins seed rather
        # than failing every call.
        #
        # Separately, anthropic 1.x dropped `temperature` from messages.create()
        # altogether while the API kept accepting it. A fresh `pip install
        # fieldtest` gets that SDK, so every default judge ran unpinned until
        # RELOCATE_TO_EXTRA_BODY moved the value past the typed signature. The
        # two cases must not be conflated: the client refusing to send it says
        # nothing about whether the model would have taken it.
        kwargs = {
            "model": model,
            "max_tokens": gen.max_tokens,
            "temperature": gen.temperature,
            "messages": [{"role": "user", "content": prompt}],
            "extra_headers": {"anthropic-version": API_VERSION},
        }

        def _once() -> dict:
            message = call_dropping_unsupported(
                lambda k: client.messages.create(**k), kwargs, unsupported,
                relocate=RELOCATE_TO_EXTRA_BODY,
            )
            # Not content[0]: a model that thinks by default puts a thinking
            # block first, and that block has no text attribute.
            content = "\n".join(
                block.text for block in message.content
                if isinstance(getattr(block, "text", None), str)
            ).strip()
            if not content:
                # Thinking counts against max_tokens, so it can use the whole
                # budget before the verdict is written.
                return {
                    "error": (
                        f"Judge returned no text (stop_reason: "
                        f"{message.stop_reason}, max_tokens: {gen.max_tokens})"
                    )
                }
            try:
                parsed = _parse_last_json_object(content)
            except json.JSONDecodeError as e:
                # A malformed verdict is an answer, not a transient failure.
                return {"error": f"Judge returned non-JSON response: {e}"}
            if unsupported:
                parsed["unsupported"] = unsupported
            return parsed

        return with_retry(
            _once,
            retry,
            make_is_retryable((
                _anthropic,
                ("APIConnectionError", "APITimeoutError", "InternalServerError", "RateLimitError"),
            )),
        )
