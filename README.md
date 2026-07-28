# chat2responses

最轻量的 Codex Responses 转 Chat Completions 本地兼容工具。无需安装第三方依赖，
无需部署服务，无需修改 Codex 安装文件，也无需把请求正文或密钥写入日志。

Codex CLI 仍按 Responses API 请求 `/v1/responses`，本工具在本机把请求转换为上游
`/chat/completions`，再把普通 JSON、流式 SSE、工具调用、usage 和错误转换回
Responses 格式。默认只监听 `127.0.0.1`，不会联网查询 Codex 配置格式。对
`~/.codex/config.toml` 只有一处自动改动：启动/停止时为 gpt-5.6 系列的 `model`
行加上/移除 `c2r-` 前缀（详见下文，可用 `--no-codex-model-sync` 关闭）。

## 依赖与启动

最少运行条件：

- Windows 10/11。
- Python 3.10 或更高版本，仅使用 Python 标准库。

无需 `pip install`，无需虚拟环境，无需 PySide、Qt、wxPython、Tkinter 或 PyInstaller。
双击 `start_chat2responses.cmd` 即可启动无控制台窗口的原生面板：

```powershell
.\start_chat2responses.cmd
```

也可以直接运行源码：

```powershell
pythonw .\chat2responses_gui.py
```

在面板中填写上游 URL 和 API Key 后点击“启动代理”。上游 URL 可以是 API 根地址、
带 `/v1` 的 base URL，或完整的 `/chat/completions` URL。面板还可以配置附加请求头、
监听地址、端口、超时、推理参数转换、token 字段、未知字段策略和流式返回选项。

“停止代理”会释放监听端口；关闭面板也会先停止代理。面板显示运行状态、请求数、
运行时长和日志，并通过单实例锁避免重复启动。

配置保存在源码同目录的 `chat2responses.config.json`，该文件是本机运行配置，默认不提交到 Git。
仓库提供 `chat2responses.config.example.json` 作为示例。勾选“记住 Key”时，API Key 使用
当前 Windows 用户的 DPAPI 加密；附加请求头也使用 DPAPI 加密。取消勾选后，Key 不写入
配置文件。配置文件中不会保存明文 Key。

Codex CLI 的手工配置示例单独放在 [CODEX_CONFIG.md](CODEX_CONFIG.md)。控制面板只会打开
该文件供查看，不执行其中命令；除上文的 gpt-5.6 前缀同步外，不修改任何 Codex 文件。

## 面板控件说明

