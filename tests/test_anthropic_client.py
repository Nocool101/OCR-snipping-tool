import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ocr_tool.model_client import (
    PROTOCOL_ANTHROPIC,
    PROTOCOL_OPENAI,
    AnthropicClient,
    ModelAuthError,
    ModelTruncated,
    OpenAICompatClient,
    anthropic_messages_url,
    build_client,
    detect_protocol,
    resolved_endpoint,
)


class _FakeModelServer(BaseHTTPRequestHandler):
    status = 200
    sse_lines = []
    received = None

    def do_POST(self):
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
    _FakeModelServer.sse_lines = []
    _FakeModelServer.received = None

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
    _FakeModelServer.sse_lines = _sse(
        ("message_stop", '{"type":"message_stop"}'),
    )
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
    _FakeModelServer.sse_lines = _sse(
        ("message_stop", '{"type":"message_stop"}'),
    )
    client = AnthropicClient(base_url=base_url, api_key="sk-test", model="m")

    list(client.stream("识别这张图", image=b"\x89PNG\r\n\x1a\nfake"))

    content = _FakeModelServer.received["body"]["messages"][-1]["content"]
    assert content[0]["type"] == "image"
    assert content[0]["source"]["type"] == "base64"
    assert content[0]["source"]["media_type"] == "image/png"
    assert content[0]["source"]["data"]


def test_jpeg_image_is_labelled_as_jpeg(base_url):
    _FakeModelServer.sse_lines = _sse(
        ("message_stop", '{"type":"message_stop"}'),
    )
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
