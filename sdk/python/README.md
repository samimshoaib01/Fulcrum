# Fulcrum Python SDK and CLI

Install from this directory with `python -m pip install .` and set `FULCRUM_BASE_URL` to the workspace URL shown on the **API keys** page. Set `FULCRUM_API_KEY` to the workspace secret. The client accepts the displayed `/v1` suffix or the workspace URL without it.

```python
from fulcrum_sdk import Fulcrum

with Fulcrum() as client:
    print(client.preview("What is the capital of France?", preference="cost")["decision"])
    answer = client.generate("What is the capital of France?")
    print(answer["execution"]["result"])
    print(client.diagnostics())
```

```bash
fulcrum generate "What is the capital of France?"
fulcrum generate "Tell me a joke" --stream
fulcrum preview "Design a distributed cache" --preference quality --json
fulcrum diagnostics
```

Use `generate` scope for generation and previews, and `models:read` for model discovery and provider diagnostics. API errors include the HTTP status, response body, request ID, and `Retry-After` header when available. Calls leave retries to the caller. See the repository README for streaming examples and local test commands.
