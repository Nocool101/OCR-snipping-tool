import base64
import http.client
import json
import time
import urllib.error
import urllib.request
import uuid
from typing import Iterator, Protocol
from urllib.parse import urlparse

USER_AGENT = "screenshot-ocr/0.1 (multimodal client)"

DEFAULT_ATTEMPTS = 3
DEFAULT_RETRY_DELAY = 0.4
DEFAULT_FIRST_TOKEN_TIMEOUT = 20.0

# Anthropic 协议要求每次请求带 max_tokens；给足额度，免得模型的思考块把回答挤没。
DEFAULT_MAX_TOKENS = 4096

ANTHROPIC_VERSION = "2023-06-01"

PROTOCOL_OPENAI = "openai"
PROTOCOL_ANTHROPIC = "anthropic"


class ModelError(Exception):
    """与模型通信失败。"""


class MissingApiKey(ModelError):
    """尚未配置 API Key。"""


class ModelAuthError(ModelError):
    """API Key 无效或被拒绝。"""


class ModelResponseError(ModelError):
    """模型服务返回了错误。"""


class ModelTimeout(ModelError):
    """请求超时。"""


class ModelNetworkError(ModelError):
    """网络不通。"""


class ModelTruncated(ModelError):
    """流在结束标记之前就断了。不是网络不通，而是协议层不完整。"""


def _image_media_type(image: bytes) -> str:
    if image.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image.startswith(b"GIF87a") or image.startswith(b"GIF89a"):
        return "image/gif"
    return "image/png"


def _status_hint(code: int) -> str:
    """给常见状态码补一句「下一步该改什么」。"""
    if code == 404:
        return (
            "；接口地址可能填错了：OpenAI 兼容服务要填到 /v1 这一层"
            "（如 https://api.minimax.cn/v1），Anthropic 兼容服务的地址里要带 anthropic"
        )
    return ""


class ModelClient(Protocol):
    def stream(self, instruction: str, image: bytes | None = None) -> Iterator[str]:
        """把指令（可带一张图片）交给模型，逐块产出回复文字。"""