| 控件 | 作用 |
| --- | --- |
| 上游 URL | 上游 API 根地址、带 `/v1` 的地址，或完整的 `/chat/completions` 地址。 |
| API Key | 作为上游 Bearer Token；不会发回 Codex，也不会写入日志。 |
| 显示 | 临时显示或遮住面板中的 API Key。 |
| 记住 Key | 用当前 Windows 用户的 DPAPI 加密 Key；取消后保存配置时移除已保存 Key。 |
| 附加请求头 | JSON 对象，例如 `{"HTTP-Referer":"https://example.test"}`；非空内容用 DPAPI 加密保存。 |
| 监听地址 / 端口 | Codex 连接本代理的本地地址；默认 `127.0.0.1:8765`。非回环地址会允许其它主机访问。 |
| 超时（秒） | 单次上游请求等待时间，默认 600 秒。 |
| 推理参数 | `auto` 按模型选择；`drop` 丢弃；`effort` 转为 `reasoning_effort`；`object`/`passthrough` 发送原 `reasoning` 对象；`enable_thinking` 转为布尔开关。 |
| Token 字段 | 把 `max_output_tokens` 转为 `max_tokens` 或 `max_completion_tokens`；`auto` 根据模型选择。 |
| 未知字段 | `drop` 丢弃 Responses 独有的未知字段；`pass` 原样发给上游，严格接口可能返回 400。 |
| 流式 usage | 给流式 Chat 请求加入 `stream_options.include_usage=true`，用于取回 token 和缓存统计。 |
| 拆分 `<think>` | 把正文开头的 `<think>...</think>` 转为 Responses reasoning 事件。 |
| 验证 TLS | 校验上游 HTTPS 证书；正常使用应保持勾选。 |
| 忽略系统代理 | 上游请求不使用 `HTTP_PROXY`/`HTTPS_PROXY` 等环境代理。 |
| 详细日志 | 把日志级别从 INFO 提升为 DEBUG；仍不记录请求正文或密钥。 |
| 启动面板后自动运行 | 下次打开面板时自动启动代理。 |
| 启动代理 / 停止代理 | 绑定或释放监听端口；关闭面板也会停止代理。 |
| 保存配置 | 把当前设置保存到 `chat2responses.config.json`；启动代理时也会保存一次有效配置。 |
| 复制本地 URL | 复制给 Codex 使用的 `http://监听地址:端口/v1`。 |
| 打开 Codex 配置说明 | 用系统默认编辑器打开 `CODEX_CONFIG.md`，不会执行或改写 Codex 配置。 |
| 停止日志输出 / 恢复日志输出 | 停止或恢复新增的面板日志；不影响代理流量、状态、请求计数和错误响应。该状态随有效配置保存。 |
| 清空日志 | 只清空当前面板中的历史显示。日志本来就不会写入磁盘。 |
| 请求 / 运行时长 | 显示当前代理进程收到的 Responses 请求数和本次运行时间。 |

检查运行状态：

```powershell
Invoke-RestMethod http://127.0.0.1:8765/healthz
Invoke-RestMethod http://127.0.0.1:8765/status
```

面板附带自检模式；它会验证 DPAPI、配置序列化、原生窗口构造以及 HTTP 服务启停：

```powershell
python -B .\chat2responses_gui.py --self-test
```

## Python 命令行模式

核心代理仍是单文件、零第三方运行依赖的 Python 脚本。需要命令行模式时：

```powershell
cd path\to\chat2responses
$env:CHAT2RESPONSES_UPSTREAM = 'https://api.example.com/v1'
$env:CHAT2RESPONSES_API_KEY = 'your-api-key'
python .\chat2responses.py
```

脚本优先用 `CHAT2RESPONSES_API_KEY` 给上游设置 Bearer Token。该变量为空时，
会转发 Codex 发来的 `Authorization`，因此也可以给 provider 配置 `env_key`。
Azure 等接口的 `api-key`、`x-api-key` 也会转发。其它固定请求头可以放在
`CHAT2RESPONSES_HEADERS_JSON` 中：

```powershell
$env:CHAT2RESPONSES_HEADERS_JSON = '{"HTTP-Referer":"https://example.test"}'
```

## 请求头透传

代理会保留 Codex 原始的端到端请求头和值，包括 `User-Agent`、`originator`、
`OpenAI-*`、`x-*`、trace 等客户端标识。不会再把 Codex 的 `User-Agent` 替换成代理名称。

仅下列内容必须按转换后的上游请求重建：

- `Host`、`Content-Length`、`Content-Type`、`Content-Encoding`。
- `Accept`、`Accept-Encoding` 以及 HTTP hop-by-hop 连接头。
- 面板填写了 API Key 时，`Authorization` 使用该上游 Key；没有填写时保留 Codex 原值。

附加请求头可显式覆盖同名端到端请求头和 `Authorization`，但不能覆盖正文传输与连接头。
请求正文仍需从 Responses 结构转换成 Chat Completions 结构，这部分不可能按字节原样透传。

## 转换范围

请求侧支持：

- `instructions`、消息、图片、文件、音频内容转为 Chat `messages`。
- `function`、`custom`、`tool_search`、动态 namespace 工具及其历史调用结果。
- `max_output_tokens`、采样参数、`tool_choice`、并行工具、结构化输出和 usage 选项。
- 流式请求自动补 `stream_options.include_usage=true`，避免很多兼容接口漏报 token。
- 没有工具时自动去掉 `tool_choice` 和 `parallel_tool_calls`，兼容严格上游。

