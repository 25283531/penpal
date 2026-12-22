"""DeepInfra provider (2026-12-22): fifth LLM provider, usable for
generation failover, semantic review (true heterogeneity) and
embeddings. Endpoint verified against docs.deepinfra.com/quickstart:
base https://api.deepinfra.com/v1/openai, Bearer key,
/chat/completions + /embeddings OpenAI-compatible. No real key in
tests — transport is scripted."""
import json
import os
import tempfile
from unittest.mock import patch

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-di-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import admin, database, embeddings, llm, semantic_review  # noqa: E402

database.init_db()

KEYS = {"qwen": "dashscope.api_key", "hunyuan": "hunyuan.api_key",
        "siliconflow": "siliconflow.api_key", "zhipu": "zhipu.api_key",
        "deepinfra": "deepinfra.api_key"}


@pytest.fixture(autouse=True)
def _reset():
    yield
    for key in KEYS.values():
        database.set_setting(key, "")
    for pid in KEYS:
        database.set_setting(f"llm.{pid}.enabled", "1")
    for key, value in (("review.enabled", "1"), ("review.provider", ""),
                       ("review.model", ""), ("embedding.enabled", "1"),
                       ("embedding.provider", ""), ("embedding.model", ""),
                       ("llm.default_provider", "qwen"),
                       ("llm.deepinfra.model", "deepseek-ai/DeepSeek-V3")):
        database.set_setting(key, value)


def _configure(*provider_ids):
    for pid, key in KEYS.items():
        database.set_setting(key, "test-key" if pid in provider_ids else "")
        database.set_setting(f"llm.{pid}.enabled", "1")


def test_registered_with_official_base_url_and_secret_key():
    assert llm.PROVIDER_NAMES["deepinfra"] == "DeepInfra"
    assert llm.PROVIDER_BASE_URLS["deepinfra"] == \
        "https://api.deepinfra.com/v1/openai"
    assert "deepinfra.api_key" in database.SECRET_SETTINGS
    assert "deepinfra.api_key" in admin.SETTABLE_KEYS
    # No key by default -> never configured, never sends traffic.
    _configure()
    assert "deepinfra" not in llm._configured_providers()


def test_chat_call_hits_openai_compatible_endpoint():
    _configure("deepinfra")
    seen = {}

    class Resp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"choices": [{"message": {"content": " 你好 "}}]}

    class Client:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            seen.update(url=url, headers=headers, payload=json)
            return Resp()

    with patch.object(llm.httpx, "Client", Client):
        out = llm._call_provider(
            "deepinfra", [{"role": "user", "content": "hi"}], 100, 0.7)
    assert out == "你好"
    assert seen["url"] == \
        "https://api.deepinfra.com/v1/openai/chat/completions"
    assert seen["headers"]["Authorization"] == "Bearer test-key"
    assert seen["payload"]["model"] == "deepseek-ai/DeepSeek-V3"


def test_review_auto_picks_deepinfra_as_true_heterogeneity():
    _configure("siliconflow", "deepinfra")
    target = semantic_review.resolve_review_target(
        "siliconflow", "deepseek-ai/DeepSeek-V4.1-Flash")
    assert target["provider"] == "deepinfra"
    assert target["mode"] == "heterogeneous"


def test_review_explicit_deepinfra_unconfigured_fails_closed():
    _configure("siliconflow")
    database.set_setting("review.provider", "deepinfra")
    with pytest.raises(semantic_review.ReviewUnavailable):
        semantic_review.resolve_review_target("siliconflow", "m")


def test_embedding_target_and_transport():
    assert embeddings.EMBEDDING_PROVIDERS["deepinfra"] == "BAAI/bge-m3"
    _configure("deepinfra")
    database.set_setting("embedding.provider", "deepinfra")
    target = embeddings.resolve_embedding_target()
    assert target["provider"] == "deepinfra"
    assert target["model"] == "BAAI/bge-m3"
    assert target["dimension"] == 1024
    # Admin validation accepts it, rejects unknown providers.
    assert admin._validate_settings(
        {"embedding.provider": "deepinfra"})["embedding.provider"] \
        == "deepinfra"
    with pytest.raises(admin.ApiError):
        admin._validate_settings({"embedding.provider": "doubao"})


def test_embedding_auto_order_siliconflow_then_deepinfra():
    _configure("deepinfra", "qwen")
    assert embeddings.resolve_embedding_target()["provider"] == "deepinfra"
    _configure("siliconflow", "deepinfra")
    assert embeddings.resolve_embedding_target()["provider"] == \
        "siliconflow"


def test_privacy_discloses_deepinfra_everywhere():
    from pathlib import Path

    from app import email_auth, public_pages
    page = public_pages.privacy_page_html()
    assert page.count("DeepInfra") >= 3  # en list, en embedding, zh
    assert "五家" in email_auth.PRIVACY_TEXT
    raw = (Path(__file__).resolve().parents[2]
           / "app/app/src/main/res/raw/privacy_policy.txt").read_text(
               encoding="utf-8")
    assert raw.strip() == email_auth.PRIVACY_TEXT.strip()
    assert json.dumps({"ok": True})  # keep json import honest
