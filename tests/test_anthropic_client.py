import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ocr_tool.model_client import (
    PROTOCOL_ANTHROPIC,
    PROTOCOL_OPENAI,
    AnthropicClient,
    ModelAuthError,
    ModelResponseError,
    ModelTruncated,
    OpenAICompatClient,
    anthropic_messages_url,
    build_client,
    detect_protocol,
    resolved_endpoint,
)


class _FakeModelServer(BaseHTTPRequestHandler):
    status = 200
    statuses = None
    sse_lines = []
    received = None
    requests = 0

    def do_POST(self):
        type(self).requests += 1
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        type(self).received = {
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "api_key": self.headers.get("x-api-key"),
            "anthropic_version": self.headers.get("anthropic-version"),
            "user_agent": self.headers.get("User-Agent"),
            "body": json.loads(raw.decode("utf-8")),
        }
        status = type(self).status
        if type(self).statuses:
            status = type(self).statuses.pop(0)
        if status != 200:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"type":"error","error":{"type":"invalid_request_error",'
                b'"message":"thinking is not supported"}}'
            )
            self.wfile.flush()
            return
        self.send_response(type(self).status)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for line in type(self).sse_lines:
                self.wfile.write((line + "\n").encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):
        pass


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


@pytest.fixture
def fake_server():
    _FakeModelServer.status = 200
    _FakeModelServer.statuses = None
    _FakeModelServer.sse_lines = []
    _FakeModelServer.received = None
    _FakeModelServer.requests = 0

    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeModelServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join()


@pytest.fixture
def base_url(fake_server):
    return f"http://127.0.0.1:{fake_server.server_port}/anthropic"


def _sse(*lines):
    """把 Anthropic 的事件按真实格式铺开（含 event: 行）。"""
    out = []
    for event, payload in lines:
        out.append(f"event: {event}")
        out.append(f"data: {payload}")
        out.append("")
    return out


def _sse_with_text(text="好"):
    """一段正常回答：先给一个 text_delta，再收尾。"""
    return _sse(
        (
            "content_block_delta",
            '{"type":"content_block_delta","index":0,'
            f'"delta":{{"type":"text_delta","text":"{text}"}}}}',
        ),
        ("message_stop", '{"type":"message_stop"}'),
    )


def _sse_thinking_only():
    """只回思考、没有任何正式回答——模型的思考吃光输出预算时长这样。"""
    return _sse(
        (
            "content_block_start",
            '{"type":"content_block_start","index":0,'
            '"content_block":{"type":"thinking","thinking":""}}',
        ),
        (
            "content_block_delta",
            '{"type":"content_block_delta","index":0,'
            '"delta":{"type":"thinking_delta","thinking":"让我看看图里有什么"}}',
        ),
        ("content_block_stop", '{"type":"content_block_stop","index":0}'),
        ("message_stop", '{"type":"message_stop"}'),
    )


# --- 协议选型 -----------------------------------------------------------


def test_anthropic_address_selects_the_anthropic_protocol():
    assert detect_protocol("https://api.minimax.cn/anthropic") == PROTOCOL_ANTHROPIC
    assert detect_protocol("https://api.anthropic.com") == PROTOCOL_ANTHROPIC
    assert detect_protocol("https://api.anthropic.com/v1") == PROTOCOL_ANTHROPIC


def test_other_addresses_keep_the_openai_protocol():
    assert detect_protocol("https://api.minimax.cn/v1") == PROTOCOL_OPENAI
    assert detect_protocol("https://api.openai.com/v1") == PROTOCOL_OPENAI


def test_build_client_picks_the_client_matching_the_address():
    anthropic = build_client(
        base_url="https://api.minimax.cn/anthropic",
        api_key="sk",
        model="m",
    )
    openai = build_client(
        base_url="https://api.minimax.cn/v1", api_key="sk", model="m"
    )

    assert isinstance(anthropic, AnthropicClient)
    assert isinstance(openai, OpenAICompatClient)


def test_resolved_endpoint_shows_the_url_that_will_be_requested():
    assert (
        resolved_endpoint("https://api.minimax.cn/v1")
        == "https://api.minimax.cn/v1/chat/completions"
    )
    assert (
        resolved_endpoint("https://api.minimax.cn/anthropic")
        == "https://api.minimax.cn/anthropic/v1/messages"
    )


