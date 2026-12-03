"""Minimal provider-neutral OpenAI-compatible chat-completions client."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional
from urllib.parse import urlsplit


class ProviderRequestError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False, status: Optional[int] = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


class OpenAICompatibleProvider:
    def __init__(self, config: Dict[str, Any], timeout: float = 120.0):
        self.config = config
        self.timeout = max(5.0, min(float(timeout), 300.0))

    def chat(self, *, model: str, messages: list[Dict[str, Any]],
             tools: Optional[list[Dict[str, Any]]] = None,
             temperature: float = 0.2) -> Dict[str, Any]:
        base = str(self.config["base_url"]).rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
            # Explicitly local model servers are allowed over loopback only.
            url = base if base.endswith("/chat/completions") else base + "/chat/completions"
            from server import NoRedirect
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
        else:
            # Reuse the local proxy's DNS/IP validation and pinned HTTPS
            # transport so provider hostnames cannot redirect into private networks.
            from server import OPENER, validate_target
            parts, host, port, prefix = validate_target(base)
            target_path = (prefix + "/chat/completions") or "/chat/completions"
            url = f"https://{host}" + (f":{port}" if port != 443 else "") + target_path
            opener = OPENER
        body: Dict[str, Any] = {
            "model": model or self.config.get("model"),
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": "Bearer " + str(self.config["api_key"]),
        }
        custom_name = str(self.config.get("custom_header") or "").strip()
        custom_value = str(self.config.get("custom_header_value") or "")
        if custom_name and custom_value:
            headers[custom_name] = custom_value
        request = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        try:
            with opener.open(request, timeout=self.timeout) as response:
                raw = response.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    raise ProviderRequestError("Provider response exceeded the 16 MB limit.")
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            retryable = status in (408, 409, 425, 429) or status >= 500
            # Do not include provider response bodies; they may echo credentials.
            raise ProviderRequestError(
                f"Provider request failed with HTTP {status}.",
                retryable=retryable, status=status,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderRequestError("Provider connection failed or timed out.", retryable=True) from None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ProviderRequestError("Provider returned invalid JSON.") from None
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
            raise ProviderRequestError("Provider response did not contain a chat completion.")
        message = data["choices"][0].get("message")
        if not isinstance(message, dict):
            raise ProviderRequestError("Provider response did not contain an assistant message.")
        return message
