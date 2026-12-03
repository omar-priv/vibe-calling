"""Per-user encrypted provider credential storage.

Windows uses DPAPI (CryptProtectData/CryptUnprotectData) so secrets are
available to the logged-in user without storing a plaintext master key.
Non-Windows environments must inject a protector (used by tests); this
module deliberately refuses plaintext fallback storage.
"""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit


class CredentialStoreError(RuntimeError):
    pass


class DPAPIProtector:
    """Windows current-user DPAPI wrapper."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise CredentialStoreError("DPAPI provider storage is available on Windows only.")
        try:
            import win32crypt  # type: ignore
        except Exception as exc:
            raise CredentialStoreError("pywin32 is required for encrypted provider storage.") from exc
        self._win32crypt = win32crypt

    def protect(self, value: bytes) -> bytes:
        result = self._win32crypt.CryptProtectData(value, "Vibe Calling provider secret", None, None, None, 0)
        return result[1]

    def unprotect(self, value: bytes) -> bytes:
        result = self._win32crypt.CryptUnprotectData(value, None, None, None, 0)
        return result[1]


def _default_path() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    if not root:
        if os.name == "nt":
            root = str(Path.home() / "AppData" / "Local")
        else:
            root = str(Path.home() / ".local" / "share")
    return Path(root) / "Vibe Calling" / "providers.json"


def _validate_provider(data: Dict[str, Any]) -> Dict[str, Any]:
    provider_id = str(data.get("id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", provider_id):
        raise ValueError("Provider ID is invalid.")
    name = str(data.get("name") or provider_id).strip()[:100]
    base_url = str(data.get("base_url") or data.get("baseUrl") or "").strip().rstrip("/")
    parsed = urlsplit(base_url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        raise ValueError("Provider URL must use HTTPS (HTTP is allowed only for localhost providers).")
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Provider URL is invalid.")
    if not parsed.path.rstrip("/").endswith("/v1") and parsed.path not in ("", "/"):
        # Custom API prefixes are supported; reject only malformed URL structure above.
        pass
    api_key = data.get("api_key", data.get("apiKey", ""))
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("Provider API key is required.")
    model = str(data.get("model") or data.get("default_model") or data.get("defaultModel") or "").strip()
    if not model:
        raise ValueError("A default model is required.")
    custom_header = str(data.get("custom_header") or data.get("customHeader") or "").strip()
    custom_header_value = str(data.get("custom_header_value") or data.get("customHeaderValue") or "")
    if custom_header and not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,100}", custom_header):
        raise ValueError("Custom header name is invalid.")
    return {
        "id": provider_id,
        "name": name,
        "base_url": base_url,
        "model": model,
        "custom_header": custom_header,
        "api_key": api_key.strip(),
        "custom_header_value": custom_header_value,
    }


class ProviderCredentialStore:
    """Atomic JSON metadata store with encrypted secrets."""

    def __init__(self, path: Optional[Path] = None, protector: Any = None):
        self.path = Path(path) if path else _default_path()
        self._protector = protector if protector is not None else DPAPIProtector()
        self._lock = threading.RLock()

    def _read(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "providers": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CredentialStoreError("Provider vault could not be read.") from exc
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("providers"), dict):
            raise CredentialStoreError("Provider vault format is invalid.")
        return data

    def _write(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        fd, temporary = tempfile.mkstemp(prefix="providers-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            try:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            except OSError:
                pass

    def save(self, provider: Dict[str, Any]) -> Dict[str, Any]:
        clean = _validate_provider(provider)
        api_key = clean.pop("api_key")
        custom_header_value = clean.pop("custom_header_value")
        with self._lock:
            data = self._read()
            previous = data["providers"].get(clean["id"])
            previous_secrets = {}
            if previous and previous.get("encrypted_secrets"):
                try:
                    previous_secrets = json.loads(self._protector.unprotect(base64.b64decode(previous["encrypted_secrets"], validate=True)).decode("utf-8"))
                except Exception:
                    previous_secrets = {}
            if not api_key.strip():
                api_key = str(previous_secrets.get("api_key") or "")
            if not custom_header_value and clean.get("custom_header") == (previous or {}).get("custom_header"):
                custom_header_value = str(previous_secrets.get("custom_header_value") or "")
            if not api_key.strip():
                raise ValueError("Provider API key is required the first time it is saved.")
            secrets = {"api_key": api_key.strip(), "custom_header_value": custom_header_value}
            encrypted = self._protector.protect(json.dumps(secrets, ensure_ascii=False).encode("utf-8"))
            record = {**clean, "encrypted_secrets": base64.b64encode(encrypted).decode("ascii")}
            data["providers"][record["id"]] = record
            self._write(data)
        return self.public_record(record)

    def get(self, provider_id: str) -> Dict[str, Any]:
        with self._lock:
            record = self._read()["providers"].get(str(provider_id))
        if not record:
            raise CredentialStoreError("Provider is not saved in the local encrypted vault.")
        try:
            encrypted = base64.b64decode(record["encrypted_secrets"], validate=True)
            secrets = json.loads(self._protector.unprotect(encrypted).decode("utf-8"))
        except Exception as exc:
            raise CredentialStoreError("Provider credentials could not be decrypted for this Windows user.") from exc
        return {
            "id": record["id"],
            "name": record["name"],
            "base_url": record["base_url"],
            "model": record["model"],
            "custom_header": record.get("custom_header", ""),
            "api_key": secrets["api_key"],
            "custom_header_value": secrets.get("custom_header_value", ""),
        }

    def list(self) -> list[Dict[str, Any]]:
        with self._lock:
            records = list(self._read()["providers"].values())
        return [self.public_record(item) for item in records]

    def delete(self, provider_id: str) -> bool:
        with self._lock:
            data = self._read()
            existed = data["providers"].pop(str(provider_id), None) is not None
            if existed:
                self._write(data)
        return existed

    @staticmethod
    def public_record(record: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": record["id"],
            "name": record["name"],
            "base_url": record["base_url"],
            "model": record["model"],
            "custom_header": record.get("custom_header", ""),
            "has_api_key": bool(record.get("encrypted_secrets")),
            "storage": "windows-dpapi",
        }
