# 更新日志

本文件记录 screenshot-ocr 的版本变更。

## v1.0.0 — 2026-11-02

### 新增

- **支持 Anthropic 兼容接口**：原先只认 OpenAI 兼容的 `chat/completions`，把 MiniMax 等厂商的 Anthropic 兼容地址（如 `https://api.minimax.cn/anthropic`）填进设置会直接 404。现在按接口地址自动选协议——地址里带 `anthropic` 就走 Anthropic Messages 协议（`/v1/messages`），否则仍走 OpenAI 兼容协议（`/chat/completions`）。
- **设置窗口显示实际请求的 URL**：接口地址一改就实时显示这次会打到哪个端点、用哪套协议，填错一层能一眼看出来，不用等「测试连接」报错。

### 变更

- `model_client.py` 抽出共用的流式骨架（重试、超时分级、失败分类），两种协议各自只实现「请求怎么拼」和「响应怎么拆」两处。
- HTTP 404 的报错补上引导：提示接口地址该填到哪一层（OpenAI 兼容要填到 `/v1`，Anthropic 兼容地址里要带 `anthropic`）。

### 兼容与升级

- **旧配置无需改动**：原先填 OpenAI 兼容地址的用户照旧工作，未选协议时行为与旧版完全一致。
- Anthropic 兼容协议下同时发送 `x-api-key` 与 `Authorization: Bearer` 两种鉴权头，以适配各家网关；模型的思考过程（`thinking_delta`）不会混进识别结果。

## v0.1.1 — 2026-09-24

### 新增

- **API Key 加密保存**：保存在 `%APPDATA%\screenshot-ocr\settings.json` 里的 API Key 不再明文，改用 Windows DPAPI（`CryptProtectData`）以当前 Windows 账户加密，写入 `api_key_enc` 字段。不新增任何依赖——直接调用系统 `crypt32.dll`。

### 变更

- 配置文件字段由 `api_key` 改为 `api_key_enc`。
- 首次读取到旧版明文 Key 时自动加密并回写，只迁移一次，无需手工操作。

### 说明与限制

- 密文绑定当前 Windows 账户：把 `settings.json` 复制到其他账户、其他机器或其他平台后都解不开，会被视为「未配置」，需要重新填写 Key。
- 只防「配置文件被直接查看，或被拷贝、进备份、进版本库」这类静态泄露；以当前用户身份运行的其他程序仍可解密——这是本机单用户工具的合理上限。
- 加密仅在 Windows 上生效；从源码在非 Windows 平台运行时会退回明文存储。

### 升级注意

- 从旧版本升级无需额外操作：替换 exe 后首次运行，旧明文 Key 会自动迁移为密文。
