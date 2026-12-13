"""Thin OpenAI-compatible client with named model roles resolved from ``models.yaml``.

Roles (``agent``, ``chat``, ``embed``, ``vision``, ``transcribe``) map to an endpoint and model
id, so swapping a model is a config edit. Example registry::

    defaults:
      base_url: ${LLM_BASE_URL:-http://localhost:8080/v1}
    roles:
      chat:
        model: Qwen3.6-35B-A3B-UD-Q4_K_M.gguf
        context: 131072
      embed:
        base_url: ${LLM_EMBED_BASE_URL:-http://localhost:8081/v1}
        model: some-embedding-model.gguf
        dims: 1024

String values may reference environment variables as ``${VAR}`` or ``${VAR:-default}``;
they are expanded when a role is looked up, so unused roles never need their variables set.
``api_key_ref`` is a secret URI (``env://``, ``keychain://``, ``gsm://``) resolved on first use.
"""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from labcore.secrets import SecretBackend, SecretResolver

ROLES = ("agent", "chat", "embed", "vision", "transcribe")
DEFAULT_MODELS_CONFIG = Path("config/models.yaml")
MODELS_CONFIG_ENV = "LABCORE_MODELS_CONFIG"
DEFAULT_TIMEOUT = 120.0

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class ModelRegistryError(RuntimeError):
    pass


class ModelClientError(RuntimeError):
    pass


class RoleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    name: str
    base_url: str
    model: str
    context: int | None = None
    dims: int | None = None
    api_key_ref: str | None = None
    timeout: float | None = None
    # Extra request fields sent with every call for this role (e.g. temperature).
    params: dict[str, Any] = {}

    def url(self, path: str) -> str:
        return f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"


def _expand_env(value: Any, env: Mapping[str, str]) -> Any:
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            current = env.get(name)
            if current:
                return current
            if default is not None:
                return default
            raise ModelRegistryError(f"Environment variable {name} is not set")

        return _ENV_REF.sub(replace, value)
    if isinstance(value, dict):
        return {key: _expand_env(item, env) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item, env) for item in value]
    return value


@dataclass
class ModelRegistry:
    """Role name -> endpoint/model mapping, as loaded from ``models.yaml``."""

    roles: dict[str, dict[str, Any]]
    defaults: dict[str, Any] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)

    @classmethod
    def from_dict(
        cls, raw: Mapping[str, Any], env: Mapping[str, str] | None = None
    ) -> ModelRegistry:
        if not isinstance(raw, Mapping):
            raise ModelRegistryError("Model registry must be a mapping")
        roles = raw.get("roles")
        defaults = raw.get("defaults") or {}
        if not isinstance(roles, Mapping) or not roles:
            raise ModelRegistryError(
                "Model registry must define a non-empty 'roles' mapping"
            )
        if not isinstance(defaults, Mapping):
            raise ModelRegistryError("'defaults' must be a mapping")
        for name, spec in roles.items():
            if not isinstance(spec, Mapping):
                raise ModelRegistryError(f"Role '{name}' must be a mapping")
        return cls(
            roles={str(name): dict(spec) for name, spec in roles.items()},
            defaults=dict(defaults),
            env=os.environ if env is None else env,
        )

    @classmethod
    def from_yaml(
        cls, path: str | Path | None = None, env: Mapping[str, str] | None = None
    ) -> ModelRegistry:
        environ = os.environ if env is None else env
        config_path = Path(
            path or environ.get(MODELS_CONFIG_ENV) or DEFAULT_MODELS_CONFIG
        )
        if not config_path.exists():
            raise ModelRegistryError(f"Model registry not found: {config_path}")
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        return cls.from_dict(raw, env=environ)

    def names(self) -> list[str]:
        return list(self.roles)

    def get(self, role: str) -> RoleConfig:
        if role not in self.roles:
            raise ModelRegistryError(
                f"Model role '{role}' is not configured (configured: {', '.join(self.roles)})"
            )
        merged = {**self.defaults, **self.roles[role], "name": role}
        try:
            return RoleConfig.model_validate(_expand_env(merged, self.env))
        except ValidationError as exc:
            raise ModelRegistryError(
                f"Invalid config for model role '{role}': {exc}"
            ) from exc


# --- request building / response parsing shared by the sync and async clients ---------------


@dataclass
class _Request:
    url: str
    timeout: float
    headers: dict[str, str]
    json: dict[str, Any] | None = None
    data: dict[str, Any] | None = None
    files: dict[str, Any] | None = None


