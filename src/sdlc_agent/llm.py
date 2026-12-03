"""Model client: any OpenAI-compatible endpoint, an ordered list of models, and the provider's rate limits respected.

  - Pacing: a per-model token window (tokens per minute). A call that would exceed it waits, briefly, or moves on.
  - Fallback: on a rate limit, 5xx or timeout the next model in the list is tried. A model whose daily quota is
    spent is skipped until the quota resets.
  - Budget: a run has a token budget; when it is spent the run stops with a clear status instead of looping.
  - Accounting: tokens and list-price cost per call, as span attributes and metrics.

If every model is out of daily quota the call raises QuotaExhausted, and the service defers the run rather than
failing it.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import httpx

from . import telemetry as tm
from .context import tokens

# USD per 1M tokens (input, output), list prices; the free tier costs nothing but the number shows what a paid
# deployment would spend.
PRICES = {
    "openai/gpt-oss-120b": (0.15, 0.60),
    "openai/gpt-oss-20b": (0.075, 0.30),
    "qwen/qwen3.8-27b": (0.29, 0.59),
}
EXTRA_PARAMS: dict[str, dict[str, Any]] = {
    "openai/gpt-oss-120b": {"reasoning_effort": "medium", "include_reasoning": False},
    "openai/gpt-oss-20b": {"reasoning_effort": "medium", "include_reasoning": False},
    "qwen/qwen3.8-27b": {"reasoning_format": "hidden"},
}


class LLMError(RuntimeError):
    pass


class QuotaExhausted(LLMError):
    pass


class ModelsUnavailable(LLMError):
    """Every model failed for transient reasons (rate limits, bad generations, outages): try the run again later."""


class BudgetExceeded(LLMError):
    pass


@dataclass
class Reply:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost: float


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    models: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


class Window:
    """Tokens sent to one model in the last 60 seconds."""

    def __init__(self, tpm: int):
        self.tpm = tpm
        self.events: deque[tuple[float, int]] = deque()

    def used(self, now: float) -> int:
        while self.events and now - self.events[0][0] > 60:
            self.events.popleft()
        return sum(n for _, n in self.events)

    def wait_for(self, n: int, now: float) -> float:
        if self.used(now) + n <= self.tpm:
            return 0.0
        need = self.used(now) + n - self.tpm
        freed = 0
        for t, k in self.events:
            freed += k
            if freed >= need:
                return max(0.0, 60 - (now - t)) + 0.5
        return 61.0

    def add(self, n: int, now: float) -> None:
        self.events.append((now, n))


class LLM:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        models: list[str],
        tpm: int = 8000,
        max_tokens_per_call: int = 7500,
        budget: int = 60000,
        max_wait_s: float = 75.0,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Any = asyncio.sleep,
    ):
        if not models:
            raise ValueError("no models configured")
        if not api_key:
            raise ValueError("no model API key configured (AGENT_LLM_API_KEY)")
        self.base_url, self.api_key, self.models = base_url.rstrip("/"), api_key, models
        self.max_tokens_per_call, self.budget, self.max_wait_s = max_tokens_per_call, budget, max_wait_s
        self.windows = {m: Window(tpm) for m in models}
        self.exhausted_until: dict[str, float] = {}
        self.no_extras: set[str] = set()
        self.usage = Usage()
        self.transport, self.sleep = transport, sleep

    async def chat(self, messages: list[dict[str, str]], purpose: str, max_tokens: int = 2000,
                   json_mode: bool = False) -> Reply:  # fmt: skip
        prompt_tokens = sum(tokens(m["content"]) + 4 for m in messages)
        if prompt_tokens + max_tokens > self.max_tokens_per_call:
            max_tokens = max(600, self.max_tokens_per_call - prompt_tokens)
        if self.usage.total + prompt_tokens > self.budget:
            raise BudgetExceeded(f"run token budget of {self.budget} would be exceeded")
        errors: list[str] = []
        for attempt in range(2):  # a second pass over the models after waiting out per-minute limits
            for model in self.models:
                if self.exhausted_until.get(model, 0) > time.time():
                    continue
                window = self.windows[model]
                wait = window.wait_for(prompt_tokens + max_tokens, time.monotonic())
                if wait > self.max_wait_s and attempt == 0:
                    errors.append(f"{model}: would wait {wait:.0f}s for the per-minute limit")
                    continue
                if wait:
                    await self.sleep(wait)
                try:
                    return await self._call_checked(model, messages, purpose, max_tokens, json_mode, prompt_tokens)
                except _Retryable as e:
                    errors.append(f"{model}: {e}")
                    if e.retry_after and e.retry_after <= 20:
                        await self.sleep(e.retry_after)
                        try:
                            return await self._call_checked(
                                model, messages, purpose, max_tokens, json_mode, prompt_tokens
                            )
                        except _Retryable as e2:
                            errors.append(f"{model} retry: {e2}")
        if all(self.exhausted_until.get(m, 0) > time.time() for m in self.models):
            raise QuotaExhausted("every model is out of daily quota")
        raise ModelsUnavailable("all models failed: " + "; ".join(errors[-6:]))

    async def _call_checked(self, model: str, messages: list[dict[str, str]], purpose: str, max_tokens: int,
                            json_mode: bool, prompt_tokens: int) -> Reply:  # fmt: skip
        """A reasoning model can spend the whole output limit thinking and return nothing. Retry once on the same
        model with low reasoning effort, which leaves room for the answer."""
        reply = await self._call(model, messages, purpose, max_tokens, json_mode, prompt_tokens)
        if reply.text.strip() or "reasoning_effort" not in EXTRA_PARAMS.get(model, {}) or model in self.no_extras:
            return reply
        tm.llm_calls.add(1, {"model": model, "status": "empty_reply"})
        wait = self.windows[model].wait_for(prompt_tokens + max_tokens, time.monotonic())
        if wait:
            await self.sleep(min(wait, self.max_wait_s))
        return await self._call(model, messages, purpose, max_tokens, json_mode, prompt_tokens, effort="low")

    async def _call(self, model: str, messages: list[dict[str, str]], purpose: str, max_tokens: int,
                    json_mode: bool, prompt_tokens: int, effort: str | None = None) -> Reply:  # fmt: skip
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if model not in self.no_extras:
            body.update(EXTRA_PARAMS.get(model, {}))
            if effort and "reasoning_effort" in body:
                body["reasoning_effort"] = effort
        self.windows[model].add(prompt_tokens + max_tokens, time.monotonic())
        with tm.tracer.start_as_current_span(f"chat {model}") as span:
            span.set_attributes({"gen_ai.operation.name": "chat", "gen_ai.request.model": model,
                                 "gen_ai.request.max_tokens": max_tokens, "agent.purpose": purpose})  # fmt: skip
            start = time.monotonic()
            try:
                async with httpx.AsyncClient(timeout=120, transport=self.transport) as client:
                    r = await client.post(f"{self.base_url}/chat/completions", json=body,
                                          headers={"Authorization": f"Bearer {self.api_key}"})  # fmt: skip
            except httpx.HTTPError as e:
                tm.llm_calls.add(1, {"model": model, "status": "network"})
                raise _Retryable(f"network error {type(e).__name__}") from e
            span.set_attribute("http.response.status_code", r.status_code)
            if r.status_code == 400 and "tool_use_failed" in r.text:  # the model emitted a tool call nobody offered
                tm.llm_calls.add(1, {"model": model, "status": "bad_output"})
                raise _Retryable("the model produced a tool call instead of text")
            if r.status_code == 400 and "json_validate_failed" in r.text:  # ran out of tokens mid-JSON: try another
                tm.llm_calls.add(1, {"model": model, "status": "bad_json"})
                raise _Retryable("could not produce valid JSON within the token limit")
            if (r.status_code == 400 and model not in self.no_extras and EXTRA_PARAMS.get(model)
                    and re.search(r"param|property|unsupported|reasoning", r.text, re.I)):  # fmt: skip
                self.no_extras.add(model)  # an unsupported extra parameter: retry once without them
                return await self._call(model, messages, purpose, max_tokens, json_mode, prompt_tokens)
            if r.status_code == 429:
                tm.llm_calls.add(1, {"model": model, "status": "rate_limited"})
                msg = r.text[:300]
                if re.search(r"per day|TPD|RPD", msg, re.I):
                    self.exhausted_until[model] = time.time() + _seconds(r.headers.get("retry-after"), 3600)
                    raise _Retryable("daily quota spent")
                raise _Retryable("rate limited", _seconds(r.headers.get("retry-after"), 10))
            if r.status_code >= 500:
                tm.llm_calls.add(1, {"model": model, "status": "server_error"})
                raise _Retryable(f"HTTP {r.status_code}")
            if r.status_code != 200:
                tm.llm_calls.add(1, {"model": model, "status": "client_error"})
                raise LLMError(f"{model}: HTTP {r.status_code}: {r.text[:300]}")
            data = r.json()
            text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            usage = data.get("usage") or {}
            it, ot = int(usage.get("prompt_tokens", prompt_tokens)), int(usage.get("completion_tokens", 0))
            pin, pout = PRICES.get(model, (0.0, 0.0))
            cost = (it * pin + ot * pout) / 1e6
            span.set_attributes({"gen_ai.usage.input_tokens": it, "gen_ai.usage.output_tokens": ot,
                                 "gen_ai.response.model": data.get("model", model), "agent.cost_usd": cost,
                                 "agent.latency_s": time.monotonic() - start})  # fmt: skip
        tm.llm_calls.add(1, {"model": model, "status": "ok"})
        tm.llm_tokens.add(it, {"model": model, "direction": "input"})
        tm.llm_tokens.add(ot, {"model": model, "direction": "output"})
        tm.llm_cost.add(cost, {"model": model})
        self.usage.calls += 1
        self.usage.input_tokens += it
        self.usage.output_tokens += ot
        self.usage.cost += cost
        self.usage.models[model] = self.usage.models.get(model, 0) + 1
        return Reply(text=_strip_thinking(text), model=model, input_tokens=it, output_tokens=ot, cost=cost)


class _Retryable(Exception):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _seconds(value: str | None, default: float) -> float:
    try:
        return float(value) if value else default
    except ValueError:
        return default


def _strip_thinking(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
