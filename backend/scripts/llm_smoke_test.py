"""Check the LLM setup with a few tiny real calls on Groq (free tier).

    uv run python -m scripts.llm_smoke_test                # JSON-mode call to each configured model
    uv run python -m scripts.llm_smoke_test --list-models  # what the Groq key can use

Every call goes through app/core/llm.py, so this also checks the JSON parsing and the
usage log line (tokens). Exits non-zero if any call fails.
"""

import argparse
import logging
import sys

from app.core import llm
from app.core.config import get_settings

_SYSTEM = 'Reply with only this JSON object: {"ok": true, "words": "<three words>"}'
_USER = "Greet a new user in three words."


def _check(label: str, model: str) -> bool:
    try:
        data = llm.complete_json(model, _SYSTEM, _USER, task="smoke_test")
    except Exception as exc:  # noqa: BLE001 - report every failure kind
        print(f"FAIL  {label:<8} {model}: {type(exc).__name__}: {exc}")
        return False
    ok = data.get("ok") is True
    print(f"{'OK  ' if ok else 'ODD '}  {label:<8} {model}: {data}")
    return ok


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    logging.basicConfig(level=logging.WARNING, format="  %(message)s")
    logging.getLogger("app.core.llm").setLevel(logging.INFO)  # show tokens per call

    parser = argparse.ArgumentParser(description="Check the Groq models the app uses.")
    parser.add_argument("--list-models", action="store_true", help="list the key's model ids")
    args = parser.parse_args()

    s = get_settings()
    if not s.GROQ_API_KEY:
        print("GROQ_API_KEY is not set in backend/.env (free key at https://console.groq.com/).")
        return 1
    results: list[bool] = []
    if args.list_models:
        try:
            print("Groq models:", ", ".join(llm.list_models()) or "(none)")
        except Exception as exc:  # noqa: BLE001
            print(f"FAIL  listing models: {type(exc).__name__}: {exc}")
            results.append(False)
    models = {"fast": s.MODEL_FAST, "smart": s.MODEL_SMART, "best": s.MODEL_BEST,
              "vision": s.MODEL_VISION, "backup": s.MODEL_BACKUP}
    checked: set[str] = set()
    for label, model in models.items():
        if model and model not in checked:
            checked.add(model)
            results.append(_check(label, model))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