def test_messages_url_tolerates_the_usual_spellings():
    assert (
        anthropic_messages_url("https://api.minimax.cn/anthropic")
        == "https://api.minimax.cn/anthropic/v1/messages"
    )
    assert (
        anthropic_messages_url("https://api.minimax.cn/anthropic/v1")
        == "https://api.minimax.cn/anthropic/v1/messages"
    )
    assert (
        anthropic_messages_url("https://api.minimax.cn/anthropic/v1/messages")
        == "https://api.minimax.cn/anthropic/v1/messages"
    )


# --- 请求形状 -----------------------------------------------------------


def test_sends_the_anthropic_request_shape(base_url):
    _FakeModelServer.sse_lines = _sse_with_text()
    client = AnthropicClient(base_url=base_url, api_key="sk-test", model="vision-model")

    list(client.stream("提取文字"))

    sent = _FakeModelServer.received
    assert sent["path"] == "/anthropic/v1/messages"
    assert sent["api_key"] == "sk-test"
    assert sent["anthropic_version"] == "2023-06-01"
    assert sent["body"]["model"] == "vision-model"
    assert sent["body"]["stream"] is True
    assert sent["body"]["max_tokens"] > 0, "Anthropic 协议要求带 max_tokens"
    content = sent["body"]["messages"][-1]["content"]
    assert content[-1] == {"type": "text", "text": "提取文字"}


def test_sends_the_image_as_a_base64_source_block(base_url):
    _FakeModelServer.sse_lines = _sse_with_text()
    client = AnthropicClient(base_url=base_url, api_key="sk-test", model="m")

    list(client.stream("识别这张图", image=b"\x89PNG\r\n\x1a\nfake"))

    content = _FakeModelServer.received["body"]["messages"][-1]["content"]
    assert content[0]["type"] == "image"
    assert content[0]["source"]["type"] == "base64"
    assert content[0]["source"]["media_type"] == "image/png"
    assert content[0]["source"]["data"]


def test_jpeg_image_is_labelled_as_jpeg(base_url):
    _FakeModelServer.sse_lines = _sse_with_text()
    client = AnthropicClient(base_url=base_url, api_key="sk-test", model="m")

    list(client.stream("识别这张图", image=b"\xff\xd8\xff\xe0fake"))

    content = _FakeModelServer.received["body"]["messages"][-1]["content"]
    assert content[0]["source"]["media_type"] == "image/jpeg"


# --- 响应解析 -----------------------------------------------------------


def test_streams_text_deltas_and_ignores_thinking(base_url):
    _FakeModelServer.sse_lines = _sse(
        ("message_start", '{"type":"message_start","message":{"id":"x"}}'),
        ("ping", '{"type":"ping"}'),
        (
            "content_block_start",
            '{"type":"content_block_start","index":0,'
            '"content_block":{"type":"thinking","thinking":""}}',
        ),
        (
            "content_block_delta",
            '{"type":"content_block_delta","index":0,'
            '"delta":{"type":"thinking_delta","thinking":"让我想想"}}',
        ),
        ("content_block_stop", '{"type":"content_block_stop","index":0}'),
        (
            "content_block_start",
            '{"type":"content_block_start","index":1,'
            '"content_block":{"type":"text","text":""}}',
        ),
        (
            "content_block_delta",
            '{"type":"content_block_delta","index":1,'
            '"delta":{"type":"text_delta","text":"你"}}',
        ),
        (
            "content_block_delta",
            '{"type":"content_block_delta","index":1,'
            '"delta":{"type":"text_delta","text":"好"}}',
        ),
        ("content_block_stop", '{"type":"content_block_stop","index":1}'),
        ("message_stop", '{"type":"message_stop"}'),
    )
    client = AnthropicClient(base_url=base_url, api_key="sk-test", model="m")

    chunks = list(client.stream("提取文字"))

    assert chunks == ["你", "好"], "思考过程不是回答，不该混进输出"


