"""星驰模型目录：带上下文与思考档位，取不到时退回普通接口。

`/v1/models?client_version=...` 返回的是 Codex 目录，字段形状与普通
`/v1/models` 不同（`models[]` + `context_window` / `supported_reasoning_levels`）。
`catalog_models()` 把它压成网关认的模型行；`list_models()` 负责择优与回退。
"""
from __future__ import annotations

from admin.platform.xingchi.core import client

CATALOG = {
    "models": [{
        "slug": "gpt-6.1-sol",
        "display_name": "GPT-6.1 Sol",
        "description": "demo",
        "created": 1700000000,
        "context_window": 500_000,
        "max_context_window": 872_000,
        "input_modalities": ["text", "image"],
        "supported_reasoning_levels": [
            {"effort": "low"}, {"effort": "max"}, {"effort": "ultra"},
        ],
        "default_reasoning_level": "low",
    }],
}


def test_catalog_models_maps_capabilities():
    row = client.catalog_models(CATALOG)[0]
    assert row["id"] == "gpt-6.1-sol"
    assert row["display_name"] == "GPT-6.1 Sol"
    assert row["contextWindow"] == 500_000
    assert row["maxInputTokens"] == 500_000
    assert row["maxContextWindow"] == 872_000
    assert row["supportsImages"] is True
    assert row["maxTokens"] == 128_000
    # `ultra` 只属于 Codex 客户端，不对外公布；顺序按由低到高
    assert row["reasoning"]["supportedEfforts"] == ["low", "max"]
    assert row["reasoning"]["upstreamDefaultEffort"] == "low"


def test_catalog_models_skips_items_without_id():
    assert client.catalog_models({"models": [{"display_name": "x"}]}) == []


def test_list_models_prefers_codex_catalog(monkeypatch):
    monkeypatch.setattr(client, "_get_json",
                        lambda path, key, timeout=30.0: CATALOG)
    rows = client.list_models("k")
    assert rows[0]["id"] == "gpt-6.1-sol"


def test_list_models_falls_back_to_plain_endpoint(monkeypatch):
    seen: list[str] = []

    def fake_get(path: str, key: str, *, timeout: float = 30.0):
        seen.append(path)
        if path.startswith("/v1/models?client_version="):
            raise client.UpstreamError(404, "not found")
        return {"data": [{"id": "plain-model"}]}

    monkeypatch.setattr(client, "_get_json", fake_get)
    assert client.list_models("k") == [{"id": "plain-model"}]
    assert len(seen) == 2


def test_list_models_reraises_real_upstream_errors(monkeypatch):
    def fake_get(path: str, key: str, *, timeout: float = 30.0):
        raise client.UpstreamError(401, "invalid key")

    monkeypatch.setattr(client, "_get_json", fake_get)
    try:
        client.list_models("k")
    except client.UpstreamError as exc:
        assert exc.status == 401
    else:  # pragma: no cover - 明确失败信息
        raise AssertionError("401 应原样抛出，而不是回退")
