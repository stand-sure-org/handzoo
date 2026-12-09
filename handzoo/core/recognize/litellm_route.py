"""An optional route to the local recognizer through a LiteLLM gateway.

**Why it exists:** observability. A gateway in front of the same local Ollama records every
call -- tokens, Ollama's load and eval timings, and which client made it (the key's alias) --
without HandZoo writing any telemetry of its own.

**What it must not change:** anything else. It is a `Transport`, so `OllamaRecognizer` keeps its
retries, its empty-reply handling and its per-attempt timeout. The model is prefixed with
`ollama/` on the wire only; on the recognizer it stays a bare tag, so the Thinking-alias guard
still matches and manifests record the same provider and model. The measured options
(`num_ctx`, `num_predict`, `temperature`) are forwarded at the top level, where the gateway
passes them through to Ollama.

**Opt-in and loud.** Set `HANDZOO_LITELLM_URL` (a loopback URL) and `HANDZOO_LITELLM_KEY`.
Every run announces the route. A URL without a key is refused rather than quietly bypassed,
and a gateway off this machine is refused outright (constraint 7): a gateway can forward to
any provider, and the cloud providers have their own opt-in flag.
"""

from __future__ import annotations

import ipaddress
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlparse

from .gemini_vlm import AUTH_STATUS, AuthError
from .ollama_vlm import DEFAULT_MODEL, OllamaRecognizer, Transport

URL_ENV = "HANDZOO_LITELLM_URL"
KEY_ENV = "HANDZOO_LITELLM_KEY"
"""Read from the environment, never from a file in this repository."""

COMPLETIONS_PATH = "/v1/chat/completions"

Post = Callable[[str, dict[str, Any], dict[str, str], int], dict[str, Any]]


def _post(url: str, body: dict[str, Any], headers: dict[str, str], timeout: int) -> dict[str, Any]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def _mime(image_b64: str) -> str:
    return "image/jpeg" if image_b64.startswith("/9j/") else "image/png"


def _to_openai(body: dict[str, Any]) -> dict[str, Any]:
    options = body.get("options", {})
    messages = []
    for m in body["messages"]:
        content: list[dict[str, Any]] = [{"type": "text", "text": m["content"]}]
        content += [{"type": "image_url", "image_url": {"url": f"data:{_mime(i)};base64,{i}"}}
                    for i in m.get("images", ())]
        messages.append({"role": m["role"], "content": content})
    return {"model": f"ollama/{body['model']}", "messages": messages,
            "stream": bool(body.get("stream", False)), **options}


def _from_openai(payload: dict[str, Any]) -> dict[str, Any]:
    choices = payload.get("choices") or [{}]
    first = choices[0] or {}
    return {"message": {"content": (first.get("message") or {}).get("content") or ""},
            "done_reason": first.get("finish_reason") or ""}


def litellm_transport(api_key: str, post: Post = _post) -> Transport:
    """A `Transport` speaking the gateway's OpenAI-compatible API, shaped like Ollama's."""

    def transport(endpoint: str, body: dict[str, Any], timeout: int) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        try:
            payload = post(endpoint, _to_openai(body), headers, timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in AUTH_STATUS:
                raise AuthError(
                    f"the gateway refused the credential in {KEY_ENV} (HTTP {exc.code}). The "
                    "model was not asked, so this is not a recognition failure.") from exc
            raise
        return _from_openai(payload)

    return transport


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def ollama_recognizer(model: str = DEFAULT_MODEL, lexicon_tokens: tuple[str, ...] = (),
                      environ: Mapping[str, str] | None = None) -> tuple[OllamaRecognizer, str]:
    """The local recognizer, direct or through the gateway, and a note announcing the route.

    The note is empty for the direct route. Every adapter builds the local recognizer here, so
    no caller can forget the setting and run untraced while believing otherwise.
    """
    env = os.environ if environ is None else environ
    url = env.get(URL_ENV, "").strip()
    if not url:
        return OllamaRecognizer(model=model, lexicon_tokens=lexicon_tokens), ""

    parsed = urlparse(url)
    if not _is_loopback(parsed.hostname):
        raise ValueError(
            f"{URL_ENV}={url} is not on this machine. A gateway can forward page images "
            "anywhere, and sending them off this machine is opt-in per provider (--provider). "
            "Use a loopback address, or unset it to talk to Ollama directly.")
    key = env.get(KEY_ENV, "").strip()
    if not key:
        raise ValueError(
            f"{URL_ENV} is set but {KEY_ENV} is not. Refusing rather than bypassing the "
            "gateway, which would leave this run untraced with nothing to say why.")

    path = parsed.path.rstrip("/")
    endpoint = url if path.endswith("/chat/completions") else url.rstrip("/") + COMPLETIONS_PATH
    recognizer = OllamaRecognizer(model=model, endpoint=endpoint, lexicon_tokens=lexicon_tokens,
                                  transport=litellm_transport(key))
    note = (f"route: ollama/{model} through the LiteLLM gateway at "
            f"{parsed.scheme}://{parsed.netloc} -- still local, and traced")
    return recognizer, note
