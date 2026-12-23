"""Contract tests for the LightRAG adapter.

No network and no LightRAG storage: the registry is stubbed, so these pin the
adapter's own contract — return shapes, dimension checks, argument handling —
rather than the provider or LightRAG itself.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from rag_ingest.lightrag import bridge as lightrag_bridge


class FakeRegistry:
    def __init__(self, dim: int = 4, fail: bool = False):
        self.dim = dim
        self.fail = fail
        self.chat_calls: list[tuple[str, list[dict], dict]] = []
        self.embed_calls: list[tuple[str, list[str]]] = []

    def chat(self, model, messages, task="chat", **options):
        if self.fail:
            raise RuntimeError("provider down")
        self.chat_calls.append((model, messages, options))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="EXTRACTED"))])

    def embed(self, texts, model=None):
        self.embed_calls.append((model, list(texts)))
        return [([0.1, 0.2, 0.3, 0.4][: self.dim]) for _ in texts]


@pytest.fixture()
def fake_registry(monkeypatch):
    fake = FakeRegistry()
    monkeypatch.setattr(lightrag_bridge, "registry", fake)
    return fake


def run(coro):
    return asyncio.run(coro)


def test_llm_func_returns_text_and_forwards_system_prompt(fake_registry) -> None:
    func = lightrag_bridge.make_llm_func("chat-x")

    result = run(func("the prompt", system_prompt="be terse",
                      max_tokens=99, response_format={"type": "json_object"}))

    assert result == "EXTRACTED"
    model, messages, options = fake_registry.chat_calls[0]
    assert model == "chat-x"
    # LightRAG-specific kwargs must not reach the provider.
    assert options == {}
    assert messages[0] == {"role": "system", "content": "be terse"}
    assert messages[-1] == {"role": "user", "content": "the prompt"}


def test_llm_func_includes_history_between_system_and_prompt(fake_registry) -> None:
    func = lightrag_bridge.make_llm_func("chat-x")
    run(func("q2", system_prompt="sys", history_messages=[
        {"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}]))
    roles = [m["role"] for m in fake_registry.chat_calls[0][1]]
    assert roles == ["system", "user", "assistant", "user"]


def test_llm_func_temperature_is_opt_in(fake_registry) -> None:
    run(lightrag_bridge.make_llm_func("chat-x", temperature=0.2)("p"))
    assert fake_registry.chat_calls[0][2] == {"temperature": 0.2}


def test_embedding_func_returns_two_dimensional_float32(fake_registry) -> None:
    func = lightrag_bridge.make_embedding_func("embed-x", embedding_dim=4)
    array = run(func(["a", "b", "c"]))
    assert array.shape == (3, 4)
    assert array.dtype == np.float32


def test_embedding_func_rejects_dimension_drift(fake_registry) -> None:
    """A provider that changes dimension must fail loudly, not silently reshape."""
    func = lightrag_bridge.make_embedding_func("embed-x", embedding_dim=3)
    with pytest.raises(ValueError, match="expected 3"):
        run(func(["a"]))


def test_embedding_func_handles_empty_batch_without_calling_provider(fake_registry) -> None:
    func = lightrag_bridge.make_embedding_func("embed-x", embedding_dim=4)
    array = run(func([]))
    assert array.shape == (0, 4)
    assert fake_registry.embed_calls == []


def _settings_stub(embedding_dimension: int):
    """`Settings` is a frozen dataclass, so swap the whole object instead."""
    return SimpleNamespace(chat_model="chat-x", embedding_model="embed-x",
                           embedding_dimension=embedding_dimension)


def test_build_binding_probes_dimension_when_not_configured(fake_registry, monkeypatch) -> None:
    monkeypatch.setattr(lightrag_bridge, "settings", _settings_stub(0))
    binding = lightrag_bridge.build_binding(chat_model="chat-x", embedding_model="embed-x")
    assert binding.embedding_dim == 4
    # The probe is one extra call, and it used the configured model.
    assert fake_registry.embed_calls[0] == ("embed-x", ["dimension probe"])


def test_build_binding_skips_probe_when_dimension_configured(fake_registry, monkeypatch) -> None:
    monkeypatch.setattr(lightrag_bridge, "settings", _settings_stub(4))
    binding = lightrag_bridge.build_binding(embedding_model="embed-x")
    assert binding.embedding_dim == 4
    assert fake_registry.embed_calls == []
