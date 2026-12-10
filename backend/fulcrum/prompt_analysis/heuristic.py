import re

from .types import (
    AttachmentKind,
    Capability,
    ComplexityLevel,
    PromptAnalysis,
    TaskType,
)


# A direct request gets more weight than a topic or a related term.
_TASK_RULES = {
    TaskType.CODING: (
        (3, r"\b(?:debug|refactor|unit tests?|regression tests?|stack trace)\b"),
        (3, r"\b(?:write|fix|review|create|implement|find the bug in)\b[^.?!\n]{0,55}"
            r"\b(?:code|function|script|class|query|bug)\b"),
        (1, r"\b(?:python|typescript|javascript|sql|code|traceback|compile)\b"),
    ),
    TaskType.SYSTEM_DESIGN: (
        (4, r"\b(?:system design|design (?:a |an |the |our )?\b[^.?!\n]{0,60}"
            r"\b(?:system|service|architecture|platform|pipeline|ledger|read-after-write|rate limiter|url shortener)|"
            r"propose an architecture)\b"),
        (1, r"\b(?:sharding|replication|distributed systems?|load balancing|failover)\b"),
    ),
    TaskType.DATA_ANALYSIS: (
        (3, r"\b(?:analy[sz]e|compare|plot|aggregate)\b[^.?!\n]{0,50}"
            r"\b(?:data|dataset|spreadsheet|csv|metrics|survey results|chart)\b"),
        (2, r"\b(?:correlation|trend analysis|statistical significance)\b"),
    ),
    TaskType.MATH: (
        (3, r"\b(?:calculate|compute|solve|prove|derive|factor)\b"),
        (2, r"\b(?:equation|integral|derivative|theorem|probability)\b"),
        (3, r"\d\s*(?:[+*/×÷=]|-(?=\s))\s*\d"),
    ),
    TaskType.SUMMARIZATION: (
        (4, r"\b(?:summari[sz]e|give (?:me )?a summary|tl;?dr|recap|condense)\b"),
    ),
    TaskType.TRANSLATION: (
        (4, r"\b(?:translate|provide a translation)\b"),
    ),
    TaskType.WRITING: (
        (4, r"\b(?:write|draft|compose|rewrite|edit)\b[^.?!\n]{0,55}"
            r"\b(?:email|essay|article|story|letter|post|proposal|poem|paragraph)\b"),
        (3, r"\b(?:proofread|brainstorm|paraphrase)\b"),
    ),
    TaskType.FACTUAL: (
        (2, r"\b(?:what|who|when|where|which)\s+(?:is|are|was|were|did|does|has|had)\b"
            r"|\b(?:define|tell me about|explain)\b"),
    ),
}

_BASE_COMPLEXITY = {
    TaskType.CODING: 0.29,
    TaskType.SYSTEM_DESIGN: 0.48,
    TaskType.DATA_ANALYSIS: 0.33,
    TaskType.MATH: 0.22,
    TaskType.SUMMARIZATION: 0.19,
    TaskType.TRANSLATION: 0.18,
    TaskType.WRITING: 0.22,
    TaskType.FACTUAL: 0.12,
    TaskType.GENERAL: 0.22,
}

_COMPLEXITY_RULES = (
    (0.22, "Architecture or advanced reasoning",
     r"\b(?:distributed|sharding|replication|formal proof|prove|derive|root cause)\b"),
    (0.15, "Trade-offs or operational constraints",
     r"\b(?:trade[ -]offs?|latency budget|fault tolerance|high availability|"
     r"backward compatibility|rollback|migration|race condition|concurrency)\b"),
    (0.12, "Validation or edge cases",
     r"\b(?:unit tests?|regression tests?|edge cases?|validate|validation)\b"),
    (0.10, "Multiple requested steps",
     r"\b(?:and|then)\s+(?:explain|compare|justify|recommend|summari[sz]e|"
     r"translate|show|test|document)\b"),
)

_DISTRIBUTED_DESIGN_SIGNALS = {
    "Architecture or advanced reasoning": r"\b(?:multi-region|cross-region|quorum)\b",
    "Trade-offs or operational constraints": r"\b(?:failover|partitions?|outages?|backpressure)\b",
}

