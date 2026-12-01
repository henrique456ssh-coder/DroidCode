from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from uuid import uuid4

import httpx

from ..config import Config
from .base import Provider, ProviderError, Reply, Usage


def usage_from(data: dict | None) -> Usage:
    data = data or {}
    cost = data.get("cost")
    return Usage(
        int(data.get("prompt_tokens") or data.get("input_tokens") or 0),
        int(data.get("completion_tokens") or data.get("output_tokens") or 0),
        float(cost) if type(cost) in (int, float) and 0 <= cost < float("inf") else None,
    )


def retry_delay(response: httpx.Response | None, attempt: int) -> float:
    value = response.headers.get("Retry-After") if response is not None else None
    if value:
        try:
            return min(20.0, max(0.0, float(value)))
        except ValueError:
            try:
                seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
                return min(20.0, max(0.0, seconds))
            except (ValueError, TypeError, OverflowError):
                pass
    return 0.75 * (2 ** attempt)


def patch_vendor(target: dict, change: dict) -> None:
    for key, value in change.items():
        if value is None:
            continue
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            patch_vendor(target[key], value)
        elif isinstance(value, list) and isinstance(target.get(key), list):
            entries = target[key]
            for entry in value:
                index = entry.get("index") if isinstance(entry, dict) else None
                if type(index) is int and index >= 0:
                    match = next((item for item in entries
                                  if isinstance(item, dict) and item.get("index") == index), None)
                    if match is not None:
                        previous_text = match.get("text")
                        patch_vendor(match, entry)
                        if isinstance(previous_text, str) and isinstance(entry.get("text"), str):
                            match["text"] = previous_text + entry["text"]
                        continue
                if entry not in entries:
                    entries.append(entry)
        else:
            target[key] = value


class OpenAICompatible(Provider):
    def __init__(self, config: Config, client: httpx.Client | None = None):
        self.model = config.model
        url = config.base_url.rstrip("/")
        self.endpoint = url if url.endswith("/chat/completions") else url + "/chat/completions"
        self.use_usage = config.stream_usage
        self.api_key = config.api_key
        self.client = client if client is not None else httpx.Client(
            timeout=httpx.Timeout(config.request_timeout, connect=min(15, config.request_timeout)),
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self.client.close()

    def stream_chat(self, messages, tools, on_text) -> Reply:
        headers = {"Accept": "text/event-stream"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {"model": self.model, "messages": messages, "stream": True}
        if tools:
            payload["tools"] = tools
        if self.use_usage:
            payload["stream_options"] = {"include_usage": True}

        visible = False

        def emit(chunk: str) -> None:
            nonlocal visible
            if chunk:
                visible = True
                on_text(chunk)

        for attempt in range(4):
            response = None
            try:
                with self.client.stream("POST", self.endpoint, json=payload, headers=headers) as response:
                    if response.is_error or response.is_redirect:
                        if response.status_code == 400 and "stream_options" in payload:
                            error = next(response.iter_bytes(chunk_size=4096), b"")
                            if b"stream_options" in error.lower() or b"include_usage" in error.lower():
                                del payload["stream_options"]
                                self.use_usage = False
                                continue
                        response.raise_for_status()
                    if "application/json" in response.headers.get("content-type", "").lower():
                        reply = self._from_json(response.json() if response.is_closed else
                                                json.loads(response.read()))
                        emit(reply.message.get("content") or "")
                        return reply
                    return self._from_sse(response, emit)
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if attempt == 3 or (status != 429 and not 500 <= status <= 599):
                    hint = " Confira a chave e o modelo." if status in (401, 403, 404) else ""
                    raise ProviderError(f"Provedor retornou HTTP {status}.{hint}") from error
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as error:
                if visible or attempt == 3:
                    raise ProviderError(f"Conexão com o provedor interrompida ({type(error).__name__}).") from error
            except (KeyError, TypeError, ValueError, AttributeError) as error:
                raise ProviderError("Resposta inválida do provedor.") from error
            time.sleep(retry_delay(response, attempt))
        raise ProviderError("Tentativas de conexão esgotadas.")

    @staticmethod
    def _from_json(body: dict) -> Reply:
        if body.get("error") or not body.get("choices"):
            raise ProviderError("Provedor retornou erro ou uma resposta sem escolhas.")
        choice = body["choices"][0]
        message = dict(choice["message"], role="assistant")
        return Reply(message, usage_from(body.get("usage")), choice.get("finish_reason") or "")

    @staticmethod
    def _from_sse(response: httpx.Response, emit) -> Reply:
        chunks: list[str] = []
        calls: dict[int, dict] = {}
        vendor: dict = {}
        usage = Usage()
        finish = ""
        completed = False
        event: list[str] = []

        def consume(data: str) -> bool:
            nonlocal usage, finish
            if data == "[DONE]":
                return True
            packet = json.loads(data)
            if packet.get("error"):
                raise ProviderError("Provedor encerrou o stream com erro.")
            if packet.get("usage"):
                usage = usage_from(packet["usage"])
            choices = packet.get("choices")
            if not choices:
                return False
            choice = choices[0]
            finish = choice.get("finish_reason") or finish
            delta = choice.get("delta") or choice.get("message") or {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                chunks.append(content)
                emit(content)
            patch_vendor(vendor, {key: delta[key] for key in ("reasoning_details", "extra_content")
                                  if key in delta})
            for position, fragment in enumerate(delta.get("tool_calls") or []):
                index = fragment.get("index", position)
                call = calls.setdefault(index, {
                    "id": "", "type": "function", "function": {"name": "", "arguments": ""},
                })
                if fragment.get("id"):
                    call["id"] = fragment["id"]
                function = fragment.get("function") or {}
                for field in ("name", "arguments"):
                    if isinstance(function.get(field), str):
                        call["function"][field] += function[field]
                patch_vendor(call, {key: value for key, value in fragment.items()
                                    if key not in ("index", "id", "type", "function")})
            return False

        for line in response.iter_lines():
            if line.startswith("data:"):
                event.append(line[5:].lstrip(" "))
            elif not line and event:
                completed = consume("\n".join(event))
                event.clear()
                if completed:
                    break
        if event:
            completed = consume("\n".join(event))
        if not (finish or completed):
            raise ProviderError("O stream terminou antes de completar a resposta.")
        if finish in ("error", "content_filter"):
            raise ProviderError(f"Provedor bloqueou ou interrompeu a resposta ({finish}).")
        message = {"role": "assistant", "content": "".join(chunks) or None, **vendor}
        if calls:
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
            for call in message["tool_calls"]:
                if not call["id"]:
                    call["id"] = "call_" + uuid4().hex
        return Reply(message, usage, finish)
