import argparse
import json
import sys
from typing import cast

from .client import Fulcrum, FulcrumError
from .types import GenerationOptions, ProviderHealth, RoutingOptions


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fulcrum", description="Generate text, inspect routing decisions, or diagnose a Fulcrum workspace.",
    )
    parser.add_argument("--base-url", help="Workspace base URL. Defaults to FULCRUM_BASE_URL.")
    parser.add_argument("--timeout", type=float, default=60, help="HTTP timeout in seconds.")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate", help="Generate a response.")
    preview = commands.add_parser("preview", help="Inspect a route without generating a response.")
    diagnostics = commands.add_parser("diagnostics", aliases=["doctor"], help="Check connectivity and provider status.")

    for command in (generate, preview):
        command.add_argument("prompt", help="Prompt text. Use - to read from standard input.")
        command.add_argument("--preference", choices=("balanced", "cost", "speed", "quality"))
        command.add_argument("--max-output-tokens", type=int)
        command.add_argument("--max-cost-usd")
        command.add_argument("--rule-set-id")

    for command in (generate, preview, diagnostics):
        command.add_argument("--json", action="store_true", help="Print JSON. Streaming prints one object per line.")

    generate.add_argument("--billing-profile-id")
    generate.add_argument("--stream", action="store_true", help="Stream text using the compatible chat API.")
    generate.add_argument("--model", help="Model name for --stream. Defaults to fulcrum-auto.")
    return parser


def _json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        with Fulcrum(args.base_url, timeout=args.timeout) as client:
            if args.command in ("diagnostics", "doctor"):
                checks = client.diagnostics()
                if args.json:
                    _json(checks)
                else:
                    for check in checks:
                        print(f"{check['name']}  {'ok' if check['ok'] else check['error']}")
                        if check["name"] == "providers" and check["ok"]:
                            for provider in cast(list[ProviderHealth], check["data"]):
                                print(f"  {provider['provider']}  circuit {provider['circuit']}")
                return 0 if all(check["ok"] for check in checks) else 1

            prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
            if not prompt.strip():
                parser.error("Provide a non-empty prompt.")
            routing_fields = ("preference", "max_output_tokens", "max_cost_usd", "rule_set_id")
            options = {key: getattr(args, key) for key in routing_fields if getattr(args, key) is not None}

            if args.command == "preview":
                plan = client.preview(prompt, **cast(RoutingOptions, options))
                if args.json:
                    _json(plan)
                else:
                    analysis, decision = plan["analysis"], plan["decision"]
                    print(f"{analysis['task_type']}  {analysis['complexity_level']}  {decision['status']}")
                    for reason in decision["reasons"]:
                        print(reason["message"])
                    for candidate in decision["candidates"]:
                        reasons = " · ".join(reason["message"] for reason in candidate["reasons"])
                        print(f"{candidate['model_id']}  {candidate['status']}  {reasons}")
                return 0 if plan["decision"]["status"] == "selected" else 1

            if args.stream:
                if args.billing_profile_id is not None or set(options) - {"max_output_tokens"}:
                    parser.error("--stream accepts --model and --max-output-tokens. Use native generation for routing and billing options.")
                with client.stream_chat(
                    [{"role": "user", "content": prompt}], model=args.model or "fulcrum-auto",
                    **({"max_completion_tokens": args.max_output_tokens} if args.max_output_tokens is not None else {}),
                ) as chunks:
                    for chunk in chunks:
                        if args.json:
                            _json(chunk)
                        else:
                            for choice in chunk["choices"]:
                                print(choice["delta"].get("content", ""), end="", flush=True)
                if not args.json:
                    print()
                return 0

            if args.model is not None:
                parser.error("--model requires --stream.")
            if args.billing_profile_id is not None:
                options["billing_profile_id"] = args.billing_profile_id
            result = client.generate(prompt, **cast(GenerationOptions, options))
            execution = result["execution"]
            if args.json:
                _json(result)
            elif execution["result"] is not None:
                print(execution["result"]["text"])
            else:
                print(execution["status"].replace("_", " "), file=sys.stderr)
            return 0 if execution["status"] == "completed" else 1
    except FulcrumError as error:
        if args.json and error.body is not None and not getattr(args, "stream", False):
            _json(error.body)
        status = f" (HTTP {error.status_code})" if error.status_code is not None else ""
        retry = f" Retry-After: {error.retry_after}." if error.retry_after is not None else ""
        print(f"Fulcrum{status}: {error}{retry}", file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"Fulcrum: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
