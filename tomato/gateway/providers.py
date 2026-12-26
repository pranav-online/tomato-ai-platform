"""Calls to OpenAI-compatible providers."""
import asyncio
import copy
import json
import logging

import aiohttp
import orjson

from ..common.config import Model, settings
from .errors import ProviderError

log = logging.getLogger("tomato.providers")
_session: aiohttp.ClientSession | None = None

# Fields we accept and forward. Anything else (our own extensions, typos) is not sent upstream.
FORWARD = {"temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "seed", "presence_penalty", "frequency_penalty",
           "tools", "tool_choice", "parallel_tool_calls", "response_format", "reasoning_effort", "n", "logprobs", "top_logprobs", "user"}
_MESSAGE_FIELDS = {"role", "content", "name", "tool_calls", "tool_call_id"}


def session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=0, keepalive_timeout=60, ttl_dns_cache=300),
            read_bufsize=2 ** 20, trust_env=True,
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=settings.connect_timeout))
    return _session


async def close():
    if _session and not _session.closed:
        await _session.close()


def _messages(m: Model, messages: list[dict]) -> list[dict]:
    out = []
    for msg in messages:
        msg = {k: v for k, v in msg.items() if k in _MESSAGE_FIELDS}
        if msg.get("role") == "developer":
            msg["role"] = "system"
        if msg.get("tool_calls"):
            calls = copy.deepcopy(msg["tool_calls"])
            for i, c in enumerate(calls):
                extra = c.pop("extra_content", None)
                c.pop("index", None)
                if m.thought_signatures and i == 0:
                    # Gemini 3+ rejects tool history without a signature. A call made by another provider
                    # before a fallback has none, so send the placeholder Google defines for this case.
                    c["extra_content"] = extra or {"google": {"thought_signature": "skip_thought_signature_validator"}}
            msg["tool_calls"] = calls
        out.append(msg)
    return out


def _schema_hint(rf: dict) -> str:
    return ("Reply with one JSON object only: no prose and no code fences. It must validate against this JSON Schema:\n"
            + json.dumps(rf["json_schema"].get("schema", {}), ensure_ascii=False))


def build_payload(m: Model, body: dict, messages: list[dict], stream: bool) -> dict:
    p = {**m.defaults, **{k: v for k, v in body.items() if k in FORWARD and v is not None}}
    p["model"], p["messages"] = m.upstream, _messages(m, messages)
    rf = p.get("response_format")
    if isinstance(rf, dict) and rf.get("type") == "json_schema":
        p["messages"] = [{"role": "system", "content": _schema_hint(rf)}] + p["messages"]
        # Sent as plain JSON mode plus the schema in the prompt: providers support different subsets of JSON
        # Schema and reject the rest with a 400. The gateway validates the full schema itself.
        p["response_format"] = {"type": "json_object"}
    if p.get("response_format", {}).get("type") == "text":
        del p["response_format"]
    if p.get("response_format") and p.get("tools"):
        del p["response_format"]      # JSON mode and tools together are rejected by some providers; the hint stays
    if m.reasoning_headroom:
        # Reasoning tokens count against the limit. Without headroom a small max_tokens returns empty text.
        for k in ("max_tokens", "max_completion_tokens"):
            if p.get(k):
                p[k] += m.reasoning_headroom
    p.pop("user", None)
    p["stream"] = stream
    if stream:
        p["stream_options"] = {"include_usage": True}
    return p


def _retry_after(headers) -> float | None:
    try:
        return float(headers.get("retry-after", ""))
    except ValueError:
        return None


async def _raise_for(resp: aiohttp.ClientResponse):
    text = (await resp.text())[:500]
    try:
        err = orjson.loads(text)
        err = err[0] if isinstance(err, list) else err
        text = err.get("error", {}).get("message", text) if isinstance(err.get("error"), dict) else text
    except Exception:
        pass
    s = resp.status
    if s == 429 or s == 413:
        raise ProviderError("rate_limit", text, s, _retry_after(resp.headers))
    if s in (401, 402, 403, 404):
        raise ProviderError("auth", text, s)
    if s >= 500 or s == 408:
        raise ProviderError("server", text, s)
    raise ProviderError("bad_request", text, s)


class Upstream:
    """One attempt at one model."""

    def __init__(self, m: Model, payload: dict, chaos: bool):
        self.m, self.payload, self.chaos = m, payload, chaos

    async def _open(self):
        if self.chaos:
            raise ProviderError("server", "simulated failure (X-Tomato-Chaos)", 503)
        try:
            return await session().post(
                f"{self.m.base_url}/chat/completions", data=orjson.dumps(self.payload),
                headers={"authorization": f"Bearer {self.m.api_key}", "content-type": "application/json"})
        except asyncio.TimeoutError as e:
            raise ProviderError("timeout", "connection timed out") from e
        except aiohttp.ClientError as e:
            raise ProviderError("connect", f"connection failed ({type(e).__name__})") from e

    async def complete(self, timeout: float) -> dict:
        try:
            async with asyncio.timeout(timeout):
                resp = await self._open()
                async with resp:
                    if resp.status != 200:
                        await _raise_for(resp)
                    data = orjson.loads(await resp.read())
        except TimeoutError as e:
            raise ProviderError("timeout", f"no answer in {timeout:.0f}s") from e
        except aiohttp.ClientError as e:
            raise ProviderError("connect", f"connection dropped ({type(e).__name__})") from e
        except orjson.JSONDecodeError as e:
            raise ProviderError("server", "invalid JSON from provider") from e
        if not isinstance(data, dict) or not data.get("choices"):
            raise ProviderError("server", "empty response from provider")
        return data

    async def stream(self, first_timeout: float):
        """Async generator of parsed chunks. Raises ProviderError on any failure."""
        resp = None
        try:
            async with asyncio.timeout(first_timeout):
                resp = await self._open()
                if resp.status != 200:
                    await _raise_for(resp)
            it = resp.content.__aiter__()
            while True:
                async with asyncio.timeout(settings.idle_timeout):
                    try:
                        line = await it.__anext__()
                    except StopAsyncIteration:
                        # A clean end is marked by [DONE]; a socket that just closes is a dropped stream.
                        raise ProviderError("connect", "stream ended early") from None
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    return
                chunk = orjson.loads(data)
                if chunk.get("error"):
                    raise ProviderError("server", str(chunk["error"])[:300])
                yield chunk
        except TimeoutError as e:
            raise ProviderError("timeout", "provider stopped responding") from e
        except aiohttp.ClientError as e:
            raise ProviderError("connect", f"connection dropped ({type(e).__name__})") from e
        except (orjson.JSONDecodeError, ValueError) as e:
            raise ProviderError("server", "malformed stream from provider") from e
        finally:
            if resp is not None:
                resp.close() if not resp.content.at_eof() else resp.release()
