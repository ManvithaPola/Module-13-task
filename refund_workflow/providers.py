"""Provider abstraction: request/response types, error taxonomy, and the OpenAI-compatible provider.

The OpenAI-compatible provider is implemented with the standard library only and has NOT been
exercised against a live endpoint in this repository (no credentials were available). The mock
provider (refund_workflow/mock_provider.py) is what the tests and the bundled evaluation use.
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from .config import ConfigError, Policy


class ProviderError(Exception):
    """Base class. `latency_ms` is the time the failed call consumed."""

    def __init__(self, kind: str, message: str = "", status: Optional[int] = None,
                 retry_after_s: Optional[float] = None, latency_ms: float = 0.0):
        super().__init__(f"{kind}: {message}" if message else kind)
        self.kind = kind
        self.status = status
        self.retry_after_s = retry_after_s
        self.latency_ms = latency_ms


class TransientError(ProviderError):
    """Timeouts, HTTP 429, HTTP 5xx: safe to retry with bounded backoff."""


class PermanentError(ProviderError):
    """Other 4xx (bad request, auth, unsupported input): retrying cannot help."""


@dataclass
class ModelRequest:
    task: str  # classify | extract | decide | single_shot
    model: str  # logical model id from the policy
    system: str
    user: str
    payload: dict[str, Any]
    case_id: str
    attempt: int = 1
    feedback: Optional[str] = None
    timeout_s: float = 20.0
    has_image: bool = False


@dataclass
class ModelResponse:
    text: str
    tokens_in: int
    tokens_out: int
    latency_ms: float
    model: str
    reasoning_tokens: int = 0
    usage_estimated: bool = False


class Provider(Protocol):
    name: str
    virtual: bool  # True => latency is simulated and must be added to the clock

    def complete(self, req: ModelRequest) -> ModelResponse: ...


@dataclass
class OpenAICompatProvider:
    """Chat-completions client for any OpenAI-compatible endpoint (JSON mode)."""

    policy: Policy
    api_key: str = field(default_factory=lambda: os.environ.get("OPENAI_API_KEY", ""))
    base_url: str = field(default_factory=lambda: os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    name: str = "openai"
    virtual: bool = False

    def complete(self, req: ModelRequest) -> ModelResponse:
        spec = self.policy.models[req.model]
        if req.has_image and not spec.supports_image:
            raise PermanentError("unsupported_input", "model does not accept image input", status=400)
        user = req.user
        if req.feedback:
            user += f"\n\nYour previous answer was rejected: {req.feedback}\nReturn corrected JSON only."
        body = json.dumps({
            "model": spec.model_name,
            "messages": [{"role": "system", "content": req.system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }).encode()
        http = urllib.request.Request(
            self.base_url.rstrip("/") + "/chat/completions", data=body, method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
        )
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(http, timeout=req.timeout_s) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            ms = (time.perf_counter() - t0) * 1000
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            ra = float(retry_after) if retry_after and retry_after.replace(".", "", 1).isdigit() else None
            if exc.code == 429 or exc.code >= 500:
                raise TransientError("rate_limit" if exc.code == 429 else "server_error", str(exc),
                                     status=exc.code, retry_after_s=ra, latency_ms=ms) from exc
            raise PermanentError("client_error", str(exc), status=exc.code, latency_ms=ms) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise TransientError("timeout", str(exc), latency_ms=req.timeout_s * 1000) from exc
        except urllib.error.URLError as exc:
            ms = (time.perf_counter() - t0) * 1000
            kind = "timeout" if isinstance(exc.reason, (socket.timeout, TimeoutError)) else "connection_error"
            raise TransientError(kind, str(exc), latency_ms=ms) from exc
        ms = (time.perf_counter() - t0) * 1000
        usage = data.get("usage", {})
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
        text = data["choices"][0]["message"]["content"] or ""
        return ModelResponse(
            text=text, tokens_in=usage.get("prompt_tokens", 0), tokens_out=usage.get("completion_tokens", 0),
            latency_ms=ms, model=req.model, reasoning_tokens=reasoning, usage_estimated=not usage,
        )


def build_provider(policy: Policy, kind: Optional[str] = None, **mock_kwargs) -> Provider:
    from .config import check_credentials
    from .mock_provider import MockProvider

    kind = kind or os.environ.get("RW_PROVIDER", "mock")
    check_credentials(policy, kind)
    wrong = [m for m, s in policy.models.items() if s.provider != kind]
    if wrong:
        raise ConfigError(f"Policy models {wrong} are not declared for provider '{kind}'; use a matching policy file.")
    if kind == "mock":
        return MockProvider(policy, **mock_kwargs)
    return OpenAICompatProvider(policy)
