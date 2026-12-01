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
# 首个文字之前的 socket 超时。服务端有时会「攒着不发」——实测坏节点会把事件
# 攒成 16~28 秒一批；这个期限要短于那个间隔，才能及早发现并换一条连接。
# 正常节点首个文字在 1.5~9.3 秒之间，12 秒留得住余量。
DEFAULT_FIRST_TOKEN_TIMEOUT = 12.0
# 单次请求「开始出字」前的总时长上限。socket 超时只管「两次读取之间隔多久」，
# 管不住「事件一直来、但迟迟不出字」的情形——所以再加一道总时长闸。
# 实测正常节点首个文字在 1.0~10.8 秒之间，30 秒留得住三倍余量；超过就换一条
# 连接重来。已经吐出字之后就不再受它约束：慢总比半截加报错强。
DEFAULT_TOTAL_TIMEOUT = 30.0

# Anthropic 协议要求每次请求带 max_tokens；给足额度，免得模型的思考块把回答挤没。
# 实测 M3.1-Flash 识别一张普通截图，思考量在 105–1143 tokens 之间浮动（该模型强制
# adaptive thinking，关不掉）。预算一旦被思考吃光，模型会带着 stop_reason=max_tokens
# 返回**一个字都没有**——4096 只够"通常"，这里留足十几倍余量。
DEFAULT_MAX_TOKENS = 16384

# Anthropic 协议里限制「思考」预算的参数。M3.1-Flash 强制 adaptive thinking、
# 关不掉：不带预算时，识别一张普通截图的思考量在 105–1447 tokens，识别要多等
# 好几秒；给出较小的预算后模型对简单截图几乎不思考，耗时从 ~10s 降到 ~1s。
DEFAULT_THINKING_BUDGET = 512

ANTHROPIC_VERSION = "2023-06-01"

# 请求成功却没有输出时给用户的提示——不能静默返回空，那会被界面当成「识别完成」。
EMPTY_RESULT_MESSAGE = "模型返回了空内容，没有输出任何文字，请重试"

# 某些 Anthropic 兼容端点不认 thinking 参数。记住这些地址，之后直接不带它发，
# 免得每次请求都先吃一发 400 再降级重试。
_UNSUPPORTED_THINKING: set[str] = set()

# OpenAI 兼容协议下的「关思考」参数：thinking = {"type": "disabled"}。豆包、
# GLM、DeepSeek 等国内厂商都按火山方舟这套写法。不关时模型先思考再回答，实测
# 识别一张普通截图，首字要多等 10~30 秒——有的模型思考量能到 5000 tokens。
# 同一地址下不同模型的支持情况并不一样（glm-5.3-flash 会直接 400），所以这类
# 记忆按「地址 + 模型名」记，而不是只按地址。
_UNSUPPORTED_THINKING_MODELS: set[str] = set()

# 关思考的请求体片段。思考与回答共用输出预算，关掉既快又省额度。
_DISABLE_THINKING_BODY = {"type": "disabled"}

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


def _thinking_key(base_url: str, model: str) -> str:
    """按「地址 + 模型名」记「不认 thinking 参数」这一事实。"""
    return f"{base_url}#{model}"


