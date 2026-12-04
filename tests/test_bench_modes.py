"""Focused tests for benchmark mode inference and cloud/embed/rerank metrics.

Usage:
    PYTHONPATH=app python tests/test_bench_modes.py
"""

from __future__ import annotations

import json
import sys

sys.path.insert(0, "app")

import httpx

from bench import (
    BenchError,
    BenchOptions,
    _derive_metrics,
    _empty_round,
    _run_decision_round,
    _run_embed_round,
    _run_rerank_round,
    infer_bench_kind,
    run_bench,
)

_PASS = 0
_FAIL = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if condition:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name} :: {detail}")


def mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


def test_kind_inference() -> None:
    print("[1] bench kind inference")
    check("chat by default", infer_bench_kind("qwen3:8b") == "chat")
    check("embed by name hint", infer_bench_kind("bge-m3:latest") == "embed")
    check("embed by declared alias", infer_bench_kind("bge-m3:latest", embed_models=["bge-m3"]) == "embed")
    check("rerank by name hint", infer_bench_kind("qwen3-reranker:4b") == "rerank")
    check(
        "rerank by declared model",
        infer_bench_kind("my-rerank", rerank_models=["my-rerank"]) == "rerank",
    )
    check("embed declaration beats rerank hint", infer_bench_kind("my-rerank-embed", embed_models=["my-rerank-embed"]) == "embed")
    check("decision by declared systemone model", infer_bench_kind("tev1:latest", systemone_models=["tev1", "nimble"]) == "decision")
    check("decision alias normalization", infer_bench_kind("nimble", systemone_models=["nimble:latest"]) == "decision")
    check(
        "systemone declaration beats other hints",
        infer_bench_kind("tev1-embed", systemone_models=["tev1"], embed_models=["tev1-embed"]) == "decision",
    )


def test_cloud_metrics() -> None:
    print("[2] cloud (hosted) metric semantics")
    # No server timing, no TTFT (non-stream): decode must be end-to-end and clearly labelled.
    m = _derive_metrics(
        use_ollama=False,
        total_s=2.0,
        first_token_s=None,
        content_text="hello world",
        reasoning_text="",
        usage={"prompt_tokens": 10, "completion_tokens": 20},
        server_timings=None,
        ollama_final=None,
        finish_reason="stop",
        is_cloud=True,
    )
    check("cloud decode = tokens / wall clock", m["decode_tok_s"] == 10.0, str(m))
    check("cloud source labelled", m["timing_source"] == "client-cloud", str(m))
    check("cloud TTFT is None", m["ttft_s"] is None, str(m))
    check("cloud gen tokens from usage", m["gen_tokens"] == 20, str(m))

    # Cloud streamed (the normal path now): TTFT is captured, so prefill becomes
    # measurable as prompt_tokens / TTFT and decode uses the post-TTFT window. The
    # client-cloud label must survive so the console keeps the "network included" note.
    s = _derive_metrics(
        use_ollama=False,
        total_s=2.0,
        first_token_s=0.5,
        content_text="hello world",
        reasoning_text="",
        usage={"prompt_tokens": 100, "completion_tokens": 30},
        server_timings=None,
        ollama_final=None,
        finish_reason="stop",
        is_cloud=True,
    )
    check("cloud streamed prefill measurable", s["prefill_tok_s"] == 200.0, str(s))
    check("cloud streamed TTFT recorded", s["ttft_s"] == 0.5, str(s))
    check("cloud streamed decode uses total wall clock", s["decode_tok_s"] == 15.0, str(s))
    check("cloud streamed keeps client-cloud label", s["timing_source"] == "client-cloud", str(s))

    # Same numbers on a local backend would be flagged as a degraded fallback.
    local = _derive_metrics(
        use_ollama=False,
        total_s=2.0,
        first_token_s=None,
        content_text="hello world",
        reasoning_text="",
        usage={"prompt_tokens": 10, "completion_tokens": 20},
        server_timings=None,
        ollama_final=None,
        finish_reason="stop",
        is_cloud=False,
    )
    check("local fallback source is client*", local["timing_source"] == "client*", str(local))