_CAPABILITY_RULES = {
    Capability.VISION: (
        r"\b(?:look at|read|inspect|describe|analy[sz]e)\s+(?:this|the|my|attached)\s+"
        r"(?:attached\s+)?(?:image|photo|screenshot)\b"
        r"|\b(?:in|from)\s+(?:this|the)\s+(?:attached\s+)?(?:image|photo|screenshot)\b"
    ),
    Capability.AUDIO_INPUT: (
        r"\b(?:listen to|transcribe|analy[sz]e)\s+(?:this|the|my|attached)\s+"
        r"(?:attached\s+)?(?:audio|recording|voice note)\b"
        r"|\b(?:in|from)\s+(?:this|the)\s+(?:attached\s+)?(?:audio|recording|voice note)\b"
    ),
    Capability.FILE_INPUT: (
        r"\b(?:read|open|inspect|summari[sz]e|analy[sz]e|in|from)\s+"
        r"(?:(?:this|the|my)\s+)?(?:attached|uploaded)\s+"
        r"(?:file|pdf|spreadsheet|document|csv)\b"
    ),
    Capability.WEB_SEARCH: (
        r"\b(?:search|browse|check)\s+(?:(?:the\s+)?(?:web|internet)|online)\b"
        r"|\b(?:look (?:this )?up|search for|verify)\b[^.?!\n]{0,70}\bonline\b"
    ),
    Capability.TOOL_CALLING: (
        r"\b(?:call|invoke|run|use)\s+(?:the\s+)?(?:\w+[- ]+){0,3}tool\b"
        r"|\b(?:use|via|with)\s+(?:tool|function) calling\b"
    ),
    Capability.STRUCTURED_OUTPUT: (
        r"\b(?:return|output|respond with|respond in|format as|give me)\s+"
        r"(?:the\s+)?(?:result\s+as\s+)?(?:only\s+)?(?:a\s+)?(?:valid\s+|strict\s+)?json\b"
        r"|\b(?:match|conform to|follow|validate against)\s+(?:this\s+|the\s+|a\s+)?"
        r"(?:json schema|schema below)\b"
    ),
}

_ATTACHMENT_CAPABILITIES = {
    AttachmentKind.IMAGE: Capability.VISION,
    AttachmentKind.AUDIO: Capability.AUDIO_INPUT,
    AttachmentKind.FILE: Capability.FILE_INPUT,
}

_FENCED_CONTENT = re.compile(r"```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)")
_CODE_FENCE = re.compile(
    r"(?im)^\s*(?:```|~~~)(?:python|py|typescript|ts|javascript|js|sql|java|"
    r"rust|go|cpp|csharp|bash)\b"
)
_NON_REQUEST_PREFIX = re.compile(
    r"(?:\b(?:do not|don't|never|without|no need to|how to|how do i|how can i)"
    r"\s+(?:please\s+)?)$"
)
_VAGUE_REQUEST = re.compile(
    r"(?:please )?(?:help(?: me)?|(?:fix|debug|review) (?:it|this|my code|the code)|"
    r"explain (?:it|this)|(?:analy[sz]e|improve) (?:it|this))[.!?]*"
)

_EASY_LIMIT = 0.34
_HARD_START = 0.67
_BOUNDARY_MARGIN = 0.07


def _complexity_level(score: float) -> ComplexityLevel:
    if score < _EASY_LIMIT:
        return ComplexityLevel.EASY
    if score < _HARD_START:
        return ComplexityLevel.MEDIUM
    return ComplexityLevel.HARD


def _nearby_complexity_levels(score: float) -> tuple[ComplexityLevel, ...]:
    return tuple(dict.fromkeys((
        _complexity_level(score),
        _complexity_level(round(score - _BOUNDARY_MARGIN, 2)),
        _complexity_level(round(score + _BOUNDARY_MARGIN, 2)),
    )))


def _requested(text: str, pattern: str) -> bool:
    return any(
        not _NON_REQUEST_PREFIX.search(text[:match.start()])
        for match in re.finditer(pattern, text)
    )


def _request_text(prompt: str) -> str:
    # Classify the request outside fenced examples or pasted source.
    return _FENCED_CONTENT.sub(" ", prompt).replace("`", "").replace("’", "'").strip()


