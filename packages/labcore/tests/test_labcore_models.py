from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest
from labcore.models import (
    AsyncModelClient,
    ModelClient,
    ModelClientError,
    ModelRegistry,
    ModelRegistryError,
)

REPO_MODELS_YAML = Path(__file__).resolve().parents[3] / "config" / "models.yaml"

REGISTRY = {
    "defaults": {
        "base_url": "${LLM_BASE_URL:-http://localhost:8080/v1}",
        "timeout": 30,
    },
    "roles": {
        "chat": {
            "model": "chat-model.gguf",
            "context": 131072,
            "params": {"temperature": 0.2},
        },
        "agent": {"model": "agent-model.gguf"},
        "embed": {
            "base_url": "http://embed:8081/v1/",
            "model": "embed.gguf",
            "dims": 3,
        },
        "vision": {"model": "vl.gguf"},
        "transcribe": {"base_url": "http://whisper:8083/v1", "model": "whisper"},
        "secured": {"model": "m", "api_key_ref": "env://LABCORE_TEST_API_KEY"},
        "needs_env": {"base_url": "${LABCORE_UNSET_URL}", "model": "m"},
    },
}


def make_registry(env: dict[str, str] | None = None) -> ModelRegistry:
    return ModelRegistry.from_dict(REGISTRY, env=env or {})


class Recorder:
    """httpx MockTransport handler that records requests and returns canned responses."""

    def __init__(self, responder):
        self.requests: list[httpx.Request] = []
        self.responder = responder

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responder(request)


def chat_response(content: str = "hello") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


# --- registry --------------------------------------------------------------------------------


def test_role_merges_defaults_and_expands_env():
    role = make_registry().get("chat")
    assert role.base_url == "http://localhost:8080/v1"
    assert role.model == "chat-model.gguf"
    assert role.context == 131072
    assert role.timeout == 30

    docker = make_registry({"LLM_BASE_URL": "http://host.docker.internal:8080/v1"})
    assert docker.get("chat").base_url == "http://host.docker.internal:8080/v1"


def test_unknown_role_and_missing_env():
    registry = make_registry()
    with pytest.raises(ModelRegistryError, match="not configured"):
        registry.get("nope")
    with pytest.raises(ModelRegistryError, match="LABCORE_UNSET_URL"):
        registry.get("needs_env")


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"roles": {}},
        {"roles": {"chat": "x"}},
        {"roles": {"chat": {}}, "defaults": []},
    ],
)
def test_invalid_registry_shapes(raw):
    with pytest.raises(ModelRegistryError):
        ModelRegistry.from_dict(raw).get("chat")


def test_role_validation_errors():
    registry = ModelRegistry.from_dict({"roles": {"chat": {"model": "m"}}}, env={})
    with pytest.raises(ModelRegistryError, match="Invalid config"):
        registry.get("chat")  # no base_url
    registry = ModelRegistry.from_dict(
        {"roles": {"chat": {"model": "m", "base_url": "u", "typo": 1}}}, env={}
    )
    with pytest.raises(ModelRegistryError, match="Invalid config"):
        registry.get("chat")


@pytest.mark.skipif(
    not REPO_MODELS_YAML.exists(), reason="llm-lab config/models.yaml not present"
)
def test_example_models_yaml_points_at_llama_server():
    registry = ModelRegistry.from_yaml(REPO_MODELS_YAML, env={})
    assert set(registry.names()) >= {"agent", "chat", "embed", "vision", "transcribe"}
    for name in registry.names():
        registry.get(name)  # every role resolves without env vars set
    chat = registry.get("chat")
    assert chat.base_url == "http://localhost:8080/v1"
    assert chat.model == "Qwen3.6-35B-A3B-UD-Q4_K_M.gguf"
    docker = ModelRegistry.from_yaml(
        REPO_MODELS_YAML, env={"LLM_BASE_URL": "http://host.docker.internal:8080/v1"}
    )
    assert docker.get("agent").base_url == "http://host.docker.internal:8080/v1"


def test_from_yaml_uses_env_override_and_reports_missing(tmp_path: Path):
    path = tmp_path / "m.yaml"
    path.write_text("roles:\n  chat:\n    base_url: http://x/v1\n    model: m\n")
    assert ModelRegistry.from_yaml(
        env={"LABCORE_MODELS_CONFIG": str(path)}
    ).names() == ["chat"]
    with pytest.raises(ModelRegistryError, match="not found"):
        ModelRegistry.from_yaml(tmp_path / "missing.yaml", env={})


# --- sync client -----------------------------------------------------------------------------


def test_chat_posts_openai_payload_with_role_params():
    rec = Recorder(lambda _: chat_response("hi there"))
    with ModelClient(make_registry(), transport=httpx.MockTransport(rec)) as client:
        text = client.chat_text([{"role": "user", "content": "hi"}], max_tokens=5)
    assert text == "hi there"
    (request,) = rec.requests
    assert request.method == "POST"
    assert str(request.url) == "http://localhost:8080/v1/chat/completions"
    assert "authorization" not in request.headers
    body = json.loads(request.content)
    assert body == {
        "model": "chat-model.gguf",
        "temperature": 0.2,
        "max_tokens": 5,
        "messages": [{"role": "user", "content": "hi"}],
    }


