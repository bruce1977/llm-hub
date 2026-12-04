"""
In-gateway LLM inference benchmark (Python port of ``bench_llm.mjs``).

Reimplements the dual-protocol core of the Node script so the management console can
measure a model's decode / prefill / TTFT without shelling out to Node:

  * ``ollama``    -> POST ``{base}/api/chat``          (newline-delimited JSON stream)
  * ``lmstudio``  -> POST ``{base}/v1/chat/completions`` (OpenAI SSE)
  * ``opencode``  -> same OpenAI-compatible contract as ``lmstudio``

Metrics mirror the script's口径:
  * TTFT   = client wall clock from request start to first content token
  * decode = generated tokens / generation time, preferring the server's own
             ``eval_duration`` (Ollama) or ``predicted_ms`` (llama.cpp), falling back
             to client wall clock (total - TTFT)
  * prefill= prompt tokens / prefill time (server ``prompt_eval_duration`` / ``prompt_ms``,
             else TTFT)

``thinking`` models (Qwen3 / DeepSeek-R1 / GPT-OSS ...) auto-suppress the thinking chain
(``--think auto`` semantics) so reasoning tokens do not pollute ``completion_tokens``.
A light preflight resolves the model id against the upstream catalog (exact / normalized /
substring) to avoid bare 400s.

The run is round-based: ``warmup`` rounds are discarded, the rest feed the steady
statistics (mean / std-dev / min / max / CV%). ``run_bench`` is the async entry point; an
optional ``on_progress`` callback reports each completed round so a caller can drive a UI.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Iterable
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

import httpx

logger = logging.getLogger("llm_hub")

GiB = 1024**3

# A model family that emits a reasoning chain by default; when --think is auto we turn it
# off so completion_tokens stays clean. Same list as the Node script.
THINKING_MODEL_PATTERN = re.compile(
    r"qwen3|qwq|deepseek-r1|gpt-oss|magistral|glm-4\.[56]|seed-oss|\bthinking\b|\breasoning\b",
    re.IGNORECASE,
)

DEFAULT_PROMPT = "用三句话介绍量化（quantization）在大模型推理中的作用。"

# Name hints used only when a model is not explicitly declared under api_models.embed /
# rerank.models. Embedding models cannot answer a chat request at all, and a generative
# reranker only emits a yes/no verdict, so treating either as a chat model yields garbage.
_EMBED_HINT = re.compile(r"bge|embed|gte|e5|m3e|jina|granite-embedding", re.IGNORECASE)
_RERANK_HINT = re.compile(r"rerank|re-rank", re.IGNORECASE)


def infer_bench_kind(
    model: str,
    *,
    embed_models: Iterable[str] = (),
    rerank_models: Iterable[str] = (),
    systemone_models: Iterable[str] = (),
) -> str:
    """Pick the measurement mode for ``model``.

    Explicit config declarations win (``api_models.embed``, ``api_models.systemone``,
    ``rerank.models``), matched on a normalized id in either direction so the alias
    ``bge-m3`` also matches ``bge-m3:latest``. Decision models declared under
    ``api_models.systemone`` are served by ``POST /v1/systemone`` and reject both chat and
    generate requests (their Ollama ``capabilities`` is ``['decision']``), so they must not
    fall through to the chat path. Names that are not declared fall back to well-known family
    hints; everything else is a normal chat model.
    """
    # Order matters: a systemone decision model is the most restrictive and must be checked
    # first, otherwise a name hint could misroute it to embed/rerank/chat.
    groups = (
        ("decision", tuple(systemone_models)),
        ("embed", tuple(embed_models)),
        ("rerank", tuple(rerank_models)),
    )
    target = _normalize(model)
    for kind, declared_models in groups:
        for declared in declared_models:
            if not declared:
                continue
            norm = _normalize(declared)
            if norm and (norm == target or norm in target or target in norm):
                return kind
    if _RERANK_HINT.search(model):
        return "rerank"
    if _EMBED_HINT.search(model):
        return "embed"
    return "chat"


class BenchError(Exception):
    """Raised for user-facing benchmark failures (model not found, HTTP error, timeout)."""


# --------------------------------------------------------------------------- #
# Options + small stats
# --------------------------------------------------------------------------- #
class BenchOptions:
    def __init__(
        self,
        rounds: int = 4,
        warmup: int = 1,
        max_tokens: int = 500,
        temperature: float = 0.0,
        think: str = "auto",
        timeout_seconds: int = 600,
        prompt: str = DEFAULT_PROMPT,
        kind: str = "chat",
    ) -> None:
        if rounds < 1:
            raise BenchError("rounds 必须 >= 1")
        if warmup < 0 or warmup >= rounds:
            warmup = max(0, rounds - 1)
        if kind not in ("chat", "embed", "rerank", "decision"):
            raise BenchError(f"kind 非法: {kind}（可选 chat / embed / rerank / decision）")
        self.rounds = rounds
        self.warmup = warmup
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.think = think
        self.timeout_seconds = timeout_seconds
        self.prompt = prompt
        self.kind = kind


def compute_stats(values: list[float]) -> dict[str, float]:
    values = [v for v in values if v is not None and v > 0]
    count = len(values)
    if count == 0:
        return {"count": 0, "mean": 0.0, "std_dev": 0.0, "min": 0.0, "max": 0.0, "cv_percent": 0.0}
    mean = sum(values) / count
    std_dev = math.sqrt(sum((v - mean) ** 2 for v in values) / (count - 1)) if count > 1 else 0.0
    cv = (std_dev / mean) * 100 if mean > 0 else 0.0
    return {
        "count": count,
        "mean": mean,
        "std_dev": std_dev,
        "min": min(values),
        "max": max(values),
        "cv_percent": cv,
    }


# --------------------------------------------------------------------------- #
# Preflight + catalog
# --------------------------------------------------------------------------- #
async def _fetch_catalog(client: httpx.AsyncClient, base: str, server_type: str) -> list[str]:
    if server_type == "ollama":
        url = f"{base}/api/tags"
    else:
        url = f"{base}/v1/models"
    resp = await client.get(url, timeout=15)
    resp.raise_for_status()
    payload = resp.json()
    if server_type == "ollama":
        if not isinstance(payload.get("models"), list):
            raise BenchError(f"{base} 不是 Ollama（响应缺少 models 数组）。OpenAI 兼容后端请用 lm 协议。")
        return [m["name"] for m in payload["models"] if isinstance(m, dict) and m.get("name")]
    if not isinstance(payload.get("data"), list):
        raise BenchError(f"{base}/v1/models 返回异常。该端口可能不是 OpenAI 兼容服务。")
    return [str(m["id"]) for m in payload["data"] if isinstance(m, dict) and m.get("id")]


def _normalize(model_id: str) -> str:
    return re.sub(r"[^a-z0-9]", "", model_id.lower())


async def _resolve_model_id(
    client: httpx.AsyncClient, base: str, server_type: str, requested: str
) -> str:
    """Align the requested id to a real catalog id (exact / normalized / substring)."""
    try:
        catalog = await _fetch_catalog(client, base, server_type)
    except httpx.HTTPError as exc:  # list endpoint guarded by auth or wrong path
        logger.warning("bench preflight skipped (%s): %s", base, exc)
        return requested

    if not catalog:
        raise BenchError(f"模型目录为空（{base} 上没有任何已加载的模型），无法基准测试。")
    if requested in catalog:
        return requested
    norm = _normalize(requested)
    exact = next((c for c in catalog if _normalize(c) == norm), None)
    if exact:
        return exact
    candidates = [c for c in catalog if norm and _normalize(c).find(norm) >= 0]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        raise BenchError(
            f'模型名 "{requested}" 在 {base} 上无精确匹配，且子串命中多个候选，请明确指定: '
            + ", ".join(candidates[:10])
        )
    raise BenchError(
        f'模型名 "{requested}" 在 {base} 上找不到。可用: ' + ", ".join(catalog[:20])
    )


# --------------------------------------------------------------------------- #
# Single round
# --------------------------------------------------------------------------- #
def _resolve_think(model_name: str, think_mode: str) -> tuple[bool, bool]:
    detected = bool(THINKING_MODEL_PATTERN.search(model_name))
    suppressed = think_mode == "off" or (think_mode == "auto" and detected)
    forced = think_mode == "on"
    return suppressed, forced


async def _run_single_round(
    client: httpx.AsyncClient,
    base: str,
    server_type: str,
    model: str,
    opts: BenchOptions,
    think_suppressed: bool,
    think_forced: bool,
    is_cloud: bool = False,
) -> dict[str, Any]:
    use_ollama = server_type == "ollama"
    url = f"{base}/api/chat" if use_ollama else f"{base}/v1/chat/completions"
    messages = [{"role": "user", "content": opts.prompt}]
    # Stream every backend, including hosted (cloud) ones: the first token timestamp is
    # the only way to derive TTFT and therefore prefill throughput. OpenAI-compatible
    # gateways (e.g. opencode) do return ``usage`` in the final SSE frame when asked via
    # ``stream_options.include_usage``. If a particular provider still omits ``usage``,
    # the round falls back to a non-streaming re-measure below so decode never collapses
    # to 0. Cloud TTFT/latency remain end-to-end figures (network RTT included).
    stream = True

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": opts.temperature,
        "stream": stream,
    }
    if use_ollama:
        body["options"] = {"temperature": opts.temperature}
        if opts.max_tokens > 0:
            body["options"]["num_predict"] = opts.max_tokens
        if think_suppressed:
            body["think"] = False
        if think_forced:
            body["think"] = True
    else:
        if opts.max_tokens > 0:
            body["max_tokens"] = opts.max_tokens
        if stream:
            body["stream_options"] = {"include_usage": True}
        if think_suppressed:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        if think_forced:
            body["chat_template_kwargs"] = {"enable_thinking": True}

    start = time.perf_counter()
    try:
        resp = await client.post(url, json=body, timeout=opts.timeout_seconds)
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:400] if exc.response else str(exc)
        raise BenchError(f"HTTP {exc.response.status_code}: {detail}") from exc
    except httpx.HTTPError as exc:
        raise BenchError(f"请求失败: {exc}") from exc

    first_token_s: Optional[float] = None
    content_text = ""
    reasoning_text = ""
    usage: Optional[dict[str, Any]] = None
    server_timings: Optional[dict[str, Any]] = None
    ollama_final: Optional[dict[str, Any]] = None
    finish_reason: Optional[str] = None

    if not stream:
        # Cloud / non-stream path: a single JSON document. ``usage`` is part of the
        # contract here, so completion_tokens is exact; TTFT is inherently unknown.
        payload = resp.json()
        if use_ollama:
            content_text = payload.get("message", {}).get("content", "") or ""
            reasoning_text = payload.get("message", {}).get("thinking", "") or ""
            ollama_final = payload
            finish_reason = payload.get("done_reason")
        else:
            choice = (payload.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            content_text = message.get("content", "") or ""
            reasoning_text = message.get("reasoning_content") or message.get("reasoning") or ""
            usage = payload.get("usage")
            server_timings = payload.get("timings")
            finish_reason = choice.get("finish_reason")
    else:
        # One loop handles both newline-JSON (Ollama) and SSE (OpenAI). The response
        # is already fully buffered by ``client.post``; aiter_lines walks its lines.
        async for raw_line in resp.aiter_lines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
                if not line or line == "[DONE]":
                    continue
            if not line.startswith("{"):
                continue
            try:
                chunk = json.loads(line)
            except Exception:
                continue

            reasoning_text += _extract_reasoning(use_ollama, chunk)

            if use_ollama:
                delta = chunk.get("message", {}).get("content")
                if first_token_s is None and delta:
                    first_token_s = time.perf_counter() - start
                if delta:
                    content_text += delta
                if chunk.get("done"):
                    ollama_final = chunk
                    finish_reason = chunk.get("done_reason") or finish_reason
            else:
                choice = _first_choice(chunk)
                delta = (choice.get("delta") or {}).get("content")
                if first_token_s is None and delta:
                    first_token_s = time.perf_counter() - start
                if delta:
                    content_text += delta
                if chunk.get("usage"):
                    usage = chunk["usage"]
                if chunk.get("timings"):
                    server_timings = chunk["timings"]
                fr = choice.get("finish_reason")
                if fr:
                    finish_reason = fr

    total_s = time.perf_counter() - start

    # Defensive fallback: a few hosted gateways silently drop ``usage`` from the SSE
    # stream even with ``include_usage`` requested, which would zero out gen_tokens and
    # therefore decode. Detect that case and re-issue this one round non-streaming to
    # recover the exact token counts. The streaming TTFT (if any) is discarded so the
    # resulting figures stay internally consistent (client-cloud / total wall clock).
    if stream and not use_ollama and usage is None:
        logger.warning("bench: no usage frame from %s; retrying round non-streaming", url)
        plain_body = dict(body)
        plain_body["stream"] = False
        plain_body.pop("stream_options", None)
        start_ns = time.perf_counter()
        try:
            plain_resp = await client.post(url, json=plain_body, timeout=opts.timeout_seconds)
            plain_resp.raise_for_status()
            payload = plain_resp.json()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:400] if exc.response else str(exc)
            raise BenchError(f"HTTP {exc.response.status_code}: {detail}") from exc
        except httpx.HTTPError as exc:
            raise BenchError(f"请求失败: {exc}") from exc
        total_s = time.perf_counter() - start_ns
        first_token_s = None  # non-streaming cannot expose TTFT
        content_text = ""
        reasoning_text = ""
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content_text = message.get("content", "") or ""
        reasoning_text = message.get("reasoning_content") or message.get("reasoning") or ""
        usage = payload.get("usage")
        server_timings = payload.get("timings")
        finish_reason = choice.get("finish_reason")

    return _derive_metrics(
        use_ollama=use_ollama,
        total_s=total_s,
        first_token_s=first_token_s,
        content_text=content_text,
        reasoning_text=reasoning_text,
        usage=usage,
        server_timings=server_timings,
        ollama_final=ollama_final,
        finish_reason=finish_reason,
        is_cloud=is_cloud,
    )


def _empty_round(total_s: float) -> dict[str, Any]:
    """A round dict with every key the console/store expect, filled with neutral values."""
    return {
        "total_elapsed_s": round(total_s, 3),
        "total_elapsed_ms": round(total_s * 1000, 3),
        "ttft_s": None,
        "prompt_tokens": 0,
        "gen_tokens": 0,
        "server_gen_ms": None,
        "server_prefill_ms": None,
        "server_load_ms": None,
        "decode_tok_s": 0.0,
        "prefill_tok_s": 0.0,
        "timing_source": "client",
        "finish_reason": None,
        "reasoning_chars": 0,
        "content_len": 0,
        "thinking_leaked": False,
    }


async def _run_embed_round(
    client: httpx.AsyncClient,
    base: str,
    server_type: str,
    model: str,
    opts: BenchOptions,
) -> dict[str, Any]:
    """Benchmark an embedding model via /api/embed (Ollama) or /v1/embeddings.

    There is no generation here, so decode/TTFT are not meaningful. The useful number is
    **input-token throughput** (prefill) and end-to-end latency; the console relabels the
    cards accordingly when ``config.kind == 'embed'``.
    """
    use_ollama = server_type == "ollama"
    url = f"{base}/api/embed" if use_ollama else f"{base}/v1/embeddings"
    body = (
        {"model": model, "input": [opts.prompt]}
        if use_ollama
        else {"model": model, "input": opts.prompt}
    )
    start = time.perf_counter()
    try:
        resp = await client.post(url, json=body, timeout=opts.timeout_seconds)
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:400] if exc.response else str(exc)
        raise BenchError(f"HTTP {exc.response.status_code}: {detail}") from exc
    except httpx.HTTPError as exc:
        raise BenchError(f"请求失败: {exc}") from exc
    total_s = time.perf_counter() - start
    result = _empty_round(total_s)

    try:
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise BenchError(f"Embedding 响应不是合法 JSON: {exc}") from exc

    if use_ollama:
        result["prompt_tokens"] = int(payload.get("prompt_eval_count") or 0)
        if payload.get("total_duration"):
            total_ms = payload["total_duration"] / 1e6
            load_ms = (payload.get("load_duration") or 0) / 1e6
            gen_ms = max(0.0, total_ms - load_ms)
            result["server_prefill_ms"] = round(gen_ms, 1)
            result["server_load_ms"] = round(load_ms, 1)
            result["timing_source"] = "server"
    else:
        usage = payload.get("usage") or {}
        result["prompt_tokens"] = int(usage.get("prompt_tokens") or 0)

    prefill_ms = result["server_prefill_ms"]
    if result["prompt_tokens"] > 0 and prefill_ms:
        result["prefill_tok_s"] = round(result["prompt_tokens"] / (prefill_ms / 1000), 1)
    elif result["prompt_tokens"] > 0 and total_s > 0:
        result["prefill_tok_s"] = round(result["prompt_tokens"] / total_s, 1)
        result["timing_source"] = "client"
    return result


async def _run_rerank_round(
    client: httpx.AsyncClient,
    base: str,
    server_type: str,
    model: str,
    opts: BenchOptions,
) -> dict[str, Any]:
    """Benchmark a generative reranker via a short raw generate (Ollama) / chat call.

    A reranker only emits a handful of verdict tokens (yes/no), so ``max_tokens`` is
    clamped low: the dominating cost is prompt prefill, which is what we report alongside
    the small decode rate and total latency.
    """
    use_ollama = server_type == "ollama"
    if use_ollama:
        url = f"{base}/api/generate"
        body = {
            "model": model,
            "prompt": opts.prompt,
            "raw": True,
            "stream": False,
            "options": {"temperature": 0, "num_predict": 4},
            "logprobs": True,
        }
    else:
        url = f"{base}/v1/chat/completions"
        body = {
            "model": model,
            "messages": [{"role": "user", "content": opts.prompt}],
            "temperature": 0,
            "max_tokens": 4,
            "stream": False,
        }
    start = time.perf_counter()
    try:
        resp = await client.post(url, json=body, timeout=opts.timeout_seconds)
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:400] if exc.response else str(exc)
        raise BenchError(f"HTTP {exc.response.status_code}: {detail}") from exc
    except httpx.HTTPError as exc:
        raise BenchError(f"请求失败: {exc}") from exc
    total_s = time.perf_counter() - start
    result = _empty_round(total_s)

    try:
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise BenchError(f"Rerank 响应不是合法 JSON: {exc}") from exc

    if use_ollama:
        result["prompt_tokens"] = int(payload.get("prompt_eval_count") or 0)
        result["gen_tokens"] = int(payload.get("eval_count") or 0)
        if payload.get("eval_duration"):
            result["server_gen_ms"] = round(payload["eval_duration"] / 1e6, 1)
        if payload.get("prompt_eval_duration"):
            result["server_prefill_ms"] = round(payload["prompt_eval_duration"] / 1e6, 1)
        result["finish_reason"] = payload.get("done_reason")
        result["content_len"] = len(payload.get("response") or "")
        result["timing_source"] = "server"
    else:
        choice = (payload.get("choices") or [{}])[0]
        usage = payload.get("usage") or {}
        result["prompt_tokens"] = int(usage.get("prompt_tokens") or 0)
        result["gen_tokens"] = int(usage.get("completion_tokens") or 0)
        result["finish_reason"] = choice.get("finish_reason")
        result["content_len"] = len((choice.get("message") or {}).get("content") or "")

    if result["gen_tokens"] > 0 and result["server_gen_ms"]:
        result["decode_tok_s"] = round(result["gen_tokens"] / (result["server_gen_ms"] / 1000), 2)
    elif result["gen_tokens"] > 0 and total_s > 0:
        result["decode_tok_s"] = round(result["gen_tokens"] / total_s, 2)
        result["timing_source"] = "client"
    if result["prompt_tokens"] > 0 and result["server_prefill_ms"]:
        result["prefill_tok_s"] = round(result["prompt_tokens"] / (result["server_prefill_ms"] / 1000), 1)
    elif result["prompt_tokens"] > 0 and total_s > 0:
        result["prefill_tok_s"] = round(result["prompt_tokens"] / total_s, 1)
    return result


async def _run_decision_round(
    client: httpx.AsyncClient,
    base: str,
    model: str,
    opts: BenchOptions,
) -> dict[str, Any]:
    """Benchmark a System One *decision* model through ``POST /v1/systemone``.

    Decision models (Ollama ``capabilities: ['decision']``, e.g. ``tev1`` / ``nimble``)
    reject both ``/api/chat`` and ``/api/generate`` with HTTP 400 "does not support chat".
    Their only entry point is the structured-decision API, which takes a ``state.message``
    prompt plus a set of questions and returns scalar answers. There is no generated token
    stream, so decode / TTFT are not meaningful: the useful figures are **end-to-end
    latency** and **input-token throughput** (from ``usage.input_tokens``). The console
    relabels the cards when ``config.kind == 'decision'``.
    """
    url = f"{base}/v1/systemone"
    # A minimal but valid decision request. The question id/type are arbitrary; the model
    # only needs at least one question to produce answers. Keep it stable across rounds.
    body: dict[str, Any] = {
        "model": model,
        "state": {"message": opts.prompt},
        "questions": {
            "q1": {
                "type": "noul",
                "instructions": "判断上文是否与问题相关，给出 0 到 1 的相关度。",
            }
        },
    }
    start = time.perf_counter()
    try:
        resp = await client.post(url, json=body, timeout=opts.timeout_seconds)
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:400] if exc.response else str(exc)
        raise BenchError(f"HTTP {exc.response.status_code}: {detail}") from exc
    except httpx.HTTPError as exc:
        raise BenchError(f"请求失败: {exc}") from exc
    total_s = time.perf_counter() - start
    result = _empty_round(total_s)

    try:
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise BenchError(f"System One 响应不是合法 JSON: {exc}") from exc

    usage = payload.get("usage") or {}
    # Ollama's /v1/systemone reports input_tokens / output_tokens (not the OpenAI names).
    result["prompt_tokens"] = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    result["gen_tokens"] = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    result["content_len"] = len(json.dumps(payload.get("answers") or {}, ensure_ascii=False))
    result["finish_reason"] = "stop" if payload.get("answers") is not None else None
    # No server-side prefill timing is exposed by the decision API, so this is a client
    # end-to-end throughput figure — report it honestly as such.
    if result["prompt_tokens"] > 0 and total_s > 0:
        result["prefill_tok_s"] = round(result["prompt_tokens"] / total_s, 1)
    result["timing_source"] = "client"
    return result


def _first_choice(chunk: dict[str, Any]) -> dict[str, Any]:
    """Return the first choice, or an empty dict (usage-only SSE frames have none)."""
    choices = chunk.get("choices") or []
    return choices[0] if choices and isinstance(choices[0], dict) else {}


def _extract_reasoning(use_ollama: bool, chunk: dict[str, Any]) -> str:
    if use_ollama:
        return chunk.get("message", {}).get("thinking") or ""
    delta = _first_choice(chunk).get("delta", {}) or {}
    return delta.get("reasoning_content") or delta.get("reasoning") or ""


def _derive_metrics(
    *,
    use_ollama: bool,
    total_s: float,
    first_token_s: Optional[float],
    content_text: str,
    reasoning_text: str,
    usage: Optional[dict[str, Any]],
    server_timings: Optional[dict[str, Any]],
    ollama_final: Optional[dict[str, Any]],
    finish_reason: Optional[str],
    is_cloud: bool = False,
) -> dict[str, Any]:
    prompt_tokens = 0
    gen_tokens = 0
    server_gen_ms: Optional[float] = None
    server_prefill_ms: Optional[float] = None
    server_load_ms: Optional[float] = None

    if use_ollama and ollama_final:
        prompt_tokens = ollama_final.get("prompt_eval_count") or 0
        gen_tokens = ollama_final.get("eval_count") or 0
        if ollama_final.get("eval_duration"):
            server_gen_ms = ollama_final["eval_duration"] / 1e6
        if ollama_final.get("prompt_eval_duration"):
            server_prefill_ms = ollama_final["prompt_eval_duration"] / 1e6
        if ollama_final.get("load_duration"):
            server_load_ms = ollama_final["load_duration"] / 1e6
    elif not use_ollama:
        prompt_tokens = (usage or {}).get("prompt_tokens") or (server_timings or {}).get("prompt_n") or 0
        gen_tokens = (usage or {}).get("completion_tokens") or (server_timings or {}).get("predicted_n") or 0
        if (server_timings or {}).get("predicted_ms"):
            server_gen_ms = server_timings["predicted_ms"]
        if (server_timings or {}).get("prompt_ms"):
            server_prefill_ms = server_timings["prompt_ms"]

    decode_tok_s = 0.0
    prefill_tok_s = 0.0
    timing_source = "client"
    # Hosted backends are always labelled ``client-cloud``: their numbers are genuine
    # end-to-end speeds (network RTT included), not a degraded local fallback. Keep the
    # label whether or not a TTFT was captured so the console never paints them as an
    # error and the user knows the figures are not comparable with local Decode/TTFT.
    if gen_tokens > 0 and server_gen_ms:
        decode_tok_s = gen_tokens / (server_gen_ms / 1000)
        timing_source = "client-cloud" if is_cloud else "server"
    elif gen_tokens > 0 and is_cloud:
        # Hosted gateways often buffer the whole answer into the final SSE chunk, so
        # first_token_s can land within milliseconds of total_s. Dividing gen_tokens by
        # (total - TTFT) then produces absurd millions of tok/s. A cloud decode is
        # reported as end-to-end throughput (tokens / total wall clock), which is stable
        # and honest — network RTT included, as the client-cloud label already says.
        decode_tok_s = gen_tokens / total_s
        timing_source = "client-cloud"
    elif gen_tokens > 0 and first_token_s is not None and total_s > first_token_s:
        decode_tok_s = gen_tokens / (total_s - first_token_s)
    elif gen_tokens > 0 and total_s > 0:
        decode_tok_s = gen_tokens / total_s
        timing_source = "client*"

    if prompt_tokens > 0 and server_prefill_ms:
        prefill_tok_s = prompt_tokens / (server_prefill_ms / 1000)
    elif prompt_tokens > 0 and first_token_s:
        # For cloud this is prompt_tokens / TTFT, where TTFT includes network RTT, so it
        # is an end-to-end approximation rather than pure server prefill throughput.
        prefill_tok_s = prompt_tokens / first_token_s

    embedded = re.search(r"<think>[\s\S]*?(?:<\/think>|$)", content_text, re.IGNORECASE)
    reasoning_chars = len(reasoning_text) + (len(embedded.group(0)) if embedded else 0)
    thinking_leaked = bool(reasoning_chars) and timing_source == "client*"  # heuristic

    return {
        "total_elapsed_s": round(total_s, 3),
        "total_elapsed_ms": round(total_s * 1000, 3),
        "ttft_s": round(first_token_s, 3) if first_token_s is not None else None,
        "prompt_tokens": prompt_tokens,
        "gen_tokens": gen_tokens,
        "server_gen_ms": round(server_gen_ms, 1) if server_gen_ms is not None else None,
        "server_prefill_ms": round(server_prefill_ms, 1) if server_prefill_ms is not None else None,
        "server_load_ms": round(server_load_ms, 1) if server_load_ms is not None else None,
        "decode_tok_s": round(decode_tok_s, 2),
        "prefill_tok_s": round(prefill_tok_s, 1),
        "timing_source": timing_source,
        "finish_reason": finish_reason,
        "reasoning_chars": reasoning_chars,
        "content_len": len(content_text),
        "thinking_leaked": thinking_leaked,
    }


# --------------------------------------------------------------------------- #
# Full run
# --------------------------------------------------------------------------- #
async def run_bench(
    *,
    base_url: str,
    server_type: str,
    model: str,
    options: Optional[BenchOptions] = None,
    headers: Optional[dict[str, str]] = None,
    on_progress: Optional[Callable[[int, int, bool], Awaitable[None]]] = None,
    client: Optional[httpx.AsyncClient] = None,
    is_cloud: bool = False,
) -> dict[str, Any]:
    """Run the benchmark for a single model and return a structured result.

    ``server_type`` is "ollama" or "lm" (OpenAI-compatible: lmstudio / opencode).
    ``options.kind`` selects the measurement mode: ``chat`` (generative), ``embed``
    (embedding throughput), ``rerank`` (short verdict generation) or ``decision``
    (System One structured-decision via ``/v1/systemone``). ``is_cloud`` marks a hosted
    upstream whose numbers are end-to-end and include network RTT.
    ``on_progress(completed, total, is_warmup)`` is awaited after each round.
    ``client`` is an optional caller-provided httpx client (used for testing); when omitted
    a dedicated client with per-round timeouts is created and closed here.
    """
    opts = options or BenchOptions()
    base = base_url.rstrip("/")
    server = "ollama" if server_type == "ollama" else "lm"
    parsed = urlparse(base)
    host = parsed.hostname or "localhost"
    port = parsed.port or (11434 if server == "ollama" else 11433)
    kind = opts.kind

    think_suppressed, think_forced = _resolve_think(model, opts.think)

    own_client = client is None
    if own_client:
        # trust_env=False: the gateway benchmarks explicitly-configured internal upstreams, so
        # do not inherit the host's ambient HTTP(S)_PROXY. On hosts that set HTTP_PROXY to a
        # local proxy (e.g. 127.0.0.1:60630) a default client would route localhost / LAN
        # upstream requests through that proxy and fail with 502.
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(opts.timeout_seconds + 5, connect=10.0),
            headers=headers or {},
            limits=httpx.Limits(max_connections=4),
            trust_env=False,
        )
    try:
        # Preflight: align the model id to a real catalog entry.
        aligned = await _resolve_model_id(client, base, server, model)
        if aligned != model:
            logger.info("bench model aligned: %s -> %s", model, aligned)
            model = aligned

        rounds: list[dict[str, Any]] = []
        for index in range(1, opts.rounds + 1):
            is_warmup = index <= opts.warmup
            if kind == "embed":
                result = await _run_embed_round(client, base, server, model, opts)
            elif kind == "rerank":
                result = await _run_rerank_round(client, base, server, model, opts)
            elif kind == "decision":
                result = await _run_decision_round(client, base, model, opts)
            else:
                result = await _run_single_round(
                    client, base, server, model, opts, think_suppressed, think_forced, is_cloud
                )
            result["round"] = index
            result["warmup"] = is_warmup
            rounds.append(result)
            if on_progress is not None:
                progress = on_progress(index, opts.rounds, is_warmup)
                if asyncio.iscoroutine(progress):
                    await progress

        steady = [r for r in rounds if not r["warmup"]]
        decode_stats = compute_stats([r["decode_tok_s"] for r in steady])
        prefill_stats = compute_stats([r["prefill_tok_s"] for r in steady])
        ttft_stats = compute_stats([(r["ttft_s"] * 1000) for r in steady if r["ttft_s"] is not None])
        # End-to-end time per round: for cloud / embed / rerank this is the most honest
        # "how fast did it answer" figure, since TTFT is unavailable or meaningless.
        latency_stats = compute_stats([r.get("total_elapsed_ms", r["total_elapsed_s"] * 1000) for r in steady])
    finally:
        if own_client:
            await client.aclose()

    sources = {r["timing_source"] for r in steady if r.get("timing_source")}
    aggregate_source = "server" if "server" in sources else (sorted(sources)[0] if sources else "client")

    return {
        "config": {
            "server": server,
            "base_url": base,
            "host": host,
            "port": port,
            "model": model,
            "rounds": opts.rounds,
            "warmup": opts.warmup,
            "max_tokens": opts.max_tokens,
            "temperature": opts.temperature,
            "think": opts.think,
            "think_suppressed": think_suppressed,
            "prompt": opts.prompt,
            "kind": kind,
            "is_cloud": is_cloud,
        },
        "rounds": rounds,
        "timing_source": aggregate_source,
        "steady": {
            "decode": decode_stats,
            "prefill": prefill_stats,
            "ttft": {**ttft_stats, "mean_ms": ttft_stats["mean"]},
            "latency": {**latency_stats, "mean_ms": latency_stats["mean"]},
        },
    }
