"""Optional local Ollama integration. No cloud fallback is performed."""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class LocalAIError(RuntimeError):
    pass


class OllamaClient:
    def __init__(self, base_url: str = "http://127.0.0.1:11434", timeout: int = 120):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, path: str, payload: dict | None = None) -> dict:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="GET" if payload is None else "POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise LocalAIError(f"Local AI service is unavailable: {exc}") from exc

    def models(self) -> list[str]:
        result = self._request("/api/tags")
        return [item.get("name", "") for item in result.get("models", []) if item.get("name")]

    def generate(self, model: str, prompt: str, system: str = "") -> str:
        if not model.strip():
            raise LocalAIError("Choose a local model in Settings first.")
        result = self._request("/api/generate", {
            "model": model,
            "prompt": prompt,
            "system": system,
            "stream": False,
        })
        return result.get("response", "").strip()