def test_agent_role_uses_its_own_model():
    rec = Recorder(lambda _: chat_response())
    client = ModelClient(make_registry(), transport=httpx.MockTransport(rec))
    raw = client.chat([{"role": "user", "content": "x"}], role="agent")
    assert raw["choices"][0]["message"]["content"] == "hello"
    assert json.loads(rec.requests[0].content)["model"] == "agent-model.gguf"


def test_embed_sorts_by_index_and_checks_dims():
    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://embed:8081/v1/embeddings"
        assert json.loads(request.content) == {
            "model": "embed.gguf",
            "input": ["a", "b"],
        }
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [4, 5, 6]},
                    {"index": 0, "embedding": [1, 2, 3]},
                ]
            },
        )

    client = ModelClient(make_registry(), transport=httpx.MockTransport(respond))
    assert client.embed(["a", "b"]) == [[1, 2, 3], [4, 5, 6]]


def test_embed_single_string_and_dim_mismatch():
    client = ModelClient(
        make_registry(),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, json={"data": [{"index": 0, "embedding": [1, 2]}]}
            )
        ),
    )
    with pytest.raises(ModelClientError, match="3-dim"):
        client.embed("a")


def test_describe_image_sends_data_url():
    rec = Recorder(lambda _: chat_response("a cat"))
    client = ModelClient(make_registry(), transport=httpx.MockTransport(rec))
    out = client.describe_image("What is this?", [b"\x89PNG", "https://x/y.jpg"])
    assert out == "a cat"
    body = json.loads(rec.requests[0].content)
    assert body["model"] == "vl.gguf"
    content = body["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "What is this?"}
    expected = "data:image/png;base64," + base64.b64encode(b"\x89PNG").decode()
    assert content[1]["image_url"]["url"] == expected
    assert content[2]["image_url"]["url"] == "https://x/y.jpg"


@pytest.mark.parametrize(
    "response, expected",
    [
        (httpx.Response(200, json={"text": " hello world "}), "hello world"),
        (httpx.Response(200, text="plain transcript\n"), "plain transcript"),
    ],
)
def test_transcribe_multipart(response, expected):
    rec = Recorder(lambda _: response)
    client = ModelClient(make_registry(), transport=httpx.MockTransport(rec))
    assert client.transcribe(b"RIFFdata", filename="a.wav", language="en") == expected
    request = rec.requests[0]
    assert str(request.url) == "http://whisper:8083/v1/audio/transcriptions"
    assert request.headers["content-type"].startswith("multipart/form-data")
    body = request.content
    assert b'name="model"' in body and b"whisper" in body
    assert b'name="language"' in body
    assert b'filename="a.wav"' in body and b"RIFFdata" in body


def test_api_key_ref_resolved_once_and_sent_as_bearer(monkeypatch):
    monkeypatch.setenv("LABCORE_TEST_API_KEY", "sk-test")
    calls: list[str] = []

    class CountingSecrets:
        def get_secret(self, ref: str) -> str:
            calls.append(ref)
            return "sk-test"

    rec = Recorder(lambda _: chat_response())
    client = ModelClient(
        make_registry(), secrets=CountingSecrets(), transport=httpx.MockTransport(rec)
    )
    client.chat_text([{"role": "user", "content": "x"}], role="secured")
    client.chat_text([{"role": "user", "content": "y"}], role="secured")
    assert calls == ["env://LABCORE_TEST_API_KEY"]
    assert all(r.headers["authorization"] == "Bearer sk-test" for r in rec.requests)


def test_http_error_is_wrapped():
    client = ModelClient(
        make_registry(),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(503, text="loading model")
        ),
    )
    with pytest.raises(ModelClientError, match="HTTP 503: loading model"):
        client.chat_text([{"role": "user", "content": "x"}])


def test_connection_error_is_wrapped():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = ModelClient(make_registry(), transport=httpx.MockTransport(refuse))
    with pytest.raises(ModelClientError, match="Cannot reach model role 'chat'"):
        client.chat_text([{"role": "user", "content": "x"}])


def test_malformed_chat_response():
    client = ModelClient(
        make_registry(),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
    )
    with pytest.raises(ModelClientError, match="Unexpected chat completion"):
        client.chat_text([{"role": "user", "content": "x"}])


# --- async client ----------------------------------------------------------------------------


def test_async_client_chat_embed_transcribe():
    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/chat/completions"):
            return chat_response("async hi")
        if path.endswith("/embeddings"):
            return httpx.Response(
                200, json={"data": [{"index": 0, "embedding": [1, 2, 3]}]}
            )
        return httpx.Response(200, json={"text": "spoken"})

    async def run():
        async with AsyncModelClient(
            make_registry(), transport=httpx.MockTransport(respond)
        ) as client:
            return (
                await client.chat_text([{"role": "user", "content": "x"}]),
                await client.embed("a"),
                await client.describe_image("?", [b"img"]),
                await client.transcribe(b"audio"),
            )

    assert asyncio.run(run()) == ("async hi", [[1, 2, 3]], "async hi", "spoken")


def test_async_client_wraps_errors():
    async def run():
        client = AsyncModelClient(
            make_registry(),
            transport=httpx.MockTransport(lambda _: httpx.Response(500, text="boom")),
        )
        try:
            await client.chat([{"role": "user", "content": "x"}])
        finally:
            await client.aclose()

    with pytest.raises(ModelClientError, match="HTTP 500"):
        asyncio.run(run())
