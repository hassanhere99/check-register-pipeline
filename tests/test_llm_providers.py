"""Request and response shapes of each provider, against httpx.MockTransport or a fake client."""

import base64
import json
from types import SimpleNamespace

import httpx
import pytest

from crp.config import Settings
from crp.extract.llm import (
    SCHEMA,
    SYSTEM,
    AnthropicProvider,
    OllamaProvider,
    OpenAIProvider,
    PageInput,
    ProviderError,
    RetryableError,
    make_provider,
)

PNG = b"\x89PNG-bytes"
TEXT = PageInput(1, "line one\nline two", None)
IMAGE = PageInput(2, None, PNG)
ROWS = {"rows": [{"date": "2024-01-05", "check_number": "1", "vendor_name": "A", "amount": "1.00",
                  "void": False}]}  # fmt: skip


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


class Recorder:
    def __init__(self, response: httpx.Response | Exception):
        self.response, self.requests = response, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def ollama(handler, **kw):
    return OllamaProvider("llama3.2:3b", "http://ollama.test:11434/", client=client(handler), **kw)


def openai(handler, **kw):
    url = "https://api.openai.com/v1"
    return OpenAIProvider("gpt-x", "sk-secret", url, client=client(handler), **kw)


# ---- ollama ---------------------------------------------------------------------------------


def ollama_body(**over):
    body = {
        "model": "llama3.2:3b", "done": True, "done_reason": "stop",
        "message": {"role": "assistant", "content": json.dumps(ROWS)},
        "prompt_eval_count": 321, "eval_count": 45,
    }  # fmt: skip
    return {**body, **over}


def test_ollama_request_shape_for_text():
    rec = Recorder(httpx.Response(200, json=ollama_body()))
    reply = ollama(rec, num_ctx=4096, max_tokens=500).complete(SYSTEM, TEXT, SCHEMA)
    [req] = rec.requests
    assert req.method == "POST" and str(req.url) == "http://ollama.test:11434/api/chat"
    body = json.loads(req.content)
    assert body["model"] == "llama3.2:3b" and body["stream"] is False
    assert body["format"] == SCHEMA
    assert body["options"] == {"temperature": 0, "num_ctx": 4096, "num_predict": 500}
    system, user = body["messages"]
    assert system == {"role": "system", "content": SYSTEM}
    assert user == {"role": "user", "content": "line one\nline two"}
    assert reply.data == ROWS and not reply.truncated
    assert (reply.input_tokens, reply.output_tokens, reply.model) == (321, 45, "llama3.2:3b")


def test_ollama_sends_images_as_base64_in_the_message():
    rec = Recorder(httpx.Response(200, json=ollama_body()))
    ollama(rec, supports_images=True).complete(SYSTEM, IMAGE, SCHEMA)
    user = json.loads(rec.requests[0].content)["messages"][1]
    assert user["images"] == [base64.b64encode(PNG).decode()]


def test_ollama_length_stop_means_truncated():
    cut = {"role": "assistant", "content": '{"rows": [{'}
    body = ollama_body(done_reason="length", message=cut)
    reply = ollama(Recorder(httpx.Response(200, json=body))).complete(SYSTEM, TEXT, SCHEMA)
    assert reply.truncated and reply.data is None  # cut-off JSON is not parsed


def test_ollama_vision_defaults_off():
    assert ollama(Recorder(httpx.Response(200, json=ollama_body()))).supports_images is False


def test_ollama_timeout_is_set_from_the_setting():
    p = OllamaProvider("m", timeout=123.0)
    assert p.client.timeout.read == 123.0 and p.client.timeout.connect == 10.0


@pytest.mark.parametrize("status", [429, 500, 502, 503, 529])
def test_retryable_statuses_map_to_retryable_error(status):
    rec = Recorder(httpx.Response(status, text="busy"))
    with pytest.raises(RetryableError, match=str(status)):
        ollama(rec).complete(SYSTEM, TEXT, SCHEMA)


def test_retry_after_is_read_and_capped_at_sixty_seconds():
    rec = Recorder(httpx.Response(429, headers={"Retry-After": "7"}))
    with pytest.raises(RetryableError) as e:
        ollama(rec).complete(SYSTEM, TEXT, SCHEMA)
    assert e.value.retry_after == 7.0
    rec = Recorder(httpx.Response(429, headers={"Retry-After": "3600"}))
    with pytest.raises(RetryableError) as e:
        ollama(rec).complete(SYSTEM, TEXT, SCHEMA)
    assert e.value.retry_after == 60.0
    rec = Recorder(httpx.Response(503, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}))
    with pytest.raises(RetryableError) as e:
        ollama(rec).complete(SYSTEM, TEXT, SCHEMA)
    assert e.value.retry_after is None


