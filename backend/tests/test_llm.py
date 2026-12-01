"""app/core/llm.py: task routing on Groq, the backup model, JSON parsing and usage logging.
Everything runs against a fake client; no network."""

import json
from types import SimpleNamespace

import pytest

import app.core.llm as llm
from app.core.config import get_settings


def _reply(content: str, usage=(10, 5), finish_reason="stop"):
    """Mimics an openai chat completion."""
    u = SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1]) if usage else None
    message = SimpleNamespace(content=content)
    return SimpleNamespace(usage=u, choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


class _FakeClient:
    """Answers per model: {model: reply or Exception}. Records every call."""

    def __init__(self, replies: dict):
        self.calls: list[dict] = []

        def create(**kw):
            self.calls.append(kw)
            r = replies.get(kw["model"], AssertionError(f"unexpected model {kw['model']}"))
            if isinstance(r, Exception):
                raise r
            return r

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    s = get_settings()
    values = {
        "GROQ_API_KEY": "groq-key",
        "MODEL_FAST": "fast-model",
        "MODEL_SMART": "smart-model",
        "MODEL_BEST": "best-model",
        "MODEL_VISION": "vision-model",
        "MODEL_BACKUP": "backup-model",
        "LLM_TIER_EFFORT": {"fast": "low"},
        "LLM_USAGE_LOG": str(tmp_path / "usage.jsonl"),
    }
    for key, value in values.items():
        monkeypatch.setattr(s, key, value)
    return s


def _use(monkeypatch, **replies) -> _FakeClient:
    client = _FakeClient({k.replace("_", "-"): v for k, v in replies.items()})
    monkeypatch.setattr(llm, "_client", lambda: client)
    return client


def test_each_task_uses_its_configured_tier(cfg, monkeypatch):
    c = _use(monkeypatch, fast_model=_reply('{"a": 1}'), smart_model=_reply('{"a": 1}'),
             best_model=_reply("hi"))
    assert llm.llm_json("intake", "sys", "user") == {"a": 1}
    assert llm.llm_json("story", "sys", "user") == {"a": 1}
    assert llm.llm_text("assistant", "sys", "user") == "hi"
    assert [x["model"] for x in c.calls] == ["fast-model", "smart-model", "best-model"]
    assert c.calls[0]["response_format"] == {"type": "json_object"}


def test_effort_goes_only_to_tiers_that_set_it(cfg, monkeypatch):
    c = _use(monkeypatch, fast_model=_reply('{"a": 1}'), smart_model=_reply('{"a": 1}'))
    llm.llm_json("intake", "sys", "user")
    llm.llm_json("story", "sys", "user")
    assert c.calls[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in c.calls[1]


def test_json_mode_prompts_always_mention_json(cfg, monkeypatch):
    c = _use(monkeypatch, fast_model=_reply('{"a": 1}'))
    llm.llm_json("intake", "Extract the fields.", "user")
    llm.llm_json("intake", "Return JSON.", "user")
    assert c.calls[0]["messages"][0]["content"].endswith("Reply with a JSON object.")
    assert c.calls[1]["messages"][0]["content"] == "Return JSON."


def test_unknown_task_is_rejected(cfg):
    with pytest.raises(ValueError):
        llm.llm_json("not-a-task", "sys", "user")


def test_partial_tier_override_keeps_the_defaults(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "LLM_TASK_TIERS", {"story": "fast"})
    assert llm.model_for("story") == "fast-model"
    assert llm.model_for("observations") == "smart-model"


def test_a_failed_call_is_tried_once_on_the_backup_without_effort(cfg, monkeypatch):
    c = _use(monkeypatch, fast_model=RuntimeError("rate limited"), backup_model=_reply('{"via": "backup"}'))
    assert llm.llm_json("intake", "sys", "user") == {"via": "backup"}
    assert [x["model"] for x in c.calls] == ["fast-model", "backup-model"]
    assert "reasoning_effort" not in c.calls[1]


def test_unparseable_reply_also_goes_to_the_backup(cfg, monkeypatch):
    _use(monkeypatch, fast_model=_reply("sorry, no JSON today"), backup_model=_reply('{"ok": 1}'))
    assert llm.llm_json("intake", "sys", "user") == {"ok": 1}


def test_vision_calls_have_no_backup(cfg, monkeypatch):
    c = _use(monkeypatch, vision_model=RuntimeError("down"), backup_model=_reply('{"x": 1}'))
    with pytest.raises(llm.LLMUnavailable):
        llm.llm_vision_json("report_vision", "sys", "user", ["data:image/jpeg;base64,AAAA"])
    assert [x["model"] for x in c.calls] == ["vision-model"]


def test_raises_when_every_attempt_fails_or_no_key_is_set(cfg, monkeypatch):
    _use(monkeypatch, fast_model=RuntimeError("a"), backup_model=RuntimeError("b"))
    with pytest.raises(llm.LLMUnavailable):
        llm.llm_json("intake", "sys", "user")

    monkeypatch.setattr(cfg, "GROQ_API_KEY", "")
    c = _use(monkeypatch)
    assert llm.is_available() is False
    with pytest.raises(llm.LLMUnavailable):
        llm.llm_json("intake", "sys", "user")
    assert c.calls == []


def test_json_in_code_fences_or_prose_is_parsed():
    assert llm.parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert llm.parse_json_object('Sure! {"a": 2} Hope that helps.') == {"a": 2}
    # Models sometimes append a second object; the first one is the answer.
    assert llm.parse_json_object('{"a": 3}\n\n{"note": "x"}') == {"a": 3}
    with pytest.raises(ValueError):
        llm.parse_json_object("[1, 2]")
    with pytest.raises(ValueError):
        llm.parse_json_object("no json here")


def test_usage_log_has_tokens_and_cost_but_never_prompt_text(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PRICES", {"smart-model": [2.0, 10.0]})
    _use(monkeypatch, smart_model=_reply('{"a": 1}', usage=(1000, 200)))

    llm.llm_json("story", "sys", "PRIVATE health text")

    text = open(cfg.LLM_USAGE_LOG, encoding="utf-8").read()
    assert "PRIVATE" not in text
    rec = json.loads(text.splitlines()[-1])
    assert rec["task"] == "story" and rec["provider"] == "groq" and rec["ok"] is True
    assert (rec["prompt_tokens"], rec["completion_tokens"]) == (1000, 200)
    assert rec["cost_usd"] == pytest.approx(0.004)  # (1000*2 + 200*10) / 1e6


def test_real_clients_are_blocked_in_tests(cfg):
    with pytest.raises(RuntimeError, match="must not call a real LLM"):
        llm._client()


def test_intake_uses_the_llm_and_degrades_when_it_fails(monkeypatch):
    import app.graph.nodes.intake as intake

    monkeypatch.setattr(intake, "is_available", lambda: True)
    monkeypatch.setattr(
        intake, "llm_json", lambda task, system, user, **_kw: {"type": "symptom", "name": "headache"}
    )
    fact = intake.parse_entry("bad headache")
    assert fact["name"] == "headache" and fact["complete"] is True

    def boom(*_a, **_kw):
        raise llm.LLMUnavailable("down")

    monkeypatch.setattr(intake, "llm_json", boom)
    assert intake.parse_entry("bad headache")["type"] == "note"  # deterministic fallback


def test_llm_text_returns_prose_and_uses_the_backup_on_empty_or_cut_off(cfg, monkeypatch):
    c = _use(monkeypatch, best_model=_reply("Your readings rose [V1]."))
    assert llm.llm_text("assistant", "sys", "user") == "Your readings rose [V1]."
    assert "response_format" not in c.calls[0]  # plain text, no JSON mode

    _use(monkeypatch, best_model=_reply("   "), backup_model=_reply("From the backup."))
    assert llm.llm_text("assistant", "sys", "user") == "From the backup."

    # A reply cut off at max_tokens is never shown; the backup answers instead.
    cut = _reply("I've logged this. Each time included a skipped meal befor", finish_reason="length")
    _use(monkeypatch, best_model=cut, backup_model=_reply("From the backup."))
    assert llm.llm_text("assistant", "sys", "user") == "From the backup."


def test_response_cache_replays_without_calling_a_model(cfg, monkeypatch, tmp_path):
    c = _use(monkeypatch, fast_model=_reply('{"a": 1}'), best_model=_reply('{"a": 1}'))
    with llm.response_cache(tmp_path / "cache"):
        assert llm.llm_json("intake", "sys", "user") == {"a": 1}  # miss: calls and stores
        assert llm.llm_json("intake", "sys", "user") == {"a": 1}  # hit: no second call
        assert llm.llm_text("assistant", "sys", "other") == '{"a": 1}'
    assert len(c.calls) == 2
    assert len(list((tmp_path / "cache").glob("*.json"))) == 2

    # Offline (no key) the cache still answers, and is_available() says so.
    monkeypatch.setattr(cfg, "GROQ_API_KEY", "")
    with llm.response_cache(tmp_path / "cache"):
        assert llm.is_available() is True
        assert llm.llm_json("intake", "sys", "user") == {"a": 1}
    assert llm.is_available() is False

    # prune=True drops answers the block did not use (e.g. after a prompt change).
    with llm.response_cache(tmp_path / "cache", prune=True):
        llm.llm_json("intake", "sys", "user")
    assert len(list((tmp_path / "cache").glob("*.json"))) == 1
