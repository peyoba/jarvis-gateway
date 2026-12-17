# 长录音豆：持久化上传、后台转写与 Obsidian 归档

本契约覆盖本轮 ESP32-S31/TF 断网补传；替代历史记录中“内存游标、重发 409、重启就封场、转写后删 WAV”的行为。不改短问答/打字入口，不要求新增真实配置，不接飞书、不提供实时 partial 或批量管理。

## 1. 固件上传契约

所有 `/record` GET/POST 沿用 Host/DNS-rebinding、同源/非 cross-site 和 `X-Jarvis-Token` 或 `Authorization: Bearer …` 安全限制。返回 **JSON**，不是 `/chat` 的二进制语音包。

`session` 必须是 1–64 个 `A-Za-z0-9_-` 字符，全局唯一；同 ID 永远代表同一场录音（包括跨日期/网关重启）。不要给新录音复用已 finalized 的 ID。

| 请求 | Body | 成功结果 |
|---|---|---|
| `GET /record?session=ID` | 无 | 200：查询状态/协商游标；不存在为明确 404 |
| `POST /record?session=ID&open=1` | **空** | 200：新建或原地恢复/查询，不截断、不创建重名录音；已封场返回 finalized |
| `POST /record?session=ID&seq=N` | 原始 PCM | 200 `status=appended` 或 `status=duplicate`，均返回 `expected_seq` |
| `POST /record?session=ID&mark=1` | JSON，见下 | 200 `status=marked`；相同标记重发为 `duplicate`，不消耗 seq |
| `POST /record?session=ID&final=1` | **空** | 200 `status=finalized,state=finalized,processing_state=queued`（首次）；音频已落盘，后台处理不阻塞回包 |
| `POST /record?session=ID&retry=1` | **空** | 将处理 error 显式重新排队，200；亦支持 `final=1&retry=1` |

一个 POST 只选 open、seq、mark 或 final/retry 一类动作；混用 mark/seq 等返回 400，JSON 标记绝不会写成 PCM。`open/final/mark/retry` 仍兼容 `1/true/yes`。open/final/retry 非空 body 返回 400。

### PCM、顺序与 ACK

- PCM 必须 **16000 Hz、单声道、有符号 16-bit little-endian**；30 秒为 **960000 bytes**。TF 若保存 WAV，上传时必须跳过容器头，不要发送 WAV/Opus/WebM/MP3。
- 单请求 body 上限 **8 MiB**；超限 413，奇数字节 400，不支持 Transfer-Encoding/chunked。非空 PCM 请求必须有唯一、正确的 Content-Length。
- 可不带 Content-Type；支持 `application/octet-stream`、`audio/pcm`、`audio/raw`。如声明 rate/channels/bits/format/endianness，必须匹配上述 PCM 格式，否则 415。
- 第一块 `seq=0`，以后严格连续；seq 对应**上传块**，不对应网关 60 秒 WAV 段。最后不足 30 秒的块也占一个 seq。
- 同 seq、相同原始音频 **SHA256 + 字节数**：HTTP 200 `status=duplicate`，不追加第二遍。内容不同：409 `error="seq content conflict"`。跳号：409。两种 409 的 JSON 均有 `expected_seq`。
- 成功 ACK 只在原始 PCM journal、WAV 与 manifest 内容及目录全部 fsync 后发出。503/断线/超时不等于确认；保留 TF 块并重试同 ID/seq/原始字节，或先 GET。
- 崩溃发生在原始 PCM 已持久化、manifest 未提交的窗口时，网关会从 journal **向前恢复**；因此重启后的 expected_seq 可能已经前进，重发仍安全。
- 已 finalized 场的旧 seq 相同内容仍可重复确认；不能追加新的 seq。重复 final 不重新调用 ASR/LLM，不重复归档；error 不会因重复 final 被隐式重试。

建议固件流程：持久化 session ID 和“seq → TF 原始块”的映射 → GET（404 则 open）→ 从 expected_seq 补传已封 TF 块 → 上传最后一块 → 补传所有 mark → final → GET 轮询处理状态。不要用总秒数代替 seq；不同长度块要保持原映射。final 的 queued 表示**上传已封场**，不表示转写/纪要已经成功。

### 重点标记

```json
{"at_ms": 90500, "label": "重要结论"}
```

`at_ms` 是从录音起点计算的非负整数毫秒（不能是 bool/浮点/字符串），不能超过整场最大预算。label 可省略，最长 120 字符，不含控制字符；请求 JSON 上限 4096 bytes。以 `(at_ms, trim(label))` 去重并返回稳定 marker_id。

允许 TF 离线标记的位置暂时超前于已上传音频：GET 中 `position.pending=true`，上传到该位置后自动解析为 `file/segment/offset_ms/seq`；manifest 保留原 at_ms、at_sample、id、label。新标记只能在 open 状态添加；封场后相同标记重发仍是 200 duplicate，新标记 409。固件必须在 final 前上传/确认标记。

## 2. 查询与处理状态

GET 和成功的上传/control ACK 都包含：

- `session`、`state`（open/finalized）、`expected_seq`、`seconds`；
- `files`：现存 WAV 或 `.wav.part` 的本地路径；`audio` 额外提供每段 start_ms/end_ms/seconds/sealed；
- `markers`：音频相对时间和可追溯 position；
- `processing_state`：queued/transcribing/summarizing/ready/error；
- `transcript_file`、`note_file`、`error`：未生成/无错误时为 null；
- `max_seconds`、`segment_seconds`：当前场的预算（重启后保留建场时的值）。