@pytest.mark.parametrize(
    "error",
    [httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow"), httpx.ConnectError("refused"),
     httpx.RemoteProtocolError("dropped")],
)  # fmt: skip
def test_timeouts_and_connection_errors_are_retryable(error):
    with pytest.raises(RetryableError):
        ollama(Recorder(error)).complete(SYSTEM, TEXT, SCHEMA)


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_client_errors_are_not_retryable(status):
    with pytest.raises(ProviderError, match=str(status)):
        ollama(Recorder(httpx.Response(status, text="no such model"))).complete(
            SYSTEM, TEXT, SCHEMA
        )


def test_non_json_content_gives_no_data_rather_than_an_error():
    body = ollama_body(message={"role": "assistant", "content": "Sure! Here are the rows"})
    reply = ollama(Recorder(httpx.Response(200, json=body))).complete(SYSTEM, TEXT, SCHEMA)
    assert reply.data is None and not reply.truncated


# ---- openai ---------------------------------------------------------------------------------


def openai_body(**over):
    body = {
        "model": "gpt-x-2025", "usage": {"prompt_tokens": 50, "completion_tokens": 9},
        "choices": [{"finish_reason": "stop",
                     "message": {"role": "assistant", "content": json.dumps(ROWS)}}],
    }  # fmt: skip
    return {**body, **over}


def test_openai_request_shape_for_text():
    rec = Recorder(httpx.Response(200, json=openai_body()))
    reply = openai(rec, max_tokens=700).complete(SYSTEM, TEXT, SCHEMA)
    [req] = rec.requests
    assert str(req.url) == "https://api.openai.com/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-secret"
    body = json.loads(req.content)
    assert body["model"] == "gpt-x" and body["temperature"] == 0
    assert body["max_completion_tokens"] == 700 and "max_tokens" not in body
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "register_rows", "schema": SCHEMA, "strict": False},
    }
    assert body["messages"][0] == {"role": "system", "content": SYSTEM}
    assert body["messages"][1] == {"role": "user", "content": "line one\nline two"}
    assert reply.data == ROWS and not reply.truncated
    assert (reply.input_tokens, reply.output_tokens, reply.model) == (50, 9, "gpt-x-2025")


def test_openai_compatible_server_gets_max_tokens():
    rec = Recorder(httpx.Response(200, json=openai_body()))
    p = OpenAIProvider("m", "", "http://localhost:8000/v1", client=client(rec), max_tokens=64)
    p.complete(SYSTEM, TEXT, SCHEMA)
    body = json.loads(rec.requests[0].content)
    assert body["max_tokens"] == 64 and "authorization" not in rec.requests[0].headers


def test_openai_image_is_a_data_url():
    rec = Recorder(httpx.Response(200, json=openai_body()))
    openai(rec).complete(SYSTEM, IMAGE, SCHEMA)
    content = json.loads(rec.requests[0].content)["messages"][1]["content"]
    assert content[1]["type"] == "image_url"
    expected = "data:image/png;base64," + base64.b64encode(PNG).decode()
    assert content[1]["image_url"]["url"] == expected


def test_openai_length_finish_means_truncated():
    body = openai_body(choices=[{"finish_reason": "length",
                                 "message": {"content": '{"rows": [{"da'}}])  # fmt: skip
    reply = openai(Recorder(httpx.Response(200, json=body))).complete(SYSTEM, TEXT, SCHEMA)
    assert reply.truncated and reply.data is None


def test_openai_errors_map_like_ollama():
    with pytest.raises(RetryableError):
        openai(Recorder(httpx.Response(429, headers={"retry-after": "2"}))).complete(
            SYSTEM, TEXT, SCHEMA
        )
    with pytest.raises(RetryableError):
        openai(Recorder(httpx.ReadTimeout("slow"))).complete(SYSTEM, TEXT, SCHEMA)
    with pytest.raises(ProviderError, match="401"):
        openai(Recorder(httpx.Response(401, text="bad key"))).complete(SYSTEM, TEXT, SCHEMA)


def test_openai_missing_usage_gives_none_tokens():
    body = openai_body()
    del body["usage"]
    reply = openai(Recorder(httpx.Response(200, json=body))).complete(SYSTEM, TEXT, SCHEMA)
    assert (reply.input_tokens, reply.output_tokens) == (None, None)


# ---- anthropic ------------------------------------------------------------------------------


