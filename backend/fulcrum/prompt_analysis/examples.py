from .types import TaskType


# Use several phrasings and subjects per task so no one topic defines a task.
TASK_EXAMPLES = {
    TaskType.CODING: (
        "Find and fix the error in this Python function.",
        "My program crashes on startup. Help me figure out why.",
        "Build a small script that renames a group of files.",
        "Show an implementation with tests I can run.",
        "This implementation gives the wrong result on empty input. Where is the bug?",
    ),
    TaskType.SYSTEM_DESIGN: (
        "Design a distributed system for reliable file uploads.",
        "Sketch the technical architecture for an app with a million users.",
        "What components would we need to build a highly available booking service?",
        "Plan how the frontend, backend, queue, and database should fit together.",
        "Recommend an infrastructure design and discuss scaling and failure modes.",
    ),
    TaskType.DATA_ANALYSIS: (
        "Analyze this spreadsheet and identify patterns in the sales numbers.",
        "Which categories in this table contributed most to the change?",
        "Compare trends in these measurements across the three groups.",
        "Explore the dataset and show the biggest outliers.",
        "Use the numbers provided to find differences by region and month.",
    ),
    TaskType.MATH: (
        "Solve this algebra problem and show your work.",
        "What is the probability of getting two heads in a row?",
        "Find the value of x that satisfies the equation.",
        "Work out the result of this calculation.",
        "Find the area of a triangle from its side lengths.",
    ),
    TaskType.SUMMARIZATION: (
        "Summarize this document in a few bullets.",
        "Give me the gist of these notes so I can catch up quickly.",
        "Pull out the main points from this article.",
        "I only have a minute. What are the key takeaways from the report below?",
        "Condense the transcript into a short recap of what happened.",
    ),
    TaskType.TRANSLATION: (
        "Translate this paragraph into Spanish.",
        "How would a native French speaker say this sentence?",
        "Put the text below into German while keeping its meaning.",
        "Give me the English equivalent of this Japanese phrase.",
        "I need an Italian version of this message.",
    ),
    TaskType.WRITING: (
        "Draft a polite email asking for a meeting.",
        "Make this paragraph sound friendly and professional.",
        "Help me phrase a message to thank the team.",
        "Come up with a catchy introduction for this article.",
        "I'd like a short poem about the ocean.",
    ),
    TaskType.FACTUAL: (
        "What is the capital of Canada?",
        "Tell me who invented the telephone.",
        "Explain what a solar eclipse is.",
        "When did the first moon landing happen?",
        "Which animal is the largest mammal?",
    ),
}
