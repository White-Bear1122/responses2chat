# Codex CLI 配置（手工维护）

此文件只保存可编辑的 Codex 配置示例。Chat2Responses 控制面板不联网查询 Codex
配置格式，不执行本页中的命令。对 Codex 配置文件唯一的自动改动是：代理启动/停止
时为 `config.toml` 中 gpt-5.6 系列的 `model` 行加上/移除 `c2r-` 前缀（见下文）。

下面的写法已用 Codex CLI `0.144.6` 验证。以后若 Codex 的 provider 配置格式有变化，
直接手工修改本文件即可。

## 仅当前命令生效

先在控制面板中启动代理，再运行：

```powershell
codex `
  -m YOUR_MODEL `
  -c 'model_provider="chat2responses"' `
  -c 'model_providers.chat2responses.name="Chat2Responses"' `
  -c 'model_providers.chat2responses.base_url="http://127.0.0.1:8765/v1"' `
  -c 'model_providers.chat2responses.wire_api="responses"' `
  -c 'model_providers.chat2responses.requires_openai_auth=false'
```

非交互调用：

```powershell
codex exec `
  -m YOUR_MODEL `
  -c 'model_provider="chat2responses"' `
  -c 'model_providers.chat2responses.name="Chat2Responses"' `
  -c 'model_providers.chat2responses.base_url="http://127.0.0.1:8765/v1"' `
  -c 'model_providers.chat2responses.wire_api="responses"' `
  -c 'model_providers.chat2responses.requires_openai_auth=false' `
  '只回复 pong'
```

把 `YOUR_MODEL` 替换成上游 Chat Completions 接口支持的模型名。如果控制面板中的
监听地址或端口不是默认值，同时修改 `base_url`。

## 手工写入 config.toml

需要长期使用时，可以自行把下面内容合并到 Codex 的 `config.toml`。操作前先检查已有的
`model`、`model_provider` 和同名 provider，避免覆盖自己的配置。

```toml
model = "YOUR_MODEL"
model_provider = "chat2responses"

[model_providers.chat2responses]
name = "Chat2Responses"
base_url = "http://127.0.0.1:8765/v1"
wire_api = "responses"
requires_openai_auth = false
```

上游 API Key 只配置在 Chat2Responses 控制面板中，不需要写入 Codex 配置。

## gpt-5.6 系列模型：`c2r-` 前缀自动管理

Codex CLI 0.145 起，模型名以 `gpt-5.6` 开头时客户端不再携带工具和系统提示词
（详见 README「gpt-5.6 系列模型」一节）。config.toml 里直接配置真实模型名即可：

```toml
model = "gpt-5.6-sol"
```

代理启动时会自动把它改写成 `c2r-gpt-5.6-sol`（让 Codex 客户端自己带上工具），
转发时还原为 `gpt-5.6-sol` 发给上游，代理停止时把配置改回原样。**改名发生在
Codex 读取配置之前才生效：先启动代理，再启动 Codex。** 其它模型名不受影响。

## 本地检查

默认地址下可用 PowerShell 检查代理状态：

```powershell
Invoke-RestMethod http://127.0.0.1:8765/healthz
Invoke-RestMethod http://127.0.0.1:8765/status
```