def test_options_kind() -> None:
    print("[3] BenchOptions.kind validation")
    check("valid kinds accepted", all(BenchOptions(kind=k).kind == k for k in ("chat", "embed", "rerank", "decision")))
    try:
        BenchOptions(kind="bogus")
        check("invalid kind rejected", False)
    except BenchError:
        check("invalid kind rejected", True)


async def _async_tests() -> None:
    print("[4] embed round via mock transport")

    def embed_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "bge-m3"}]})
        if request.url.path.endswith("/api/embed"):
            return httpx.Response(
                200,
                json={
                    "model": "bge-m3",
                    "embeddings": [[0.1, 0.2]],
                    "prompt_eval_count": 12,
                    "total_duration": 20_000_000,
                    "load_duration": 5_000_000,
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    opts = BenchOptions(rounds=2, warmup=0)
    async with mock_client(embed_handler) as client:
        result = await run_bench(
            base_url="http://embed.test",
            server_type="ollama",
            model="bge-m3",
            options=BenchOptions(rounds=2, warmup=0, kind="embed"),
            client=client,
        )
    check("embed config kind", result["config"]["kind"] == "embed", str(result["config"]))
    check("embed uses server timing", result["timing_source"] == "server", str(result["timing_source"]))
    check("embed prompt tokens counted", result["rounds"][0]["prompt_tokens"] == 12, str(result["rounds"][0]))
    check("embed prefill computed", result["steady"]["prefill"]["mean"] > 0, str(result["steady"]["prefill"]))
    check("embed decode is zero", result["steady"]["decode"]["mean"] == 0, str(result["steady"]["decode"]))
    check("embed latency recorded", result["steady"]["latency"]["count"] == 2, str(result["steady"]["latency"]))

    print("[5] rerank round via mock transport")

    def rerank_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "qwen3-reranker:4b"}]})
        if request.url.path.endswith("/api/generate"):
            return httpx.Response(
                200,
                json={
                    "model": "qwen3-reranker:4b",
                    "response": "yes",
                    "done": True,
                    "prompt_eval_count": 30,
                    "eval_count": 2,
                    "prompt_eval_duration": 15_000_000,
                    "eval_duration": 1_000_000,
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    async with mock_client(rerank_handler) as client:
        result = await run_bench(
            base_url="http://rerank.test",
            server_type="ollama",
            model="qwen3-reranker:4b",
            options=BenchOptions(rounds=2, warmup=0, kind="rerank"),
            client=client,
        )
    check("rerank config kind", result["config"]["kind"] == "rerank", str(result["config"]))
    check("rerank gen tokens small", result["rounds"][0]["gen_tokens"] == 2, str(result["rounds"][0]))
    check("rerank decode computed", result["steady"]["decode"]["mean"] > 0, str(result["steady"]["decode"]))
    check("rerank prefill computed", result["steady"]["prefill"]["mean"] > 0, str(result["steady"]["prefill"]))

    print("[6] decision round via /v1/systemone (mock transport)")

    def decision_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "tev1:latest"}]})
        if request.url.path.endswith("/v1/systemone"):
            body = json.loads(request.content)
            check("decision request carries model", body.get("model") == "tev1:latest", str(body))
            check("decision request carries state.message", bool((body.get("state") or {}).get("message")), str(body))
            check("decision request carries questions", bool(body.get("questions")), str(body))
            return httpx.Response(
                200,
                json={
                    "model": "tev1:latest",
                    "answers": {"q1": {"type": "noul", "noul": 0.65}},
                    "usage": {"input_tokens": 111, "output_tokens": 0},
                },
            )
        if request.url.path.endswith("/api/chat") or request.url.path.endswith("/api/generate"):
            # Decision models reject these with 400 in real life; the bench must never call them.
            return httpx.Response(400, json={"error": "does not support chat"})
        return httpx.Response(404, json={"error": "not found"})

    async with mock_client(decision_handler) as client:
        result = await run_bench(
            base_url="http://decision.test",
            server_type="ollama",
            model="tev1:latest",
            options=BenchOptions(rounds=2, warmup=0, kind="decision"),
            client=client,
        )
    check("decision config kind", result["config"]["kind"] == "decision", str(result["config"]))
    check("decision input tokens counted", result["rounds"][0]["prompt_tokens"] == 111, str(result["rounds"][0]))
    check("decision prefill computed", result["steady"]["prefill"]["mean"] > 0, str(result["steady"]["prefill"]))
    check("decision decode is zero", result["steady"]["decode"]["mean"] == 0, str(result["steady"]["decode"]))
    check("decision ttft is absent", result["rounds"][0]["ttft_s"] is None, str(result["rounds"][0]))
    check("decision latency recorded", result["steady"]["latency"]["count"] == 2, str(result["steady"]["latency"]))
    check("decision timing is client", result["timing_source"] == "client", str(result["timing_source"]))

    print("[7] decision round error surfaces as BenchError")

    def decision_400_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "tev1:latest"}]})
        return httpx.Response(400, json={"error": "does not support chat"})

    async with mock_client(decision_400_handler) as client:
        try:
            await _run_decision_round(client, "http://decision.test", "tev1:latest", BenchOptions(kind="decision"))
            check("decision 400 raises", False, "no exception raised")
        except BenchError as exc:
            check("decision 400 raises", "HTTP 400" in str(exc), str(exc))

    print("[8] cloud streamed round carries usage -> prefill measurable")

    def cloud_stream_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags") or request.url.path.endswith("/v1/models"):
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})
        if request.url.path.endswith("/v1/chat/completions"):
            body = json.loads(request.content)
            if body.get("stream"):
                sse = (
                    'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                    'data: {"choices":[{"delta":{"content":" there"}}]}\n\n'
                    'data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":2}}\n\n'
                    'data: [DONE]\n\n'
                )
                return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={"usage": {"prompt_tokens": 100, "completion_tokens": 2}})
        return httpx.Response(404, json={"error": "not found"})

    async with mock_client(cloud_stream_handler) as client:
        result = await run_bench(
            base_url="http://cloud.test",
            server_type="lm",
            model="deepseek-flash",
            options=BenchOptions(rounds=2, warmup=0),
            headers={},
            is_cloud=True,
            client=client,
        )
    check("cloud streamed prefill > 0", result["steady"]["prefill"]["mean"] > 0, str(result["steady"]["prefill"]))
    check("cloud streamed TTFT recorded", result["rounds"][0]["ttft_s"] is not None, str(result["rounds"][0]))
    check("cloud streamed source labelled", result["timing_source"] == "client-cloud", str(result["timing_source"]))
    check("cloud streamed gen tokens from usage", result["rounds"][0]["gen_tokens"] == 2, str(result["rounds"][0]))

    print("[9] cloud stream without usage -> non-stream fallback")

    def cloud_no_usage_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/models"):
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})
        if request.url.path.endswith("/v1/chat/completions"):
            body = json.loads(request.content)
            if body.get("stream"):
                sse = (
                    'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                    'data: [DONE]\n\n'
                )
                return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "hi there"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 2},
            })
        return httpx.Response(404, json={"error": "not found"})

    async with mock_client(cloud_no_usage_handler) as client:
        result = await run_bench(
            base_url="http://cloud.test",
            server_type="lm",
            model="deepseek-flash",
            options=BenchOptions(rounds=2, warmup=0),
            headers={},
            is_cloud=True,
            client=client,
        )
    check("cloud fallback recovers gen tokens", result["rounds"][0]["gen_tokens"] == 2, str(result["rounds"][0]))
    check("cloud fallback decode > 0", result["steady"]["decode"]["mean"] > 0, str(result["steady"]["decode"]))
    check("cloud fallback source labelled", result["timing_source"] == "client-cloud", str(result["timing_source"]))

    print("[10] empty round shape")
    r = _empty_round(1.5)
    for key in ("ttft_s", "prompt_tokens", "gen_tokens", "decode_tok_s", "prefill_tok_s", "timing_source"):
        check(f"empty round has {key}", key in r, str(r))


if __name__ == "__main__":
    import asyncio

    test_kind_inference()
    test_cloud_metrics()
    test_options_kind()
    asyncio.run(_async_tests())
    print(f"\n=== Result: {_PASS} passed, {_FAIL} failed ===")
    raise SystemExit(1 if _FAIL else 0)