返回侧支持：

- Chat 普通 JSON和 SSE 都可转为 Responses 格式。
- 完整生成 `response.created`、文本/推理增量、item done、`response.completed`。
- 聚合分片的并行 tool call 参数，并恢复 function、custom、tool-search 和 namespace。
- 映射 token、缓存 token、reasoning token、`length`/内容过滤状态和标准错误体。
- 可识别独立 `reasoning_content`，也可拆分正文开头的 `<think>...</think>`。

Responses 的 `previous_response_id`、`conversation`、`prompt`、
`context_management` 没有无损的 Chat 等价物，收到时会返回明确的 400，而不是静默丢失上下文。
Codex CLI 当前 HTTP 路径发送完整 `input`，正常使用不会依赖这些字段。

## gpt-5.6 系列模型：`c2r-` 模型名前缀

Codex CLI 0.145 起，模型名以 `gpt-5.6` 开头会被判定为官方 gpt-5.6 家族，改走
"服务端注入"模式：请求里不再携带 `tools` 和顶层 `instructions`（由 OpenAI 官方
后端在服务端注入）。转发到 Chat Completions 上游时模型收不到任何工具定义，
只能纯文字对话。

解决方式是给发往上游前的模型名保留原样、只让 Codex 侧的模型名避开家族判定。
代理会自动完成这件事：

- **启动时**（CLI 启动或面板"启动代理"）：自动把 `~/.codex/config.toml` 中
  `gpt-5.6` 开头的 `model` 值改为 `c2r-` 前缀形式（如 `c2r-gpt-5.6-sol`），
  Codex 因此落到未知模型家族，客户端自行携带完整 `instructions` 和工具集；
- **转发时**：剥掉 `c2r-` 前缀，上游收到的 `model` 仍是 `gpt-5.6-sol`；
- **停止时**（Ctrl+C、CLI 退出或面板"停止代理"/关闭面板）：自动把前缀移除，
  配置恢复原样。

同步逻辑只改动 `gpt-5.6` 系列的 `model` 行（含 `[profiles.*]` 内的），其余内容
逐字节保留，幂等且可重复执行；尊重 `CODEX_HOME` 环境变量。若代理进程被强制
杀死来不及还原，再次启动/停止一轮即可自动纠正，或手工删掉前缀。CLI 可用
`--no-codex-model-sync` 关闭自动同步，改为手工维护前缀。

请求头、凭证与其余参数保持原有透传行为，上游感知不到任何差异。模型名不以
`c2r-` 开头时转发行为完全不变。

## 可控参数

```text
--listen / --port             监听地址和端口，默认 127.0.0.1:8765
--timeout                     上游超时秒数，默认 600
--reasoning-mode              auto|drop|effort|object|passthrough|enable_thinking
--max-tokens-field            auto|max_tokens|max_completion_tokens
--unknown-fields              drop|pass
--no-stream-usage             不注入 stream_options.include_usage
--no-split-think-tags         不解析正文开头的 <think> 块
--no-env-proxy                忽略 HTTP_PROXY/HTTPS_PROXY
--insecure                    关闭上游 TLS 校验，仅用于临时诊断
-v                            输出字段级调试日志，不输出正文或密钥
```

默认 `reasoning-mode=auto`：OpenAI o 系列和 GPT-5 名称映射为
`reasoning_effort`，其它模型不额外发送推理参数。Kimi 一类需要布尔开关时可用
`--reasoning-mode enable_thinking`；OpenRouter 一类接受 `reasoning` 对象时可用
`--reasoning-mode object`。

默认只透传 Chat Completions 明确定义的通用字段。若上游有私有扩展，可用
`--unknown-fields pass` 原样传递未识别字段；严格接口可能因未知字段返回 400，
因此这不是默认值。

## 上游缓存影响