class FakeMessages:
    def __init__(self, result):
        self.result, self.calls = result, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def anthropic_provider(result, **kw):
    pytest.importorskip("anthropic")
    fake = SimpleNamespace(messages=FakeMessages(result))
    return AnthropicProvider("claude-x", "key", client=fake, **kw), fake.messages


def message(stop="tool_use", data=ROWS):
    return SimpleNamespace(
        content=[SimpleNamespace(type="tool_use", name="record_rows", input=data)],
        stop_reason=stop, model="claude-x-1",
        usage=SimpleNamespace(input_tokens=11, output_tokens=5),
    )


def test_anthropic_forces_the_tool_and_reads_its_input():
    provider, messages = anthropic_provider(message(), max_tokens=900)
    reply = provider.complete(SYSTEM, TEXT, SCHEMA)
    [call] = messages.calls
    assert call["tool_choice"] == {"type": "tool", "name": "record_rows"}
    assert call["tools"][0]["input_schema"] == SCHEMA
    assert call["max_tokens"] == 900 and call["system"] == SYSTEM and call["temperature"] == 0
    assert call["messages"][0]["content"] == [{"type": "text", "text": "line one\nline two"}]
    assert reply.data == ROWS and not reply.truncated
    assert (reply.input_tokens, reply.output_tokens, reply.model) == (11, 5, "claude-x-1")


def test_anthropic_image_block_and_truncation():
    provider, messages = anthropic_provider(message(stop="max_tokens", data={}))
    reply = provider.complete(SYSTEM, IMAGE, SCHEMA)
    block = messages.calls[0]["messages"][0]["content"][0]
    assert block["type"] == "image" and block["source"]["media_type"] == "image/png"
    assert block["source"]["data"] == base64.b64encode(PNG).decode()
    assert reply.truncated


def test_anthropic_errors_map_to_retryable_or_provider_error():
    anthropic = pytest.importorskip("anthropic")
    req = httpx.Request("POST", "https://api.invalid/v1/messages")

    def err(cls, status, **headers):
        return cls("boom", response=httpx.Response(status, request=req, headers=headers), body=None)

    cases = [
        (err(anthropic.RateLimitError, 429, **{"retry-after": "4"}), RetryableError),
        (err(anthropic.InternalServerError, 529), RetryableError),
        (anthropic.APIConnectionError(request=req), RetryableError),
        (anthropic.APITimeoutError(request=req), RetryableError),
        (err(anthropic.AuthenticationError, 401), ProviderError),
        (err(anthropic.BadRequestError, 400), ProviderError),
    ]
    for error, expected in cases:
        provider, _ = anthropic_provider(error)
        with pytest.raises(expected) as e:
            provider.complete(SYSTEM, TEXT, SCHEMA)
        assert type(e.value) is expected
    provider, _ = anthropic_provider(cases[0][0])
    with pytest.raises(RetryableError) as e:
        provider.complete(SYSTEM, TEXT, SCHEMA)
    assert e.value.retry_after == 4.0


def test_anthropic_without_the_package_names_the_extra(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(SystemExit, match="--extra anthropic"):
        AnthropicProvider("m", "k")


# ---- make_provider --------------------------------------------------------------------------


def settings(**kw):
    return Settings(contact_email="x@example.org", **kw)


def test_make_provider_needs_a_model():
    with pytest.raises(SystemExit, match="LLM_MODEL in .env or as an environment variable"):
        make_provider(settings(llm_provider="ollama"))


def test_make_provider_ollama_needs_no_key_and_takes_its_settings():
    p = make_provider(
        settings(llm_provider="ollama", llm_model="llama3.2:3b", llm_base_url="http://h:1",
                 llm_num_ctx=2048, llm_vision=True)
    )  # fmt: skip
    assert isinstance(p, OllamaProvider) and p.supports_images and p.num_ctx == 2048
    assert p.base_url == "http://h:1"


def test_make_provider_openai_and_anthropic_need_a_key():
    for name in ("openai", "anthropic"):
        with pytest.raises(SystemExit, match="LLM_API_KEY.*in .env or as an environment variable"):
            make_provider(settings(llm_provider=name, llm_model="m"))
    p = make_provider(
        settings(llm_provider="openai", llm_model="m", llm_api_key="k",
                 llm_base_url="https://api.openai.com/v1", llm_vision=True)
    )  # fmt: skip
    assert isinstance(p, OpenAIProvider) and p.supports_images
    pytest.importorskip("anthropic")
    p = make_provider(settings(llm_provider="anthropic", llm_model="m", llm_api_key="k"))
    assert isinstance(p, AnthropicProvider)
