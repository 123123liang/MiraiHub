"""星驰模型目录：带上下文与思考档位，取不到时退回普通接口。

`/v1/models?client_version=...` 返回的是 Codex 目录，字段形状与普通
`/v1/models` 不同（`models[]` + `context_window` / `supported_reasoning_levels`）。
`catalog_models()` 把它压成网关认的模型行；`list_models()` 负责择优与回退。
"""
from __future__ import annotations

from copy import deepcopy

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


def test_catalog_models_defaults_to_highest_supported_without_max():
    row = client.catalog_models({"models": [{
        "id": "synthetic-no-max",
        "supported_reasoning_levels": ["high", "low"],
        "default_reasoning_level": "low",
    }]})[0]
    assert row["reasoning"] == {
        "supportedEfforts": ["low", "high"],
        "defaultEffort": "high",
        "upstreamDefaultEffort": "low",
        "canDisableThinking": False,
    }


def test_catalog_models_single_medium_default():
    row = client.catalog_models({"models": [{
        "slug": "synthetic-medium",
        "supported_reasoning_levels": ["medium"],
    }]})[0]
    assert row["reasoning"]["supportedEfforts"] == ["medium"]
    assert row["reasoning"]["defaultEffort"] == "medium"


def test_catalog_models_keeps_max_when_supported():
    row = client.catalog_models(CATALOG)[0]
    assert row["reasoning"]["defaultEffort"] == "max"
    assert row["maxOutputTokens"] == 128_000


def test_catalog_models_filters_ultra_but_preserves_upstream_default():
    row = client.catalog_models({"models": [{
        "slug": "synthetic-filtered",
        "supported_reasoning_levels": ["ultra", "high", "unknown"],
        "default_reasoning_level": "ultra",
    }]})[0]
    assert row["reasoning"]["supportedEfforts"] == ["high"]
    assert row["reasoning"]["defaultEffort"] == "high"
    assert row["reasoning"]["upstreamDefaultEffort"] == "ultra"


def test_catalog_models_normalizes_efforts_and_id_alias():
    row = client.catalog_models({"models": [{
        "slug": "",
        "id": "  synthetic-alias  ",
        "display_name": "  Synthetic Alias  ",
        "supported_reasoning_levels": [
            " HIGH ", "low", "HIGH", "Low", " XHIGH ", "medium",
        ],
    }]})[0]
    assert row["id"] == "synthetic-alias"
    assert row["display_name"] == "Synthetic Alias"
    assert row["reasoning"]["supportedEfforts"] == [
        "low", "medium", "high", "xhigh",
    ]
    assert row["reasoning"]["defaultEffort"] == "xhigh"


def test_catalog_models_accepts_dict_levels():
    row = client.catalog_models({"models": [{
        "slug": "synthetic-dicts",
        "supported_reasoning_levels": [
            {"effort": " XHIGH "}, {"effort": "medium"},
            {"effort": "max"}, {"effort": "max"}, {}, {"effort": None},
        ],
    }]})[0]
    assert row["reasoning"]["supportedEfforts"] == ["medium", "xhigh", "max"]
    assert row["reasoning"]["defaultEffort"] == "max"


def test_catalog_models_omits_reasoning_for_empty_or_invalid_levels():
    for levels in ([], None, ["ultra", "unknown"], [{}, {"effort": ""}, None]):
        row = client.catalog_models({"models": [{
            "slug": "synthetic-empty",
            "supported_reasoning_levels": levels,
        }]})[0]
        assert "reasoning" not in row
        assert "supportsReasoning" not in row
        assert "onlyReasoning" not in row


def test_catalog_models_preserves_source_and_existing_row_shape():
    payload = deepcopy(CATALOG)
    payload["models"][0]["model_messages"] = [{"content": "synthetic prompt"}]
    before = deepcopy(payload)
    assert client.catalog_models(payload) == [{
        "id": "gpt-6.1-sol", "object": "model", "created": 1700000000,
        "owned_by": "openai", "name": "GPT-6.1 Sol",
        "display_name": "GPT-6.1 Sol", "description": "demo",
        "inputModalities": ["text", "image"], "supportsImages": True,
        "supportsToolCall": True, "contextWindow": 500_000,
        "maxInputTokens": 500_000, "maxContextWindow": 872_000,
        "maxTokens": 128_000, "maxOutputTokens": 128_000,
        "supportsReasoning": True, "onlyReasoning": True,
        "reasoning": {
            "supportedEfforts": ["low", "max"], "defaultEffort": "max",
            "upstreamDefaultEffort": "low", "canDisableThinking": False,
        },
    }]
    assert payload == before


def test_list_models_preserves_fallback_status_matrix(monkeypatch):
    monkeypatch.setattr(client, "CODEX_CLIENT_VERSION", "synthetic-version")
    for status in (400, 404, 405, 422, 401, 403, 429, 500, 502, 503, 504):
        seen = []
        error = client.UpstreamError(status, "synthetic error")

        def fake_get(path, key, *, timeout=30.0):
            seen.append((path, key, timeout))
            if "client_version=" in path:
                raise error
            return {"data": [{"id": "synthetic-plain"}]}

        monkeypatch.setattr(client, "_get_json", fake_get)
        if status in (400, 404, 405, 422):
            assert client.list_models("synthetic-key", timeout=7.0) == [
                {"id": "synthetic-plain"},
            ]
            assert seen == [
                ("/v1/models?client_version=synthetic-version", "synthetic-key", 7.0),
                ("/v1/models", "synthetic-key", 7.0),
            ]
        else:
            try:
                client.list_models("synthetic-key", timeout=7.0)
            except client.UpstreamError as exc:
                assert exc is error
            else:
                raise AssertionError(f"{status} must not fall back")
            assert seen == [
                ("/v1/models?client_version=synthetic-version", "synthetic-key", 7.0),
            ]