class _StreamingClient:
    """流式客户端的共用骨架：重试、超时分级、失败分类。

    两种协议的差别只在「请求怎么拼」和「响应怎么拆」两处，其余完全一样，
    所以收在这里；子类只实现那两个方法。
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 60.0,
        session_id: str | None = None,
        attempts: int = DEFAULT_ATTEMPTS,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        first_token_timeout: float = DEFAULT_FIRST_TOKEN_TIMEOUT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._timeout = timeout
        self._session_id = session_id or uuid.uuid4().hex
        self._attempts = max(1, attempts)
        self._retry_delay = max(0.0, retry_delay)
        self._first_token_timeout = max(0.0, first_token_timeout)
        self._max_tokens = max(1, max_tokens)

    # --- 由子类实现的两处协议差异 ---

    def _build_request(
        self, instruction: str, image: bytes | None
    ) -> urllib.request.Request:
        raise NotImplementedError

    def _parse_events(self, response) -> Iterator[str]:
        raise NotImplementedError

    def stream(self, instruction: str, image: bytes | None = None) -> Iterator[str]:
        """逐块产出模型回复。

        连接被边缘节点偶发掐断时（一次约百分之几的概率）会重试，
        但**只在还没有产出任何文字之前**重试——已经吐字后再重试会重复输出。
        首个字迟迟不来（超过 `first_token_timeout`）也会断开重试**一次**：
        那多半是这次请求恰好落在了慢节点上，换条连接常常就快了。
        """
        if not self._api_key:
            raise MissingApiKey("尚未配置 API Key")
        timeout_retried = False
        for attempt in range(1, self._attempts + 1):
            produced = False
            try:
                for chunk in self._stream_once(instruction, image):
                    produced = True
                    yield chunk
                return
            except ModelTimeout:
                if produced or timeout_retried or attempt == self._attempts:
                    raise
                timeout_retried = True
                time.sleep(self._retry_delay)
            except (ModelNetworkError, ModelTruncated):
                if produced or attempt == self._attempts:
                    raise
                time.sleep(self._retry_delay)

    def _stream_once(
        self, instruction: str, image: bytes | None
    ) -> Iterator[str]:
        request = self._build_request(instruction, image)
        # 连接与首字用更短的超时兜住卡死的节点；首字到手后再放宽到完整超时，
        # 免得长回答被这个较短的期限误伤。
        opening_timeout = min(self._timeout, self._first_token_timeout)
        try:
            with urllib.request.urlopen(request, timeout=opening_timeout) as response:
                first = True
                for chunk in self._parse_events(response):
                    if first:
                        self._relax_timeout(response)
                        first = False
                    yield chunk
        except TimeoutError as exc:
            raise ModelTimeout("请求超时") from exc
        except urllib.error.HTTPError as exc:
            detail = self._error_detail(exc)
            if exc.code in (401, 403):
                raise ModelAuthError(f"鉴权失败（HTTP {exc.code}）{detail}") from exc
            raise ModelResponseError(
                f"模型服务返回错误（HTTP {exc.code}）{detail}{_status_hint(exc.code)}"
            ) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ModelTimeout("请求超时") from exc
            raise ModelNetworkError(f"网络错误：{exc.reason}") from exc
        except OSError as exc:
            # urllib 的 getresponse() 在它自己的 try 之外，服务端在返回响应前
            # 断开时抛出的 RemoteDisconnected 不会被包成 URLError，只能在这里接住。
            raise ModelNetworkError(f"网络错误：{exc}") from exc
        except http.client.HTTPException as exc:
            # BadStatusLine、IncompleteRead 等只继承 HTTPException，不是 OSError。
            raise ModelNetworkError(f"模型服务响应异常：{exc}") from exc

    def _relax_timeout(self, response) -> None:
        """首字到手后，把 socket 超时放宽到完整超时。

        读的是 urllib 响应的底层 socket；换个 Python/urllib 实现拿不到它时
        静默跳过，最坏也只是继续用较短的首字超时，不影响功能。
        """
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if sock is not None:
            sock.settimeout(self._timeout)

    @staticmethod
    def _error_detail(exc: urllib.error.HTTPError) -> str:
        try:
            raw = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            return ""
        if not raw:
            return ""
        try:
            return f"：{json.loads(raw)['error']['message']}"
        except (ValueError, KeyError, TypeError):
            return f"：{raw[:200]}"


class OpenAICompatClient(_StreamingClient):
    """OpenAI 兼容协议：`{base_url}/chat/completions`。

    图片以 base64 的 data URL 放进消息内容里，文本增量取 `delta.content`。
    """

    def _build_request(
        self, instruction: str, image: bytes | None
    ) -> urllib.request.Request:
        if image is None:
            content: str | list = instruction
        else:
            content = [
                {"type": "text", "text": instruction},
                {"type": "image_url", "image_url": {"url": self._data_url(image)}},
            ]
        body = {
            "model": self._model,
            "stream": True,
            "messages": [{"role": "user", "content": content}],
        }
        return urllib.request.Request(
            f"{self._base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "User-Agent": USER_AGENT,
                "x-opencode-session": self._session_id,
            },
            method="POST",
        )

    @staticmethod
    def _data_url(image: bytes) -> str:
        encoded = base64.b64encode(image).decode("ascii")
        return f"data:{_image_media_type(image)};base64,{encoded}"

    @staticmethod
    def _parse_events(response) -> Iterator[str]:
        """逐行解析 SSE。

        OpenAI 兼容协议以 `data: [DONE]` 收尾；没见到它就读到了 EOF，
        说明响应被干净地截断了（分块传输的异常截断会另外抛 IncompleteRead）。
        """
        for raw_line in response:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:") :].strip()
            if payload == "[DONE]":
                return
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            for choice in event.get("choices", []):
                content = choice.get("delta", {}).get("content")
                if content:
                    yield content
        raise ModelTruncated(
            "模型响应不完整（没收到结束标记），请检查接口地址与模型名是否正确"
        )


class AnthropicClient(_StreamingClient):
    """Anthropic Messages 协议：`{base_url}/v1/messages`。

    MiniMax 等厂商除 OpenAI 兼容端点外还提供 Anthropic 兼容端点（地址里带
    `anthropic`）。那套地址不能拼 `/chat/completions`——本类按 Anthropic 的
    消息格式发请求：图片走 base64 source，回答的增量从 `text_delta` 事件里取。
    """

    def _build_request(
        self, instruction: str, image: bytes | None
    ) -> urllib.request.Request:
        blocks: list[dict] = []
        if image is not None:
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": _image_media_type(image),
                        "data": base64.b64encode(image).decode("ascii"),
                    },
                }
            )
        blocks.append({"type": "text", "text": instruction})
        body = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "stream": True,
            "messages": [{"role": "user", "content": blocks}],
        }
        return urllib.request.Request(
            anthropic_messages_url(self._base_url),
            data=json.dumps(body).encode("utf-8"),
            headers={
                # 两种鉴权头都给：Anthropic 官方用 x-api-key，各家兼容网关
                # 多数也认 Authorization: Bearer。
                "x-api-key": self._api_key,
                "Authorization": f"Bearer {self._api_key}",
                "anthropic-version": ANTHROPIC_VERSION,
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "User-Agent": USER_AGENT,
                "x-opencode-session": self._session_id,
            },
            method="POST",
        )

    @staticmethod
    def _parse_events(response) -> Iterator[str]:
        """逐行解析 Anthropic 的 SSE。

        这套协议以 `message_stop` 事件收尾，没有 OpenAI 那样的 `data: [DONE]`；
        模型的思考过程走 `thinking_delta`，不算回答，只取 `text_delta`。
        """
        for raw_line in response:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:") :].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "message_stop":
                return
            if kind == "error":
                message = (event.get("error") or {}).get("message", "")
                raise ModelResponseError(
                    f"模型服务返回错误：{message}" if message else "模型服务返回错误"
                )
            if kind != "content_block_delta":
                continue
            delta = event.get("delta") or {}
            if delta.get("type") != "text_delta":
                continue
            text = delta.get("text")
            if text:
                yield text
        raise ModelTruncated(
            "模型响应不完整（没收到结束标记），请检查接口地址与模型名是否正确"
        )


def detect_protocol(base_url: str) -> str:
    """按接口地址判断该用哪套协议。

    地址的主机名或路径里出现 `anthropic` 就用 Anthropic Messages 协议，
    其余按 OpenAI 兼容协议。两套协议端点不同（`/v1/messages` 与
    `/chat/completions`），地址填错一层就是 404，所以按地址自动选。
    """
    parsed = urlparse(base_url.strip())
    probe = f"{parsed.netloc}{parsed.path}".lower()
    return PROTOCOL_ANTHROPIC if "anthropic" in probe else PROTOCOL_OPENAI


def anthropic_messages_url(base_url: str) -> str:
    """把基址拼成 Anthropic 的 `/v1/messages` 端点。

    容忍三种写法：`.../anthropic`（少一层 v1）、`.../anthropic/v1`（带 v1）、
    `.../anthropic/v1/messages`（已经写全）。
    """
    base = base_url.strip().rstrip("/")
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def resolved_endpoint(base_url: str) -> str:
    """按当前地址推断实际会请求的端点，供设置窗口提示用户。"""
    if detect_protocol(base_url) == PROTOCOL_ANTHROPIC:
        return anthropic_messages_url(base_url)
    return f"{base_url.strip().rstrip('/')}/chat/completions"


def build_client(
    base_url: str,
    api_key: str,
    model: str,
    timeout: float = 60.0,
    session_id: str | None = None,
    attempts: int = DEFAULT_ATTEMPTS,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    first_token_timeout: float = DEFAULT_FIRST_TOKEN_TIMEOUT,
) -> ModelClient:
    """按接口地址挑一个合适的客户端。

    设置窗口的「测试连接」与托盘里的实际识别走同一条路，都用这里挑，
    免得「测通了、真用却不通」。
    """
    options = {
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "timeout": timeout,
        "session_id": session_id,
        "attempts": attempts,
        "retry_delay": retry_delay,
        "first_token_timeout": first_token_timeout,
    }
    if detect_protocol(base_url) == PROTOCOL_ANTHROPIC:
        return AnthropicClient(**options)
    return OpenAICompatClient(**options)
