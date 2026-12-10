from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fulcrum.prompt_analysis.types import Capability

from .types import ErrorKind, GenerationRequest, GenerationResult, ProviderError, TextSink, TokenUsage, estimate_text_tokens


class MockProvider:
    capabilities: frozenset[Capability] = frozenset()

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        prompt = next((message.content for message in reversed(request.messages) if message.role == "user"), None)
        if prompt is None:
            raise ProviderError(ErrorKind.INVALID_REQUEST)
        reply = f"Mock response for {prompt}"
        output = reply.encode("utf-8")[:request.max_output_tokens * 4].decode("utf-8", errors="ignore")
        input_tokens = sum(estimate_text_tokens(message.content) for message in request.messages)
        output_tokens = estimate_text_tokens(output)
        return GenerationResult(
            output, "stop" if output == reply else "length",
            TokenUsage(input_tokens, output_tokens, input_tokens + output_tokens),
        )


    async def stream(self, request: GenerationRequest, emit: TextSink) -> GenerationResult:
        result = await self.generate(request)
        for i in range(0, len(result.text), 12):
            await emit(result.text[i:i + 12])
        return result