def _mentions_unsupported_thinking(message: str) -> bool:
    """错误信息是不是「不认 thinking 参数」。

    各家措辞不同：火山写「thinking.type disabled is not supported by this
    model」，OpenAI 写「Unrecognized request argument supplied: thinking」。
    只有既提到 thinking、又带「不认」类字样时才算，免得把别的错误误判成参数问题。
    """
    lowered = message.lower()
    if "thinking" not in lowered:
        return False
    return any(
        word in lowered
        for word in (
            "not supported",
            "unsupported",
            "unrecognized",
            "unknown",
            "invalid",
            "不支持",
        )
    )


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
        total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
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
        self._total_timeout = max(0.0, total_timeout)

    # --- 由子类实现的三处协议差异 ---

    def _build_request(
        self, instruction: str, image: bytes | None
    ) -> urllib.request.Request:
        raise NotImplementedError

    def _parse_events(self, response) -> Iterator[dict]:
        """产出 SSE 里的每个事件（已解成 dict）。"""
        raise NotImplementedError

    def _extract_text(self, event: dict) -> str:
        """从事件里取出属于「回答」的增量文字；没有就返回空串。"""
        raise NotImplementedError

    def _degrade(self, error: ModelResponseError) -> bool:
        """服务端不接受某个参数时的降级钩子。

        返回 True 表示已经改掉某个参数、可以再试一次；返回 False 表示照原样报错。
        """
        return False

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
        empty_retried = False
        for attempt in range(1, self._attempts + 1):
            produced = False
            has_text = False
            try:
                for chunk in self._stream_once(instruction, image):
                    produced = True
                    if chunk.strip():
                        has_text = True
                    yield chunk
                if has_text:
                    return
                # 请求成功、却一个字都没吐。多半是模型的思考吃光了输出预算，
                # 或服务端回了空壳。这种情况若空着返回，界面只会显示「识别完成」
                # 加一个空白框，用户完全看不出出了什么事——所以重试一次；
                # 仍然为空就明确报错，让界面给出手动重试的入口。
                if empty_retried or attempt == self._attempts:
                    raise ModelResponseError(EMPTY_RESULT_MESSAGE)
                empty_retried = True
                time.sleep(self._retry_delay)
            except ModelTimeout:
                if produced or timeout_retried or attempt == self._attempts:
                    raise
                timeout_retried = True
                time.sleep(self._retry_delay)
            except ModelResponseError as exc:
                # 服务端可能不接受某个参数（如 thinking）：降级后再试一次。
                if produced or attempt == self._attempts or not self._degrade(exc):
                    raise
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
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=opening_timeout) as response:
                first_text = True
                for event in self._parse_events(response):
                    # 总时长闸只在「还没开始出字」时生效：一旦已经在吐字，
                    # 就让它把话说完——慢总比半截加报错强。
                    if (
                        first_text
                        and self._total_timeout
                        and time.perf_counter() - started > self._total_timeout
                    ):
                        raise ModelTimeout(
                            f"请求超时（超过 {self._total_timeout:.0f} 秒仍未开始输出）"
                        )
                    text = self._extract_text(event)
                    if not text:
                        continue
                    if first_text:
                        # 收到第一个**文字**才放宽 socket 超时。之前保持较短的期限，
                        # 服务端「攒着不发」时能及早发现并换一条连接——实测坏节点会
                        # 攒批 16~28 秒，而换到快节点后同样的请求 2 秒就完成。
                        # 若一收到心跳就放宽，反而会放任坏节点一路拖到 80 秒。
                        self._relax_timeout(response)
                        first_text = False
                    yield text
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

    请求默认带 `thinking = {"type": "disabled"}`：豆包、GLM、DeepSeek 这类模型
    不关思考时会先想十几秒才出第一个字，而「截图取字」这种任务根本不需要思考。
    有的模型（如 glm-5.3-flash）不认这个参数，会自动去掉再试一次，并记住这个
    「地址 + 模型名」，之后直接不带它发。
    """

    def __init__(self, *args, disable_thinking: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        remembered = _thinking_key(
            self._base_url, self._model
        ) in _UNSUPPORTED_THINKING_MODELS
        self._thinking_supported = disable_thinking and not remembered

    def _degrade(self, error: ModelResponseError) -> bool:
        """模型不认 thinking 参数时去掉它，并记住这个组合。"""
        if not self._thinking_supported:
            return False
        if not _mentions_unsupported_thinking(str(error)):
            return False
        self._thinking_supported = False
        _UNSUPPORTED_THINKING_MODELS.add(_thinking_key(self._base_url, self._model))
        return True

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
        if self._thinking_supported:
            body["thinking"] = dict(_DISABLE_THINKING_BODY)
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

    def _parse_events(self, response) -> Iterator[dict]:
        """逐行解析 SSE，产出每个事件。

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
            if isinstance(event, dict):
                yield event
        raise ModelTruncated(
            "模型响应不完整（没收到结束标记），请检查接口地址与模型名是否正确"
        )

    @staticmethod
    def _extract_text(event: dict) -> str:
        for choice in event.get("choices", []):
            content = choice.get("delta", {}).get("content")
            if content:
                return content
        return ""


class AnthropicClient(_StreamingClient):
    """Anthropic Messages 协议：`{base_url}/v1/messages`。

    MiniMax 等厂商除 OpenAI 兼容端点外还提供 Anthropic 兼容端点（地址里带
    `anthropic`）。那套地址不能拼 `/chat/completions`——本类按 Anthropic 的
    消息格式发请求：图片走 base64 source，回答的增量从 `text_delta` 事件里取。

    还会带上 `thinking` 预算。这类模型强制 adaptive thinking 且关不掉，思考
    本身要花好几秒；对「截图取字」这种简单任务纯属浪费，给个小预算能让模型
    几乎不思考。若端点不认这个参数，会自动去掉它重试。
    """

    def __init__(self, *args, thinking_budget: int = DEFAULT_THINKING_BUDGET, **kwargs):
        super().__init__(*args, **kwargs)
        self._thinking_budget = max(0, thinking_budget)
        self._thinking_supported = self._base_url not in _UNSUPPORTED_THINKING

    def _degrade(self, error: ModelResponseError) -> bool:
        """端点不认 thinking 参数时去掉它，并记住这个地址。"""
        if not (self._thinking_supported and self._thinking_budget):
            return False
        if "thinking" not in str(error).lower():
            return False
        self._thinking_supported = False
        _UNSUPPORTED_THINKING.add(self._base_url)
        return True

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
        if self._thinking_supported and self._thinking_budget:
            body["thinking"] = {
                "type": "enabled",
                "budget_tokens": self._thinking_budget,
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

    def _parse_events(self, response) -> Iterator[dict]:
        """逐行解析 Anthropic 的 SSE，产出每个事件。

        这套协议以 `message_stop` 事件收尾，没有 OpenAI 那样的 `data: [DONE]`。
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
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "message_stop":
                return
            if kind == "error":
                message = (event.get("error") or {}).get("message", "")
                raise ModelResponseError(
                    f"模型服务返回错误：{message}" if message else "模型服务返回错误"
                )
            yield event
        raise ModelTruncated(
            "模型响应不完整（没收到结束标记），请检查接口地址与模型名是否正确"
        )

    @staticmethod
    def _extract_text(event: dict) -> str:
        """只取正式回答；模型的思考过程（thinking_delta）不算回答。"""
        if event.get("type") != "content_block_delta":
            return ""
        delta = event.get("delta") or {}
        if delta.get("type") != "text_delta":
            return ""
        return delta.get("text") or ""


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
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
    disable_thinking: bool = True,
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
        "total_timeout": total_timeout,
    }
    if detect_protocol(base_url) == PROTOCOL_ANTHROPIC:
        return AnthropicClient(**options)
    # disable_thinking 只给 OpenAI 兼容客户端：Anthropic 那套用的是思考预算，
    # 由 AnthropicClient 自己的 thinking_budget 管。
    return OpenAICompatClient(**options, disable_thinking=disable_thinking)