def test_stream_without_message_stop_is_reported_as_truncated(base_url):
    _FakeModelServer.sse_lines = _sse(
        (
            "content_block_delta",
            '{"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":"你"}}',
        ),
    )
    client = AnthropicClient(
        base_url=base_url, api_key="sk-test", model="m", attempts=1
    )

    chunks = []
    with pytest.raises(ModelTruncated) as raised:
        for chunk in client.stream("提取文字"):
            chunks.append(chunk)

    assert chunks == ["你"], "截断前已产出的内容应仍然可见"
    assert "接口地址" in str(raised.value), "提示里应引导检查配置"


def test_http_401_is_reported_as_auth_failure(base_url):
    _FakeModelServer.status = 401
    _FakeModelServer.sse_lines = ['{"error":{"message":"invalid x-api-key"}}']
    client = AnthropicClient(base_url=base_url, api_key="sk-bad", model="m")

    with pytest.raises(ModelAuthError):
        list(client.stream("提取文字"))


def test_a_404_points_at_the_address(base_url):
    _FakeModelServer.status = 404
    _FakeModelServer.sse_lines = ["404 page not found"]
    client = AnthropicClient(
        base_url=base_url, api_key="sk-test", model="m", attempts=1
    )

    with pytest.raises(Exception) as raised:
        list(client.stream("提取文字"))

    assert "接口地址" in str(raised.value), "404 时应提示检查接口地址"


# --- 思考预算 ------------------------------------------------------------


def test_sends_a_thinking_budget(base_url):
    """这类模型强制 adaptive thinking、关不掉，给个小预算才能少等几秒。"""
    _FakeModelServer.sse_lines = _sse_with_text()
    client = AnthropicClient(base_url=base_url, api_key="sk-test", model="m")

    list(client.stream("提取文字"))

    thinking = _FakeModelServer.received["body"].get("thinking")
    assert thinking is not None, "请求应带上 thinking 预算"
    assert thinking["budget_tokens"] > 0
    assert thinking["type"] == "enabled"


def test_the_thinking_budget_can_be_switched_off(base_url):
    _FakeModelServer.sse_lines = _sse_with_text()
    client = AnthropicClient(
        base_url=base_url, api_key="sk-test", model="m", thinking_budget=0
    )

    list(client.stream("提取文字"))

    assert "thinking" not in _FakeModelServer.received["body"]


def test_degrades_and_retries_when_the_endpoint_rejects_thinking(base_url):
    """端点不认 thinking 参数时，去掉它再试一次，而不是直接把错误甩给用户。"""
    _FakeModelServer.statuses = [400, 200]
    _FakeModelServer.sse_lines = _sse_with_text("好")
    client = AnthropicClient(
        base_url=base_url, api_key="sk-test", model="m", retry_delay=0.01
    )

    chunks = list(client.stream("提取文字"))

    assert chunks == ["好"]
    assert _FakeModelServer.requests == 2
    assert "thinking" not in _FakeModelServer.received["body"], "重试时不该再带 thinking"


# --- 空结果：不能静默返回 ------------------------------------------------


def test_a_thinking_only_response_is_reported_as_an_error(base_url):
    """模型只回思考、没吐出正式回答时，必须报错而不是静默返回空。

    静默返回空会被界面当成「识别完成」加一个空白框，用户完全看不出出了什么事。
    """
    _FakeModelServer.sse_lines = _sse_thinking_only()
    client = AnthropicClient(
        base_url=base_url, api_key="sk-test", model="m", attempts=1
    )

    chunks = []
    with pytest.raises(ModelResponseError) as raised:
        for chunk in client.stream("提取文字"):
            chunks.append(chunk)

    assert chunks == [], "本来就没有正式回答"
    assert "空" in str(raised.value)


def test_an_empty_response_is_retried_once_before_failing(base_url):
    _FakeModelServer.sse_lines = _sse_thinking_only()
    client = AnthropicClient(
        base_url=base_url,
        api_key="sk-test",
        model="m",
        attempts=3,
        retry_delay=0.01,
    )

    with pytest.raises(ModelResponseError):
        list(client.stream("提取文字"))

    assert _FakeModelServer.requests == 2, "空结果只重试一次，不跟着 attempts 反复重试"
