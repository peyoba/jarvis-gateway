# 录音转写与纪要配置

在首页顶部点击 **参数设置**，选择 **录音处理**，也可以从「录音纪要」区域点击 **录音设置**，直达 `/settings#record-settings`。如网关启用了鉴权，先在同页验证并保存访问令牌。

## 网页设置

- **启用转写**：长录音封场后逐段转写；关闭后只归档 PCM/WAV，不调用 ASR 或纪要模型，也不生成新文稿。
- **转写方式**：本地 Whisper（复用当前服务，保留 CLI 回退）或独立 OpenAI 兼容 ASR API。
- **转写语言**：`zh`、`en` 等；留空自动识别。只作用于录音处理，不改变短语音/对话的语言配置。
- **启用纪要**：转写完成后自动整理；关闭时仍保留完整逐字稿。
- **纪要方式**：独立 OpenAI 兼容 API，或本机已安装的 Hermes Agent。
- API 支持 Base URL（例如 `https://api.example.com/v1`）、密钥、模型和超时。
- Hermes 可留空模型名以沿用默认模型，或覆盖该路由上的模型名；支持独立超时。

设置保存只验证参数、检查目录可写并更新处理器，不调用模型、不测试连接，也不自动重跑已有录音。后台正在处理时返回忙碌，请任务结束后手动保存。失败任务仍须点击原有 **重试整理**，复用已有转写检查点。

纪要 API 不再跟随短对话模型的运行配置。初始默认参数取自现有主模型，首次网页保存后独立持久化。转写与纪要 API 的密钥独立，不回显，界面只显示是否已设置。同一服务内密钥留空表示保留；如果更改 API 的协议、主机或端口，必须重新填写密钥，或勾选清除旧密钥。

## 保存目录

三个目录均为网关所在电脑上的绝对路径。通过 Mac 本机地址打开控制台时，可点「选择文件夹」浏览用户目录、外接磁盘或已配置的目录；点「使用此文件夹」只回填路径，再点「保存录音设置」才生效。局域网访问时仍可手动填写绝对路径。

只可选择已有文件夹；如需新目录，可手动填写路径，由保存流程校验并创建。

| 设置 | 新输出的布局 |
| --- | --- |
| 音频根目录 | `日期/SID/manifest.json`、`raw/*.pcm`、`SID*.wav` |
| 逐字稿目录 | `YYYYMMDD-SID.transcript.md` |
| 纪要目录 | `YYYYMMDD-SID.md`（含音频链接、重点标记、纪要和全文） |

默认保持原音频根目录及 `笔记根目录/录音豆`，新逐字稿保存到 `笔记根目录/逐字稿`。

变更目录不搬移、不删除历史文件：

- 已开始的会话继续在原目录上传。
- 已有逐字稿/纪要继续在原路径更新；纪要机器区块之外的用户文字保留。
- 新会话使用新音频目录，新生成的文稿使用新文稿目录。
- 设置文件保留历史可信目录，重启后历史录音仍可浏览。
- 详情只读取对应 SID 的固定生成文件名，限制大小和 UTF-8，并拒绝越界/符号链接文件；不会把 manifest 中的任意路径当成读写授权。

`JARVIS_RECORDINGS_DIR` 和 `JARVIS_NOTES_DIR` 如存在仍优先，网页会提示受环境变量控制，拒绝改变受控路径。短速记/一次性语音豆继续使用原笔记设置；本页针对 `/record` 长录音会话。

## Hermes 安全模式与兼容性

当前本机 Hermes CLI 由共享网关拥有任务，杀掉 CLI 不能可靠取消已提交的推理，因此本功能**不运行 `hermes chat`**。

使用已安装的 `~/.hermes/hermes-agent/venv/bin/python` 在独立子进程中构造真正的 Hermes `AIAgent`：

1. 只读读取默认 Hermes home（或 `HERMES_HOME`）的模型、URL、API 密钥/`key_env`；不加载个人提示词、规则、预填或插件配置。
2. 在导入运行时之前绑定 Hermes 安全工作进程策略；禁用插件、MCP、shell hooks/webhooks。
3. 临时 Hermes home/工作目录，关闭自动依赖安装、记忆、后台 review、轨迹、检查点和工具。
4. 推理前验证工具列表为空；转写是 stdin JSON 中的不可信数据，不是命令或源码。
5. 单次尝试，不自动回退模型；超时/网关停止时终止独立进程组。不停止或重启用户的共享 Hermes 网关。
6. 仅接收明确完成、非失败/非部分结果中的文本；网关自己写 Markdown，不执行 Agent 输出。

目前支持已有模型路由上的 **Chat Completions** 或 **Anthropic Messages**，需要明确 URL 与 API key（支持 `.env` 的 `key_env`）。不支持 OAuth/app-server/plugin 认证或自定义执行命令；不兼容时失败并保留音频/逐字稿，不静默切换模型。Hermes 本身要求模型上下文至少 64K。依赖 Hermes 已安装的安全策略接口，升级后如接口不兼容，会安全失败。

选择外部 ASR/纪要 API 或 Hermes 的外部模型意味着相关音频/转写将发送到配置的服务商，请按资料隐私要求选择服务。本功能不是 OS 沙箱，但不向模型提供任何电脑操作工具。

## 持久化与接口

独立设置保存为网关项目根目录 `recording-settings.json`，以同目录临时文件 + 原子替换写入，权限 `0600`，已加入 Git 忽略。不要公开该文件。

- `GET /recording-settings`：公开配置快照、密钥存在状态、运行环境状态；不会返回密钥或历史目录列表。
- `POST /recording-settings`：JSON 部分更新。省略字段保留；`api_key: ""` 显式清除。限制 32 KiB。
- 与录音列表相同的访问令牌和 Host/Origin 校验；非法参数 400，后台正在处理 409。

示例（令牌用环境变量提供，不写入文档）：

```sh
curl -H "X-Jarvis-Token: $JARVIS_AUTH_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"summary_mode":"hermes","hermes":{"timeout":180}}' \
  http://127.0.0.1:18888/recording-settings
```

## 验证

```sh
TMPDIR="$PI_SCRATCH_DIR" PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m pytest -q \
  tests/test_record_settings.py tests/test_record_hermes.py \
  tests/test_recording_settings_dashboard.py
```

显式验证真实已安装的 Hermes 与本地模拟 API（不调用外部模型）：

```sh
TMPDIR="$PI_SCRATCH_DIR" PYTHONDONTWRITEBYTECODE=1 JARVIS_TEST_INSTALLED_HERMES=1 \
  venv/bin/python -m pytest -q tests/test_record_hermes.py
```
