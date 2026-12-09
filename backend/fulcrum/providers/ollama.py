from typing import Any, Literal

import httpx2
from pydantic import BaseModel, StrictStr


class _ChatMessage(BaseModel):
    content: StrictStr


class _ChatResponse(BaseModel):
    done: Literal[True]
    message: _ChatMessage


class OllamaChatClient:
    """Small adapter for non-streaming, schema-constrained Ollama chat."""

    def __init__(
        self,
        http_client: httpx2.Client,
        *,
        endpoint: str,
        model: str,
        timeout_seconds: float,
        api_key: str | None = None,
    ) -> None:
        self._http_client = http_client
        self._chat_url = f"{endpoint.rstrip('/')}/api/chat"
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def classify(self, *, system: str, content: str, schema: dict[str, Any]) -> str:
        response = self._http_client.post(
            self._chat_url,
            headers=self._headers,
            timeout=self._timeout_seconds,
            json={
                "model": self._model,
                "stream": False,
                "think": False,
                "format": schema,
                "options": {"temperature": 0, "num_predict": 96},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
            },
        )
        response.raise_for_status()
        return _ChatResponse.model_validate_json(response.content).message.content
