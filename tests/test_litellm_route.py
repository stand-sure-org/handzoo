"""Routing the local recognizer through a LiteLLM gateway, with the gateway replaced by a stub.

The route exists for observability: a gateway in front of the same local Ollama records every
call (tokens, timings, which client made it). It must change *nothing else* -- not the model,
not the options that were measured to be correctness, not where page images go.

**No test here calls a real model or a real gateway.**
"""

from __future__ import annotations

import base64
import io
import urllib.error
from pathlib import Path

import pytest

from handzoo.core.recognize import litellm_route
from handzoo.core.recognize.gemini_vlm import AuthError
from handzoo.core.recognize.litellm_route import (
    KEY_ENV,
    URL_ENV,
    litellm_transport,
    ollama_recognizer,
)
from handzoo.core.recognize.ollama_vlm import (
    DEFAULT_ENDPOINT,
    DEFAULT_MODEL,
    DEFAULT_NUM_CTX,
    OllamaRecognizer,
    _http_transport,
)

PNG = b"\x89PNG\r\n\x1a\n fake bytes; the gateway is stubbed"


@pytest.fixture
def page(tmp_path: Path) -> Path:
    p = tmp_path / "p-0001.png"
    p.write_bytes(PNG)
    return p


def _gateway(*texts: str, finish: str = "stop"):
    """A stub `post` returning OpenAI-shaped replies in order, recording each request."""
    calls: list[dict] = []
    queue = list(texts)

    def post(url, body, headers, timeout):
        calls.append({"url": url, "body": body, "headers": headers, "timeout": timeout})
        text = queue.pop(0) if queue else ""
        return {"choices": [{"message": {"role": "assistant", "content": text},
                             "finish_reason": finish}]}

    post.calls = calls  # type: ignore[attr-defined]
    return post


def _recognizer(post) -> OllamaRecognizer:
    return OllamaRecognizer(endpoint="http://127.0.0.1:4000/v1/chat/completions",
                            transport=litellm_transport("test-key", post=post))


# ------------------------------------------------------------ the request is unchanged


def test_the_measured_options_survive_the_translation(page: Path) -> None:
    """`num_ctx` is correctness, not tuning: lose it and Ollama allocates ~42 GB of KV cache.
    The gateway forwards provider options given at the top level, so that is where they go."""
    post = _gateway(r"\section{x}", '{"marks": []}')
    _recognizer(post).recognize(page)

    body = post.calls[0]["body"]
    assert body["num_ctx"] == DEFAULT_NUM_CTX
    assert body["num_predict"] == -1
    assert body["temperature"] == pytest.approx(0.1)
    assert body["stream"] is False


def test_the_model_is_prefixed_for_the_gateway_but_not_on_the_recognizer(page: Path) -> None:
    """The prefix is routing, applied on the wire. On the recognizer it would break the
    Thinking-alias guard, which matches bare tags, and change what manifests record."""
    post = _gateway("x", '{"marks": []}')
    r = _recognizer(post)
    result = r.recognize(page)

    assert post.calls[0]["body"]["model"] == f"ollama/{DEFAULT_MODEL}"
    assert r.model == DEFAULT_MODEL
    assert (result.provider, result.model) == ("ollama", DEFAULT_MODEL)


def test_the_page_image_travels_as_a_data_uri_beside_the_prompt(page: Path) -> None:
    post = _gateway("x", '{"marks": []}')
    _recognizer(post).recognize(page)

    (message,) = post.calls[0]["body"]["messages"]
    assert message["role"] == "user"
    text, image = message["content"]
    assert text["type"] == "text" and "LaTeX" in text["text"]
    assert image == {"type": "image_url", "image_url": {
        "url": "data:image/png;base64," + base64.b64encode(PNG).decode()}}


def test_the_key_is_sent_as_a_bearer_token_to_the_recognizer_endpoint(page: Path) -> None:
    post = _gateway("x", '{"marks": []}')
    _recognizer(post).recognize(page)

    call = post.calls[0]
    assert call["url"] == "http://127.0.0.1:4000/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer test-key"
    assert call["timeout"] == 300


# ------------------------------------------------------------ the reply is unchanged


def test_both_passes_go_through_the_gateway_and_read_back(page: Path) -> None:
    post = _gateway("```latex\n\\section{Houses}\n```",
                    '{"marks":[{"description":"stick figure","context":"a",'
                    '"inline_or_block":"inline","count":2}]}')
    result = _recognizer(post).recognize(page)

    assert len(post.calls) == 2, "transcription, then the independent inventory"
    assert result.markup == r"\section{Houses}"
    assert [m.count for m in result.inventory] == [2]
    assert result.inventory_failed is False


