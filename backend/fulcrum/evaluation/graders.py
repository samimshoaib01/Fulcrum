import re
import subprocess
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from .datasets import Case


def _number(value: str) -> Decimal | None:
    cleaned = value.strip().removeprefix("$").removesuffix(".")
    if not re.fullmatch(r"[+-]?(?:(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?|\.\d+)", cleaned):
        return None
    try:
        return Decimal(cleaned.replace(",", ""))
    except InvalidOperation:
        return None


def gsm8k_grade(case: Case, answer: str) -> str:
    lines = answer.strip().splitlines()
    if not lines:
        return "malformed"
    final = lines[-1].strip().removeprefix("####").strip()
    value = _number(final)
    if value is None:
        return "malformed"
    return "pass" if value == _number(case.target) else "incorrect"


def mmlu_grade(case: Case, answer: str) -> str:
    lines = answer.strip().splitlines()
    match = re.fullmatch(r"(?:answer\s*:\s*)?\(?([A-D])\)?[.)]?", lines[-1].strip(), re.I) if lines else None
    if match is None:
        return "malformed"
    return "pass" if match[1].upper() == case.target else "incorrect"


class HumanEvalGrader:
    def __init__(self, image: str, *, timeout: float = 10) -> None:
        self._image = image
        self._timeout = timeout

    def check_environment(self) -> None:
        result = subprocess.run(["docker", "image", "inspect", self._image], capture_output=True, timeout=10)
        if result.returncode != 0:
            raise RuntimeError(f"HumanEval requires a running Docker daemon and a local {self._image} image")

    def __call__(self, case: Case, answer: str) -> str:
        fenced = re.fullmatch(r"\s*```(?:python|py)?\n(.*?)\n```\s*", answer, re.S | re.I)
        completion = fenced[1] if fenced else answer
        if not completion.strip():
            return "malformed"
        # Some models repeat the full function. Apply the same extraction to all arms.
        declaration = re.compile(rf"^def\s+{re.escape(case.entry_point)}\s*\(", re.M)
        code = completion if declaration.search(completion) else case.code_prefix + completion
        source = f"{code}\n\n{case.tests}\n\ncheck({case.entry_point})\n"
        name = f"fulcrum-eval-{uuid4().hex}"
        args = [
            "docker", "run", "--rm", "--name", name, "--pull=never", "--interactive", "--network=none",
            "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m", "--user", "65534:65534",
            "--cap-drop=ALL", "--security-opt", "no-new-privileges", "--pids-limit", "32",
            "--memory", "128m", "--cpus", "1", "--log-driver", "none", "--entrypoint", "python",
            self._image, "-I", "-B", "-c",
        ]
        try:
            # Use a distinct exit code to distinguish a completed test from sys.exit(0).
            wrapped = (
                "import os,resource,sys\n"
                "resource.setrlimit(resource.RLIMIT_CPU, (4, 5))\n"
                "try:\n"
                "    exec(compile(sys.stdin.read(), '<completion>', 'exec'), {})\n"
                "except BaseException:\n"
                "    os._exit(1)\n"
                "os._exit(42)\n"
            )
            result = subprocess.run(
                [*args, wrapped], input=source, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                text=True, timeout=self._timeout,
            )
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
            return "grading_timeout"
        if result.returncode in {125, 126, 127}:
            raise RuntimeError("Docker could not start the HumanEval worker")
        if result.returncode == 152:  # 128 + SIGXCPU on Linux
            return "grading_timeout"
        if result.returncode in {137, 153}:  # Forced kill or file-size resource limit
            return "grading_resource_limit"
        return "pass" if result.returncode == 42 else "incorrect"
