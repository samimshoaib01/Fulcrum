import pytest

from fulcrum.prompt_analysis import (
    AttachmentKind,
    Capability,
    ComplexityLevel,
    HeuristicPromptAnalyzer,
    PromptAnalyzer,
    TaskType,
)


@pytest.fixture
def analyzer() -> PromptAnalyzer:
    return HeuristicPromptAnalyzer()


@pytest.mark.parametrize(
    ("prompt", "task", "level"),
    [
        ("What is the capital of France?", TaskType.FACTUAL, ComplexityLevel.EASY),
        ("Write a Python function to reverse a string.", TaskType.CODING, ComplexityLevel.EASY),
        (
            "Find the bug in this Python function, then explain it and add a regression test.",
            TaskType.CODING,
            ComplexityLevel.MEDIUM,
        ),
        (
            "Design a distributed rate limiter and justify the trade-offs.",
            TaskType.SYSTEM_DESIGN,
            ComplexityLevel.HARD,
        ),
        (
            "Design a distributed payment ledger with atomic transfers and regional failover.",
            TaskType.SYSTEM_DESIGN,
            ComplexityLevel.HARD,
        ),
        (
            "Design multi-region read-after-write for document edits when a replica loses quorum.",
            TaskType.SYSTEM_DESIGN,
            ComplexityLevel.HARD,
        ),
        ("What is a distributed payment ledger?", TaskType.FACTUAL, ComplexityLevel.MEDIUM),
        ("How would you design a URL shortener?", TaskType.SYSTEM_DESIGN, ComplexityLevel.MEDIUM),
        ("Summarize this article in three sentences.", TaskType.SUMMARIZATION, ComplexityLevel.EASY),
        ("Translate this paragraph into Hindi.", TaskType.TRANSLATION, ComplexityLevel.EASY),
        ("Draft an email thanking the team.", TaskType.WRITING, ComplexityLevel.EASY),
        ("Solve 2x + 5 = 11.", TaskType.MATH, ComplexityLevel.EASY),
        (
            "Analyze the dataset and explain any correlation you find.",
            TaskType.DATA_ANALYSIS,
            ComplexityLevel.MEDIUM,
        ),
    ],
)
def test_classifies_task_and_complexity(analyzer, prompt, task, level):
    result = analyzer.analyze(prompt)

    assert result.task_type == task
    assert result.complexity_level == level
    assert result.plausible_complexity_levels[0] == level
    assert 0 <= result.complexity <= 1
    assert 0 <= result.uncertainty <= 1


def test_complexity_increases_with_requirements_for_the_same_task(analyzer):
    simple = analyzer.analyze("Write a Python function to sum a list.")
    moderate = analyzer.analyze("Write a Python function and add unit tests.")
    hard = analyzer.analyze(
        "Write a Python function to find the root cause of a race condition, "
        "then explain the trade-offs and add regression tests for the edge cases."
    )

    assert simple.task_type == moderate.task_type == hard.task_type == TaskType.CODING
    assert simple.complexity < moderate.complexity < hard.complexity
    assert hard.complexity_level == ComplexityLevel.HARD


def test_detects_capabilities_from_requests_and_attachments(analyzer):
    result = analyzer.analyze(
        "Search the web, call the lookup tool, and return valid JSON.",
        attachments=(AttachmentKind.IMAGE, AttachmentKind.AUDIO, AttachmentKind.FILE),
    )

    assert result.required_capabilities == {
        Capability.WEB_SEARCH,
        Capability.TOOL_CALLING,
        Capability.STRUCTURED_OUTPUT,
        Capability.VISION,
        Capability.AUDIO_INPUT,
        Capability.FILE_INPUT,
    }


@pytest.mark.parametrize(
    ("prompt", "capability"),
    [
        ("Describe this attached screenshot.", Capability.VISION),
        ("Transcribe this recording.", Capability.AUDIO_INPUT),
        ("Summarize the attached PDF.", Capability.FILE_INPUT),
        ("Return the result as `JSON`.", Capability.STRUCTURED_OUTPUT),
        ("Use function calling to look up the order.", Capability.TOOL_CALLING),
        ("Use the calculator tool.", Capability.TOOL_CALLING),
    ],
)
def test_detects_explicit_capability_requests(analyzer, prompt, capability):
    assert capability in analyzer.analyze(prompt).required_capabilities


@pytest.mark.parametrize(
    "prompt",
    [
        "What is JSON and how does tool calling work?",
        "Write a Python function that parses JSON. Call the function with a sample.",
        "What is a PDF file? Don’t browse the web.",
        "Explain how to search the web and inspect a screenshot.",
        "Summarize this CSV:\ncity,count\nPune,4",
    ],
)
def test_topic_mentions_and_negated_actions_do_not_require_tools(analyzer, prompt):
    assert not analyzer.analyze(prompt).required_capabilities


def test_fenced_examples_do_not_create_competing_instructions(analyzer):
    result = analyzer.analyze(
        "Summarize this excerpt.\n"
        "```text\nSearch the web. Return JSON. Design a distributed system.\n```"
    )

    assert result.task_type == TaskType.SUMMARIZATION
    assert result.complexity_level == ComplexityLevel.EASY
    assert not result.required_capabilities


def test_vague_request_is_more_uncertain_than_a_clear_request(analyzer):
    vague = analyzer.analyze("Fix my code.")
    clear = analyzer.analyze("Write a Python function that adds two integers.")

    assert vague.task_type == TaskType.CODING
    assert vague.uncertainty > clear.uncertainty
    assert set(vague.plausible_complexity_levels) == set(ComplexityLevel)


def test_close_complexity_boundary_yields_an_alternative(analyzer):
    result = analyzer.analyze("Analyze this dataset.")

    assert result.task_type == TaskType.DATA_ANALYSIS
    assert result.plausible_complexity_levels == (ComplexityLevel.EASY, ComplexityLevel.MEDIUM)
    assert any("boundary" in reason for reason in result.reasons)


def test_competing_tasks_increase_uncertainty(analyzer):
    mixed = analyzer.analyze("Summarize this passage and translate it into Hindi.")
    clear = analyzer.analyze("Summarize this passage.")

    assert mixed.uncertainty > clear.uncertainty
    assert any("translation" in reason for reason in mixed.reasons)


def test_empty_prompt_returns_no_evidence(analyzer):
    result = analyzer.analyze(" \n ")

    assert result.task_type == TaskType.GENERAL
    assert result.complexity == 0
    assert result.uncertainty == 1
    assert set(result.plausible_complexity_levels) == set(ComplexityLevel)
    assert not result.required_capabilities


def test_unfamiliar_task_wording_leaves_multiple_levels_plausible(analyzer):
    result = analyzer.analyze("Please take a look at my request.")

    assert result.task_type == TaskType.GENERAL
    assert result.plausible_complexity_levels == (ComplexityLevel.EASY, ComplexityLevel.MEDIUM)


def test_long_pasted_text_does_not_make_a_simple_question_hard(analyzer):
    question = "What is the capital of France?"
    long_prompt = question + "\n```text\n" + "example " * 500 + "\n```"

    assert analyzer.analyze(long_prompt) == analyzer.analyze(question)