def _image_part(image: bytes | str, mime_type: str) -> dict[str, Any]:
    if isinstance(image, bytes):
        encoded = base64.b64encode(image).decode("ascii")
        url = f"data:{mime_type};base64,{encoded}"
    else:
        url = image  # already a URL or data: URI
    return {"type": "image_url", "image_url": {"url": url}}


def _vision_messages(
    prompt: str, images: Sequence[bytes | str], mime_type: str
) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    content.extend(_image_part(image, mime_type) for image in images)
    return [{"role": "user", "content": content}]


def _chat_text(payload: dict[str, Any]) -> str:
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ModelClientError(
            f"Unexpected chat completion response: {payload!r:.300}"
        ) from exc
    return content or ""


def _embeddings(
    payload: dict[str, Any], role: RoleConfig, expected: int
) -> list[list[float]]:
    try:
        items = sorted(payload["data"], key=lambda item: item.get("index", 0))
        vectors = [list(item["embedding"]) for item in items]
    except (KeyError, TypeError) as exc:
        raise ModelClientError(
            f"Unexpected embeddings response: {payload!r:.300}"
        ) from exc
    if len(vectors) != expected:
        raise ModelClientError(f"Expected {expected} embeddings, got {len(vectors)}")
    if role.dims is not None:
        for vector in vectors:
            if len(vector) != role.dims:
                raise ModelClientError(
                    f"Role '{role.name}' expects {role.dims}-dim embeddings, got {len(vector)}"
                )
    return vectors


def _transcript_text(response: httpx.Response) -> str:
    if "json" in response.headers.get("content-type", ""):
        payload = response.json()
        if isinstance(payload, dict) and "text" in payload:
            return str(payload["text"]).strip()
        raise ModelClientError(f"Unexpected transcription response: {payload!r:.300}")
    return response.text.strip()


def _raise_for_status(response: httpx.Response, role: RoleConfig) -> None:
    if response.is_error:
        raise ModelClientError(
            f"Model role '{role.name}' ({role.model}) returned HTTP {response.status_code}: "
            f"{response.text[:300]}"
        )