class HeuristicPromptAnalyzer:
    """A deterministic starting point based on English request wording."""

    def analyze(
        self,
        prompt: str,
        *,
        attachments: tuple[AttachmentKind, ...] = (),
    ) -> PromptAnalysis:
        return self._analyze(prompt, attachments)

    def _analyze(
        self,
        prompt: str,
        attachments: tuple[AttachmentKind, ...],
        *,
        semantic_task: TaskType | None = None,
    ) -> PromptAnalysis:
        text = _request_text(prompt).lower()
        has_request = bool(re.search(r"[^\W_]", text))
        vague = not attachments and not _FENCED_CONTENT.search(prompt) and _VAGUE_REQUEST.fullmatch(text)
        capabilities = {_ATTACHMENT_CAPABILITIES[kind] for kind in attachments}
        capabilities.update(
            capability
            for capability, pattern in _CAPABILITY_RULES.items()
            if _requested(text, pattern)
        )

        if semantic_task is None:
            task_scores = {
                task: sum(weight for weight, pattern in rules if re.search(pattern, text))
                for task, rules in _TASK_RULES.items()
            }
            if _CODE_FENCE.search(prompt):
                task_scores[TaskType.CODING] += 1
            primary, second = sorted(task_scores, key=task_scores.__getitem__, reverse=True)[:2]
            matches = task_scores[primary]
            if matches == 0:
                primary = TaskType.GENERAL
            competing_task = task_scores[second] >= 2 and matches - task_scores[second] <= 1
        else:
            primary = semantic_task
            second = None
            matches = 0
            competing_task = False

        reasons = [f"Task type: {primary.value.replace('_', ' ')}."]
        weak_task = semantic_task is None and matches < 2

        complexity_bonus = 0.0
        for weight, reason, pattern in _COMPLEXITY_RULES:
            if primary == TaskType.SYSTEM_DESIGN and reason in _DISTRIBUTED_DESIGN_SIGNALS:
                pattern += "|" + _DISTRIBUTED_DESIGN_SIGNALS[reason]
            if re.search(pattern, text):
                complexity_bonus += weight
                reasons.append(reason + ".")

        if len(text.split()) >= 120:
            complexity_bonus += 0.04
            reasons.append("The request contains substantial instruction text.")

        complexity = round(min(1.0, _BASE_COMPLEXITY[primary] + complexity_bonus), 2)
        level = _complexity_level(complexity)
        possible_levels = [level]
        uncertainty = 0.55 if weak_task else 0.15
        if semantic_task is not None:
            uncertainty = 0.25

        if competing_task and second is not None:
            alternate_score = round(min(1.0, _BASE_COMPLEXITY[second] + complexity_bonus), 2)
            possible_levels.append(_complexity_level(alternate_score))
            uncertainty = 0.60
            reasons.append(f"Also resembles {second.value.replace('_', ' ')}.")

        nearby_levels = _nearby_complexity_levels(complexity)
        if len(nearby_levels) > 1:
            possible_levels.extend(nearby_levels)
            uncertainty = max(uncertainty, 0.45)
            reasons.append("Complexity is close to a level boundary.")

        if not has_request:
            complexity = 0.0
            level = ComplexityLevel.EASY
            possible_levels = list(ComplexityLevel)
            uncertainty = 1.0
            reasons.append("No request text to analyze.")
        elif vague:
            possible_levels.extend(ComplexityLevel)
            uncertainty = 0.90
            reasons.append("The request does not give enough detail to judge complexity.")
        elif weak_task:
            wider_margin = 0.18
            possible_levels.extend((
                _complexity_level(round(complexity - wider_margin, 2)),
                _complexity_level(round(complexity + wider_margin, 2)),
            ))
            reasons.append("Task type has weak or unfamiliar wording.")

        if capabilities:
            names = ", ".join(sorted(capability.value for capability in capabilities))
            reasons.append(f"Required capabilities: {names}.")

        plausible_levels = tuple(dict.fromkeys(possible_levels))
        return PromptAnalysis(
            task_type=primary,
            complexity=complexity,
            complexity_level=level,
            required_capabilities=frozenset(capabilities),
            uncertainty=uncertainty,
            plausible_complexity_levels=plausible_levels,
            reasons=tuple(reasons),
            needs_task_refinement=has_request and not vague and (weak_task or competing_task),
            needs_complexity_refinement=has_request and not vague and len(plausible_levels) > 1,
            needs_clarification=not has_request or bool(vague),
        )
