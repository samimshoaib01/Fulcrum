from typing import Literal, NotRequired, TypedDict

Preference = Literal["balanced", "cost", "speed", "quality"]
Complexity = Literal["easy", "medium", "hard"]
RoutingStatus = Literal["selected", "no_eligible_models", "needs_clarification"]
DiagnosticName = Literal["health", "models", "providers"]
ExecutionStatus = Literal["completed", "failed", "no_eligible_models", "needs_clarification"]


class RoutingOptions(TypedDict, total=False):
    preference: Preference
    max_output_tokens: int
    expected_output_tokens: int
    input_tokens: int
    max_cost_usd: str
    min_quality: float
    required_capabilities: list[str]
    attachments: list[Literal["image", "audio", "file"]]
    rule_set_id: str


class GenerationOptions(RoutingOptions, total=False):
    billing_profile_id: str
    experiment_id: str
    experiment_subject_id: str


class Reason(TypedDict):
    code: str
    message: str
    rule_ids: list[str]


class Candidate(TypedDict):
    model_id: str
    provider: str
    provider_model: str
    status: Literal["selected", "fallback", "rejected"]
    reasons: list[Reason]
    rank: int | None
    expected_cost_usd: str
    reserved_cost_usd: str
    scores: dict[Complexity, dict]


class Decision(TypedDict):
    status: RoutingStatus
    selected_model_id: str | None
    fallback_model_ids: list[str]
    preference: Preference
    reasons: list[Reason]
    candidates: list[Candidate]
    rule_trace: list[dict]
    considered_levels: list[Complexity]
    ranking_level: Complexity | None
    input_tokens: int
    max_output_tokens: int


class PromptAnalysis(TypedDict):
    task_type: str
    complexity: float
    complexity_level: Complexity
    uncertainty: float
    required_capabilities: list[str]
    reasons: list[str]
    needs_clarification: bool


class Preview(TypedDict):
    analysis: PromptAnalysis
    decision: Decision
    input_tokens_source: Literal["estimate", "provided"]
    measurements_available: bool
    rule_set_id: str | None


class Usage(TypedDict):
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


class ExecutionError(TypedDict):
    kind: str
    message: str
    retryable: bool
    retry_after_seconds: float | None
    upstream_status: int | None


class Attempt(TypedDict):
    model_id: str
    provider: str
    status: Literal["completed", "failed", "skipped"]
    attempt_number: int
    elapsed_ms: int
    usage: Usage | None
    estimated_cost_usd: str | None
    error: ExecutionError | None


class Answer(TypedDict):
    text: str
    finish_reason: str
    usage: Usage | None


class Execution(TypedDict):
    status: ExecutionStatus
    served_model_id: str | None
    result: Answer | None
    attempts: list[Attempt]
    error: ExecutionError | None
    estimated_total_cost_usd: str | None


class Generation(TypedDict):
    request_id: str
    history_saved: bool
    routing: Preview
    execution: Execution
    billing_profile_id: str | None
    experiment: dict | None


class Health(TypedDict):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unavailable"]


class Model(TypedDict):
    id: str
    object: Literal["model"]
    created: int
    owned_by: str


class ProviderHealth(TypedDict):
    provider: str
    circuit: Literal["open", "closed", "half_open"]
    successful_attempts: int
    failed_attempts: int
    consecutive_failures: int
    last_error: str | None
    retry_after_seconds: float | None
    probe_in_flight: bool


class TextPart(TypedDict):
    type: Literal["text"]
    text: str


class ChatMessage(TypedDict):
    role: Literal["developer", "system", "user", "assistant"]
    content: str | list[TextPart]


class ChatOptions(TypedDict, total=False):
    model: str
    max_completion_tokens: int
    temperature: float
    top_p: float


class ChatUsage(TypedDict):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatDelta(TypedDict, total=False):
    role: Literal["assistant"]
    content: str


class ChunkChoice(TypedDict):
    index: int
    delta: ChatDelta
    finish_reason: Literal["stop", "length"] | None


class ChatChunk(TypedDict):
    id: str
    object: Literal["chat.completion.chunk"]
    model: str
    created: int
    choices: list[ChunkChoice]
    usage: NotRequired[ChatUsage | None]


class ChatChoice(TypedDict):
    index: int
    message: ChatMessage
    finish_reason: Literal["stop", "length"]


class ChatCompletion(TypedDict):
    id: str
    object: Literal["chat.completion"]
    model: str
    created: int
    choices: list[ChatChoice]
    usage: NotRequired[ChatUsage]


class Diagnostic(TypedDict):
    name: DiagnosticName
    ok: bool
    data: NotRequired[Health | list[Model] | list[ProviderHealth]]
    error: NotRequired[str]
    status_code: NotRequired[int | None]