class _BaseModelClient:
    def __init__(
        self,
        registry: ModelRegistry | None = None,
        *,
        secrets: SecretBackend | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.registry = registry or ModelRegistry.from_yaml()
        self.secrets = secrets or SecretResolver()
        self.timeout = timeout
        self._api_keys: dict[str, str] = {}

    def role(self, name: str) -> RoleConfig:
        return self.registry.get(name)

    def _headers(self, role: RoleConfig) -> dict[str, str]:
        if not role.api_key_ref:
            return {}
        if role.api_key_ref not in self._api_keys:
            self._api_keys[role.api_key_ref] = self.secrets.get_secret(role.api_key_ref)
        return {"Authorization": f"Bearer {self._api_keys[role.api_key_ref]}"}

    def _json_request(
        self, role: RoleConfig, path: str, body: dict[str, Any]
    ) -> _Request:
        return _Request(
            url=role.url(path),
            timeout=role.timeout or self.timeout,
            headers=self._headers(role),
            json={"model": role.model, **role.params, **body},
        )

    def _chat_request(
        self,
        role: RoleConfig,
        messages: Sequence[Mapping[str, Any]],
        params: dict[str, Any],
    ) -> _Request:
        return self._json_request(
            role, "chat/completions", {**params, "messages": list(messages)}
        )

    def _embed_request(self, role: RoleConfig, texts: list[str]) -> _Request:
        return self._json_request(role, "embeddings", {"input": texts})

    def _transcribe_request(
        self, role: RoleConfig, audio: bytes, filename: str, params: dict[str, Any]
    ) -> _Request:
        data = {"model": role.model, **role.params, **params}
        return _Request(
            url=role.url("audio/transcriptions"),
            timeout=role.timeout or self.timeout,
            headers=self._headers(role),
            data={key: str(value) for key, value in data.items()},
            files={"file": (filename, audio)},
        )


class ModelClient(_BaseModelClient):
    """Synchronous client. Use as a context manager or call ``close()``."""

    def __init__(
        self,
        registry: ModelRegistry | None = None,
        *,
        secrets: SecretBackend | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(registry, secrets=secrets, timeout=timeout)
        self._http = httpx.Client(transport=transport)

    @classmethod
    def from_yaml(cls, path: str | Path | None = None, **kwargs: Any) -> ModelClient:
        return cls(ModelRegistry.from_yaml(path), **kwargs)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _send(self, role: RoleConfig, request: _Request) -> httpx.Response:
        try:
            response = self._http.post(
                request.url,
                headers=request.headers,
                json=request.json,
                data=request.data,
                files=request.files,
                timeout=request.timeout,
            )
        except httpx.TransportError as exc:
            raise ModelClientError(
                f"Cannot reach model role '{role.name}' at {role.base_url}: {exc}"
            ) from exc
        _raise_for_status(response, role)
        return response

    def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        role: str = "chat",
        **params: Any,
    ) -> dict[str, Any]:
        """POST /chat/completions and return the raw JSON response."""
        cfg = self.role(role)
        return self._send(cfg, self._chat_request(cfg, messages, params)).json()

    def chat_text(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        role: str = "chat",
        **params: Any,
    ) -> str:
        """Like ``chat`` but return the first choice's message content."""
        return _chat_text(self.chat(messages, role=role, **params))

    def embed(
        self, texts: str | Sequence[str], *, role: str = "embed"
    ) -> list[list[float]]:
        batch = [texts] if isinstance(texts, str) else list(texts)
        cfg = self.role(role)
        payload = self._send(cfg, self._embed_request(cfg, batch)).json()
        return _embeddings(payload, cfg, len(batch))

    def describe_image(
        self,
        prompt: str,
        images: Sequence[bytes | str],
        *,
        role: str = "vision",
        mime_type: str = "image/png",
        **params: Any,
    ) -> str:
        """Ask the vision role about one or more images (bytes or URLs)."""
        return self.chat_text(
            _vision_messages(prompt, images, mime_type), role=role, **params
        )

    def transcribe(
        self,
        audio: bytes,
        *,
        filename: str = "audio.wav",
        role: str = "transcribe",
        **params: Any,
    ) -> str:
        """POST /audio/transcriptions (multipart) and return the transcript text."""
        cfg = self.role(role)
        return _transcript_text(
            self._send(cfg, self._transcribe_request(cfg, audio, filename, params))
        )


class AsyncModelClient(_BaseModelClient):
    """Async twin of ``ModelClient`` for FastAPI / asyncio callers."""

    def __init__(
        self,
        registry: ModelRegistry | None = None,
        *,
        secrets: SecretBackend | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(registry, secrets=secrets, timeout=timeout)
        self._http = httpx.AsyncClient(transport=transport)

    @classmethod
    def from_yaml(
        cls, path: str | Path | None = None, **kwargs: Any
    ) -> AsyncModelClient:
        return cls(ModelRegistry.from_yaml(path), **kwargs)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, role: RoleConfig, request: _Request) -> httpx.Response:
        try:
            response = await self._http.post(
                request.url,
                headers=request.headers,
                json=request.json,
                data=request.data,
                files=request.files,
                timeout=request.timeout,
            )
        except httpx.TransportError as exc:
            raise ModelClientError(
                f"Cannot reach model role '{role.name}' at {role.base_url}: {exc}"
            ) from exc
        _raise_for_status(response, role)
        return response

    async def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        role: str = "chat",
        **params: Any,
    ) -> dict[str, Any]:
        cfg = self.role(role)
        return (await self._send(cfg, self._chat_request(cfg, messages, params))).json()

    async def chat_text(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        role: str = "chat",
        **params: Any,
    ) -> str:
        return _chat_text(await self.chat(messages, role=role, **params))

    async def embed(
        self, texts: str | Sequence[str], *, role: str = "embed"
    ) -> list[list[float]]:
        batch = [texts] if isinstance(texts, str) else list(texts)
        cfg = self.role(role)
        payload = (await self._send(cfg, self._embed_request(cfg, batch))).json()
        return _embeddings(payload, cfg, len(batch))

    async def describe_image(
        self,
        prompt: str,
        images: Sequence[bytes | str],
        *,
        role: str = "vision",
        mime_type: str = "image/png",
        **params: Any,
    ) -> str:
        return await self.chat_text(
            _vision_messages(prompt, images, mime_type), role=role, **params
        )

    async def transcribe(
        self,
        audio: bytes,
        *,
        filename: str = "audio.wav",
        role: str = "transcribe",
        **params: Any,
    ) -> str:
        cfg = self.role(role)
        return _transcript_text(
            await self._send(
                cfg, self._transcribe_request(cfg, audio, filename, params)
            )
        )