本工具是 Responses 到 Chat Completions 的结构转换代理，并非字节级透传。它不会发送
关闭 prompt cache 的参数，也不会在上游请求中加入随机时间戳或随机请求内容，因此持续通过
同一代理、同一模型发送相同前缀时，上游 Chat 接口自身的 prompt cache 仍可正常命中。

需要注意：直接调用 Responses 接口形成的缓存，通常不能与 `/chat/completions` 的缓存共用；
首次切换到本代理时缓存读取占比可能下降，后续稳定使用相同消息、system 指令、工具定义及顺序后
通常会恢复。模型、消息前缀、工具定义或上游供应商变化都会重新影响命中率，最终规则由上游决定。

如果上游返回标准 `prompt_tokens_details.cached_tokens`，或常见的
`cache_read_input_tokens`、`prompt_cache_hit_tokens`，代理会把它映射到 Responses 的
`input_tokens_details.cached_tokens`；`cache_creation_input_tokens` 会映射为
`cache_write_tokens`。上游不返回 usage、忽略 `stream_options.include_usage` 或使用未识别的私有字段时，
Codex 侧可能显示缓存 token 为 0，但这不等同于上游一定没有命中缓存。

## 自检

```powershell
python -B .\chat2responses.py --self-test
```

自检覆盖请求映射、reasoning、文本流、custom tool、usage、完成事件和非流式返回。

## 修改、升级与卸载

直接编辑 `chat2responses.py` 或 `chat2responses_gui.py`，关闭并重新启动面板即可生效，
没有编译或重新打包步骤。升级时替换这两个源码文件；保留
`chat2responses.config.json` 即可沿用本机配置。

工具没有安装服务、注册表项、计划任务或全局 Python 包。卸载时先关闭面板，再删除该目录；
如果希望保留设置，只需提前保留 `chat2responses.config.json`。

## 设计依据

实现按 2026-07-20 拉取的下列源码核对，而不是只做 URL 替换：

- [Codex Responses 请求结构](https://github.com/openai/codex/blob/678157acaa819d5510adfe359abb5d0392cfe461/codex-rs/codex-api/src/common.rs)
- [Codex Responses SSE 消费逻辑](https://github.com/openai/codex/blob/678157acaa819d5510adfe359abb5d0392cfe461/codex-rs/codex-api/src/sse/responses.rs)
- [Codex provider 配置 schema](https://github.com/openai/codex/blob/678157acaa819d5510adfe359abb5d0392cfe461/codex-rs/core/config.schema.json)
- [CC Switch 请求/非流式转换](https://github.com/farion1231/cc-switch/blob/613fef70bc7d5e35299b4131935f738c85765b35/src-tauri/src/proxy/providers/transform_codex_chat.rs)
- [CC Switch 流式转换](https://github.com/farion1231/cc-switch/blob/613fef70bc7d5e35299b4131935f738c85765b35/src-tauri/src/proxy/providers/streaming_codex_chat.rs)
- [new-api Responses 到 Chat 请求转换](https://github.com/QuantumNous/new-api/blob/5a6c53d4966b2e34690ab49f3dd19be01c88fdbe/service/relayconvert/internal/oai_responses/to_oai_chat_req.go)
- [new-api Chat 到 Responses 流式转换](https://github.com/QuantumNous/new-api/blob/5a6c53d4966b2e34690ab49f3dd19be01c88fdbe/service/relayconvert/internal/oai_chat/to_oai_responses_stream_resp.go)
- [Codex 官方配置参考](https://developers.openai.com/codex/config-reference)

## 边界

- 标准库没有 zstd 解码器；脚本接受普通 JSON和 gzip 请求体，不接受 zstd 请求体。
- 远端内建 web search、image generation 等 Responses 托管工具无法被普通 Chat 接口无损模拟。
- 多模态内容是否可用取决于上游 Chat 接口自身能力。
- `--insecure` 会取消 TLS 身份校验，不应长期使用。
