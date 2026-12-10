# Fulcrum TypeScript SDK

From this directory, run `npm ci` and `npm pack`. Install the generated tarball in your Node.js project with `npm install /path/to/fulcrum-router-sdk-0.1.0.tgz`.

```typescript
import { Fulcrum } from "@fulcrum-router/sdk";

const client = new Fulcrum({
  baseUrl: process.env.FULCRUM_BASE_URL!,
  apiKey: process.env.FULCRUM_API_KEY!,
});

const preview = await client.preview("What is the capital of France?", { preference: "cost" });
console.log(preview.decision.selected_model_id);
const result = await client.generate("What is the capital of France?");
console.log(result.execution.result?.text);
console.log(await client.diagnostics());
```

Copy the base URL from **API keys**. Use `generate` scope for generation and previews, and `models:read` for model discovery and provider diagnostics. `FulcrumError` exposes the HTTP status, response body, request ID, and `retryAfter` when available. Request methods accept an optional abort signal and leave retries to the caller. Keep the workspace key in server-side code.

```typescript
for await (const chunk of client.streamChat([{ role: "user", content: "Tell me a joke" }])) {
  process.stdout.write(chunk.choices[0]?.delta.content ?? "");
}
```