def test_an_empty_reply_is_retried_exactly_as_it_is_from_ollama(page: Path) -> None:
    post = _gateway("", "recovered", '{"marks": []}')
    assert _recognizer(post).recognize(page).markup == "recovered"
    assert len(post.calls) == 3


def test_a_reply_with_no_choices_is_empty_not_a_crash(page: Path) -> None:
    def post(url, body, headers, timeout):
        return {"error": "nothing"}

    with pytest.raises(Exception, match="produced nothing"):
        _recognizer(post).transcribe(page)


def test_a_refused_key_is_an_auth_error_and_is_not_retried(page: Path) -> None:
    """The misattribution this project keeps rediscovering: a 401 is not a page the model
    could not read. The model was never asked."""
    calls = {"n": 0}

    def post(url, body, headers, timeout):
        calls["n"] += 1
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    with pytest.raises(AuthError, match="credential"):
        _recognizer(post).transcribe(page)
    assert calls["n"] == 1


def test_a_gateway_server_error_is_retried(page: Path) -> None:
    calls = {"n": 0}

    def post(url, body, headers, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(url, 500, "Server Error", {}, io.BytesIO(b"{}"))
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

    assert _recognizer(post).transcribe(page) == "ok"
    assert calls["n"] == 2


# ------------------------------------------------------------ choosing the route


def test_without_the_setting_the_recognizer_talks_to_ollama_directly() -> None:
    r, note = ollama_recognizer(environ={})
    assert r.endpoint == DEFAULT_ENDPOINT
    assert r.transport is _http_transport
    assert note == ""


def test_with_the_setting_it_goes_through_the_gateway_and_says_so() -> None:
    r, note = ollama_recognizer(environ={URL_ENV: "http://127.0.0.1:4000", KEY_ENV: "k"})
    assert r.endpoint == "http://127.0.0.1:4000/v1/chat/completions"
    assert r.transport is not _http_transport
    assert "LiteLLM" in note and "127.0.0.1:4000" in note


def test_a_full_completions_url_is_used_as_given() -> None:
    url = "http://localhost:4000/v1/chat/completions"
    r, _ = ollama_recognizer(environ={URL_ENV: url, KEY_ENV: "k"})
    assert r.endpoint == url


def test_a_gateway_without_a_key_is_refused_not_silently_bypassed() -> None:
    """Falling back to direct Ollama would make the traces vanish with nothing saying why."""
    with pytest.raises(ValueError, match=KEY_ENV):
        ollama_recognizer(environ={URL_ENV: "http://127.0.0.1:4000"})


@pytest.mark.parametrize("url", ["https://gateway.example.com", "http://10.0.0.5:4000",
                                 "http://192.168.1.20:4000"])
def test_a_gateway_off_this_machine_is_refused(url: str) -> None:
    """Constraint 7. A gateway can forward to any provider; only a local one keeps the
    manuscripts on this machine, and a cloud provider has its own opt-in flag."""
    with pytest.raises(ValueError, match="off this machine"):
        ollama_recognizer(environ={URL_ENV: url, KEY_ENV: "k"})


@pytest.mark.parametrize("url", ["http://localhost:4000", "http://127.0.0.1:4000",
                                 "http://[::1]:4000"])
def test_loopback_gateways_are_accepted(url: str) -> None:
    ollama_recognizer(environ={URL_ENV: url, KEY_ENV: "k"})


def test_the_thinking_guard_still_applies_on_the_gateway_route() -> None:
    with pytest.raises(ValueError, match="Thinking"):
        ollama_recognizer(model="qwen3-vl:8b",
                          environ={URL_ENV: "http://127.0.0.1:4000", KEY_ENV: "k"})


def test_lexicon_tokens_reach_the_recognizer_on_either_route() -> None:
    for env in ({}, {URL_ENV: "http://127.0.0.1:4000", KEY_ENV: "k"}):
        r, _ = ollama_recognizer(lexicon_tokens=("Sps",), environ=env)
        assert r.lexicon_tokens == ("Sps",)


def test_the_key_never_appears_in_the_repository() -> None:
    assert KEY_ENV == "HANDZOO_LITELLM_KEY"
    source = Path(litellm_route.__file__).read_text(encoding="utf-8")
    assert "sk-" not in source


def test_every_adapter_builds_the_local_recognizer_through_one_factory() -> None:
    """Two construction sites choosing the route separately is the `assemble(target=)` bug
    class: one of them forgets, and its runs silently go untraced."""
    adapters = Path(litellm_route.__file__).resolve().parents[2] / "adapters"
    offenders = [p.name for p in adapters.glob("*.py")
                 if "OllamaRecognizer(" in p.read_text(encoding="utf-8")]
    assert not offenders, f"construct via ollama_recognizer(): {offenders}"
