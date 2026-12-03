"""Small local API facade for the encrypted provider vault."""
from __future__ import annotations

import threading
from typing import Any, Dict

from .credential_store import ProviderCredentialStore

_store = None
_lock = threading.RLock()


def get_store() -> ProviderCredentialStore:
    global _store
    with _lock:
        if _store is None:
            _store = ProviderCredentialStore()
        return _store


def get_provider(provider_id: str) -> Dict[str, Any]:
    return get_store().get(provider_id)


def handle(payload: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Invalid provider request.")
    action = str(payload.get("action") or "list")
    store = get_store()
    if action == "list":
        return {"ok": True, "providers": store.list()}
    if action == "save":
        provider = payload.get("provider")
        if not isinstance(provider, dict):
            raise ValueError("Provider details are required.")
        return {"ok": True, "provider": store.save(provider)}
    if action == "delete":
        provider_id = str(payload.get("provider_id") or "")
        if not provider_id:
            raise ValueError("Provider ID is required.")
        return {"ok": True, "deleted": store.delete(provider_id)}
    raise ValueError("Unknown provider action.")