open 场也显示 queued，但**只有 finalized 场才进入 Worker**。首次 final 在音频和排队状态已持久化后立即返回；Worker 不获取短对话 turn_lock。GET 可见完整进度，无需等待模型。

Worker 单线程逐 WAV 段复用既有 `ASRManager`：常驻本机 Whisper 优先，CLI 回退；不会把六小时音频读进 RAM。增益前用 1 秒窗口累计去直流 RMS，跳过明显静音，另过滤固定幻听/退化重复。转写保留每段的起止相对偏移；**时间精度为分段级，不宣称逐词时间戳**。

每段转写完成即持久化 manifest 检查点和全量逐字稿。结构化纪要复用既有 LLMManager：全文按最多 6000 字切块，逐块总结，再分层合并所有块，不仅截头 1500 字。LLM 配置若指云端，转写文本仍会发往已配置服务商；没有新增 key/授权。可关闭纪要避免该外发。

错误代码包括 `asr_unavailable`、`asr_failed`、`audio_read_failed`、`audio_format_error`、`summary_failed`、`transcript_write_failed`、`note_write_failed`、`manifest_write_failed`。模型异常详情/凭据不放进 error。ASR/LLM/笔记失败不删除音频和已有转写；summary_failed 仍可查 transcript_file/note_file。`retry=1` 复用已完成 ASR 检查点，不重复转写整场。

重启会恢复 queued/transcribing/summarizing 的 finalized 任务；ready 不重复处理，error 保持可查询并等待显式 retry，避免无限重试。损坏/含糊的 manifest 返回 503 并保留原件，不允许 open 覆盖。

## 3. 文件布局与保留

```text
recordings_dir/YYYYMMDD/ID/
  manifest.json                    # atomic rename + file/directory fsync
  raw/00000000-<sha256>.pcm         # 每上传块不可变的原件/journal，默认保留
  ID.wav                           # 已封无损段
  ID-2.wav.part                    # 未封段，已有正确 WAV 头，可继续写
  ID.transcript.md                 # 全量、带偏移和所有音频链接的逐字稿
notes_dir/录音豆/YYYYMMDD-ID.md       # 每场一个专用笔记
```

Markdown 包含全部音频链接、重点标记及文件/seq 位置、全文、可选议题/结论/待办/风险和清楚的处理错误。重试只替换 `<!-- jarvis-record:ID:begin -->` 到 end 的机器区块，保留区块外用户手写前言/尾注，不往公共 `录音豆.md` 反复追加同场。

**原始 PCM 和无损 WAV 都不自动删除**。6 小时原始 PCM 为 691.2 MB，保留两份音频约需 **1.38 GB**，另留 manifest/文本空间。异常 WAV 修复前保留 `.recovered-*` 原文件。升级前没有 manifest 的旧 `.wav.part` 仍尽力封口保全，但不能凭空恢复旧的内存 seq/场 ID；GET 为 404，不能把旧文件当作已确认的新会话。

## 4. 配置（均有兼容默认值）

`board` 增加：

| 字段 | 默认 | 安全范围 |
|---|---:|---|
| record_segment_seconds | 60 | 整数 1–120，且不大于 record_max_seconds |
| record_max_seconds | 21600 | 整数 1–21600（默认六小时） |
| record_summary_enabled | true | bool；false 只转写归档，不调用 LLM |
| record_silence_rms | 40 | 整数 0–1000；0 禁用 RMS 预过滤 |

原有 notes_dir/recordings_dir 和环境变量覆盖继续生效。旧真实配置缺少新字段照常启动；本轮不修改实际 config.json。

## 5. 一次性 note=1 修复

`/chat?note=1`（及 `/type?note=1`）仍保持原有二进制回包：大端 uint32 JSON 长度 + JSON meta + PCM。不足 3 秒在 ASR **之前**判为 too_short，不归档；有效录音先 fsync 原始无损 WAV，再调用 ASR。音频/笔记持久化失败不回 kind=ok，分别给 audio_archive_failed/note_write_failed；ASR 不可用或未识别时已存音频不会删除。

一次性音频改为 `bean-<raw-pcm-sha256>.wav`，跨日期/重启同 PCM 重试复用一份。笔记用该音频身份精确去重；已归档重试不重做 ASR。不同音频即使得到相同或互为 substring 的转写，也会分别记录。一次性纪要仍 best-effort；原短问答/输入和二进制包格式不变。

## 6. 离线回归

测试不访问真实 ASR/LLM、凭据、桌面或部署服务，音频/笔记全在 pytest 临时目录。覆盖重启续传、原件/journal恢复、丢 ACK 重发、SHA256 冲突/跳号、fsync、mark、final 异步及短问答共存、ASR/LLM/笔记失败保原件、显式重试、全量摘要、重复归档和旧配置兼容。

```sh
cd Jarvis-Gateway
TMPDIR="$PI_SCRATCH_DIR" PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m pytest -q tests/test_record_stream.py tests/test_record_worker.py tests/test_bean_digest.py tests/test_board_features.py tests/test_audio.py tests/test_wire_protocol.py tests/test_server_routes.py tests/test_security.py tests/test_config.py -o cache_dir="$PI_SCRATCH_DIR/pytest-cache-record"
TMPDIR="$PI_SCRATCH_DIR" PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m pytest -q -o cache_dir="$PI_SCRATCH_DIR/pytest-cache-record"
```

硬件 TF/六小时真机录制、真实模型质量和 Obsidian 路径配置仍需主代理/硬件联调；本轮不操作部署服务或飞书授权。
