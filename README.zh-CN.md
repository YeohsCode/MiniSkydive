# MiniSkydive

面向 macOS（Apple Silicon 优先）的实时双工桌面操作助手。支持**语音与文本双输入、原生语音播报回复、随时打断、可选的“提前准备下一步”加速调度、零大模型消耗的焦点输入框高亮与鼠标轨迹，以及独立的双工流实时调试小窗与性能日志**。

<p align="center">
  <a href="README.md">English</a> &nbsp;|&nbsp; <strong>简体中文</strong>
</p>

> 当前文档与分支 `codex/terra-stream-ablation` 的真实代码保持一致，请从源码构建运行。

本分支运行 `./start_app.sh` 打开[独立桌面](DESK.md)。已配置的 Apple Silicon Mac 也可双击 `app/build/MiniSkydiveDesk.app`。点选文本编辑、Safari 与计算器，或拖入来宾已安装的普通应用。拖到移出区可以撤销操作权。来宾拥有自己的鼠标、焦点和剪贴板。菜单栏可查看、隐藏或打断任务。原窗口、登录态和未保存内容留在本机，文稿请在退出前导出。

`./start_app.sh --hidden` 只显示菜单栏图标。短时间连续使用本地模型可加 `--keep-warm`，空闲 30 秒后释放权重，每题都会清空上下文。只有独立桌面提供这套隔离。原有服务端、MCP 和以前构建的客户端可能直接操作个人桌面。

桌面默认使用本地 35B。`./start_app.sh --desk --modelbest` 将来宾画面、指令、工具事件和静音音轨发给 ModelBest，由 MiniCPM-o 5.5 承担决策。两条路线的[实测与限制](experiments/stream_decision/RESULTS.md)分开报告。下面的语音、服务端和快捷键说明适用于原有客户端。

在 macOS 单窗口里测试 MiniSkydive 视觉主循环可用 `./start_app.sh --visual-terra --window 123`。请先阅读[启动和数据范围](STREAM.md)。该选项会把任务与所选窗口的图像历史交给 Terra，默认只读、无本地观察器。加 `--observer efficientstream-mlx` 只增加连续变化观察。没有 `--visual-terra` 的旧入口仍可能等待本地定位，不能作为原版对照。

[同题实测](experiments/macarena/observer_eval/RESULTS.md)未验证 0.8B 带来整题增益。[三页 PPT](experiments/macarena/observer_eval/SLIDES.md)没有合规完成样本。[过拟合检查](experiments/macarena/observer_eval/GENERALIZATION.md)说明历史结果的适用范围。

---

## 当前真实架构与数据流

```mermaid
flowchart LR
    U["用户交互\n文本输入 / 麦克风 16 kHz / Esc"] --> C["macOS 原生桌面客户端\nMiniSkydiveApp (SwiftUI)"]
    C -->|"松开后 input.audio.commit (16 kHz)"| V["整段转写（默认本地 SenseVoice）"]
    V --> S{"后端运行入口"}
    C -->|"input.text.append / nack"| S
    S -->|"stdio JSON 管道\n(start_stream.sh)"| SS["stream_session.py"]
    SS -->|"--visual-terra"| WT["WindowTask + SkyDiveRuntime\n所选窗口的图像历史和任务"]
    WT -->|"可选连续观察，仅提供变化证据"| WC["派发前检查与操作后视频核验"]
    S -->|"WebSocket 主运行时\n(兼容 24kHz 二进制与 16kHz JSON)"| RT["skydive_session.py + runtime.py"]
    RT --> SP["可选：提前准备下一步\nspeculative_next_step (当前配置开启)"]
    SP -->|"只读 macOS 状态检查\n无弹窗 / 应用匹配 / 非高风险"| E["桌面执行器"]
    SP -.->|"不满足 / 弹窗 / 过期 / 被打断"| L["大模型决策与核验"]
    L --> E
    E -->|"input.highlight / cursor.event\n(零大模型 token)"| O["屏幕透明覆盖层\n焦点输入框高亮 / 指针轨迹 / 点击波纹"]
    RT -->|"say / assistant.reply"| TTS["原生 AVSpeechSynthesizer\n语音播报（打断即停）"]
    RT -.->|"debug.trace (默认关闭)"| DBG["独立调试小窗 + JSONL 性能日志"]
    SS -.->|"debug.trace (默认关闭)"| DBG
```

### 核心流程设计

1. **双输入与原生语音回复**
   - **文本输入**：在悬浮栏直接输入指令回车提交（`input.text.append`），支持发送新文本时直接打断当前任务。
   - **语音输入**：macOS 浮窗和网页控制台默认关闭麦克风。按住麦克风时仅在本机内存中缓存音频，松开后一次发送给后端转写，按住期间不会根据半句话执行。`Esc`、断线或超过 20 秒会取消本次录音，不发送截断指令。首次授权后请重新按住说话。
   - **语音播报回复（TTS）**：通过 macOS 原生 `AVSpeechSynthesizer` 朗读回复（自动识别中英文），悬浮栏右侧可开关播报。按住麦克风或发送新文字会停止朗读。

2. **双工流与「提前准备下一步」（当前配置开启）**
   - 在 [runtime.py](src/skydive_agent/agent/runtime.py) 与 [speculative.py](src/skydive_agent/agent/speculative.py) 中实现可选调度器，仓库中的 `config.toml` 设置了 `speculative_next_step = true`，省略该项时默认关闭。
   - **macOS 条件动作组**：在支持像素坐标和新帧确认的原生执行会话中，`guarded_action_stages` 优先于单候选协议。主模型可流式输出最多 4 行 `STAGE`，只用于同一窗口内已显示的填表或选择操作。单个执行器依次核对窗口、控件原值、执行效果和新帧；失败即丢弃余项，交回主模型重规划。跨应用、下载、对话框等仍逐步决策。
   - **验收**：`VERIFY` 只请求主模型检查动作组画面与最新画面，不等于任务完成。`max_steps_per_task` 限制快速决策轮数，不是鼠标点击数或秒数。日志中的 `stage` 记录执行和中止原因。
   - **单候选回退**：设置 `SKYDIVE_GUARDED_ACTION_STAGES=0` 后重启，保留 `speculative_next_step`，允许模型通过 `CANDIDATE:` 行附带一个安全的下一步候选；流式过滤器实时剥离候选行。以下检查和预热适用于单候选模式。
   - **检查后执行**：下一步启动前通过只读 macOS 无障碍接口核对前台应用、窗口标题、无弹窗、焦点类型以及非高风险规则（拦截 `delete` / `remove` / `send` / `publish` / `pay` / `login` / `done` 等高风险动词；当前保留非高风险的点击与拖动）。全部满足时直接派发并跳过一次大模型请求，否则取消并回退给大模型。
   - **预热与防空查**：首次状态检查在首轮大模型思考期后台并发预热（热态检查约 0.09–0.14 秒），未满足前提的旧候选最多重查一次（`speculative_max_wait_probes = 1`）。

3. **随时打断（语音 / 文字 / 键盘）**
   - **文字打断**：发送新文字指令时立刻取消当前任务（`stop_current`）并切换新目标，同时作废未派发的预测候选。
   - **语音打断**：松开后按完整转写结果处理新要求。需要立刻停止当前操作时直接按 `Esc`。
   - **键盘急停**：按 `Esc` 取消当前录音、停止当前任务或清除屏幕标注。
   - **边界说明**：已经发出的单个鼠标/键盘动作或正在返回的单次模型请求无法半途撤回，打断作用于动作之间与下一行指令执行之前。

4. **零大模型消耗的界面可视化**
   - **焦点输入框高亮**：执行打字前由后端发送 `input.highlight`，客户端直接通过 macOS 无障碍接口读取真实焦点输入框矩形并绘制发光边框（2.2 秒自动淡出，**0 大模型 token**）。
   - **AI 鼠标指针、轨迹与点击波纹**：操作时在透明覆盖层绘制指针、渐隐移动轨迹线（普通移动青色虚线、拖动靛紫色实线）与点击扩散波纹。
   - **可复用演示录制工具**：[scripts/record_demo_with_cursor.py](scripts/record_demo_with_cursor.py) 可在明确授权临时录屏时，将虚拟机实时画面与指针轨迹、点击波纹合成为 H.264 MP4（项目默认纪律为测试不保存屏幕录像，也不要将视频提交进仓库）。

5. **双工流调试小窗与性能日志（默认关闭）**
   - 打开开关后弹出独立不抢焦点的悬浮调试窗（[DebugTraceWindowView.swift](app/Sources/MiniSkydiveApp/DebugTraceWindowView.swift)），实时分栏显示 **当前执行项**、**当前预测项**、**模型首字耗时** 与计数统计（执行次数、预测命中/就绪、拦截/取消）。
   - 同时以 JSONL 格式追加留存性能日志，便于事后统计耗时与命中率：
     - 桌面客户端：`~/Library/Logs/MiniSkydive/duplex_trace_<日期>.jsonl`（小窗底部提供“在 Finder 显示”按钮）
     - 主运行时：`<session_dir>/duplex_trace.jsonl`
     - 流式入口：`runs/duplex_trace_<时间戳>.jsonl`

---

## 两条后端入口说明

| 入口 | 通信方式 | 适用场景 | 音频格式 |
| :--- | :--- | :--- | :--- |
| [src/skydive_agent/stream_session.py](src/skydive_agent/stream_session.py) | `stdio` JSON 管道 | 现有 Swift 桌面客户端（`start_stream.sh`） | `input.audio.commit`，16 kHz PCM16 |
| [src/skydive_agent/api/skydive_session.py](src/skydive_agent/api/skydive_session.py) + [runtime.py](src/skydive_agent/agent/runtime.py) | WebSocket / HTTP | 主运行时与可选「提前准备下一步」加速开关 | `input.audio.commit`，兼容旧版流式客户端 |

---

## 关键配置开关

可通过 [`config.toml`](config.toml) 或环境变量控制（均默认关闭可选实验特性）：

| 配置项（`config.toml`） | 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `agent.speculative_next_step` | `SKYDIVE_SPECULATIVE_NEXT_STEP` | `true`（仓库配置） | 提前准备调度总开关 |
| `agent.guarded_action_stages` | `SKYDIVE_GUARDED_ACTION_STAGES` | `true`（仓库配置，省略时为 `false`） | macOS 条件动作组，依赖上面的总开关 |
| `agent.single_action_review` | `SKYDIVE_SINGLE_ACTION_REVIEW` | `false` | 实验选项。在有实时取帧接口的普通单步或原生 STAGE 模式下，允许主模型在最后一次输入后直接请求独立的画面核验。详见[协议和适用范围](experiments/macarena/observer_eval/revisions/REVIEW.md) |
| `agent.batch_actions_max` | `SKYDIVE_BATCH_ACTIONS_MAX` | `6`（仓库配置，省略时为 `0`） | 仅注入 `batch_guard` 时启用，原生 STAGE 优先。缺少监护时限制为单步。内置 macOS 执行器可提供本机控件事实和 `click_ax` |
| `context.recent_image_limit` | `SKYDIVE_RECENT_IMAGE_LIMIT` | `4`（仓库配置，省略时为 `0`） | 滞后批量裁剪旧内联截图（超过阈值一次性裁回 N 张，兼顾小请求体与高前缀缓存命中） |
| macOS 客户端 | `SKYDIVE_CAPTURE_DISPLAY_ID` | 未设置 | 指定 Quartz 显示器 ID 固定取帧；否则优先取前台窗口所在屏幕。显示器重新连接后请重新核对 ID。 |
| `agent.speculative_max_wait_probes` | — | `1` | 候选未满足条件时的最大重试检查次数，避免重复空查 |
| `agent.debug_trace_window` | `SKYDIVE_DEBUG_TRACE_WINDOW` / `MINISKYDIVE_DEBUG_TRACE` | `false` | 开启双工流调试小窗并记录 JSONL 性能日志 |
| `asr.mode` | `SKYDIVE_ASR_MODE` | `"local"` | 默认本地 `SenseVoice-Small int8`；也可切换 `http` / `ws` |
| `vad.backend` | — | `"silero"` | 本地 Silero ONNX 说话检测 |

---

## 快速开始（macOS 源码构建）

**环境要求**：macOS 14+（推荐 Apple Silicon）、Xcode Command Line Tools、Python 3.11+，以及支持视觉输入的 OpenAI 兼容大模型 API。

```bash
# 1. 安装 Python 依赖并准备本地环境
./install.sh

# 2. 在 .env.local 中填写 SKYDIVE_API_BASE_URL、SKYDIVE_MODEL 和 SKYDIVE_API_TOKEN（API Key）
cp -n .env.example .env.local

# 3. 填好配置后启动 API 主运行时
.venv/bin/python -m skydive_agent.cli serve --config config.toml
```

### 本地离线运行 `Qwen3-VL-4B-Instruct`（Apple Silicon MLX 4-bit）

如果希望在 Apple Silicon（16GB+ 统一内存）上完全离线运行视觉主模型，无需云端 API Key，可直接启用内置的 `vlm-serve`（基于 `mlx-vlm`，支持 OpenAI 兼容接口、`cache://` 图片去重、`VisionFeatureCache` 与按会话隔离的前缀 KV-cache）：

```bash
# 1. 安装 Apple Silicon MLX 可选依赖
.venv/bin/pip install -e ".[mlx]"

# 2. 下载 4-bit MLX 权重到本地忽略目录（约 2.95 GB，不入库）
.venv/bin/python -c 'from huggingface_hub import snapshot_download; snapshot_download("mlx-community/Qwen3-VL-4B-Instruct-4bit", local_dir=".local/models/qwen3-vl-4b-instruct-4bit")'

# 3. 启动本地 OpenAI 兼容视觉推理服务（默认监听 127.0.0.1:8000）
.venv/bin/python -m skydive_agent.cli vlm-serve --port 8000

# 4. 在另一终端启动 MiniSkydive 主运行时指向本地服务
.venv/bin/python -m skydive_agent.cli serve --config config.toml \
  --dialect qwen4 --llm-base-url http://127.0.0.1:8000/v1 \
  --model .local/models/qwen3-vl-4b-instruct-4bit
```

> **Apple Silicon M4 实测参考**（`mlx-community/Qwen3-VL-4B-Instruct-4bit`）：模型加载 **0.48 秒**，常驻内存 **2.88 GB**，推理峰值 **3.77–4.87 GB**；合成界面 `896×560` 冷图 TTFT **1.04 秒**、复用前缀 KV-cache 后降至 **144.8 ms**；真实 `1280×720` 桌面截图缓存前缀 TTFT **139.0 ms**。

上述数字只计首字。真实任务还包括多轮取图、执行与验收。图片裁剪、前缀变更或超过复用上限都会影响延迟。单独启动服务不会向 `/v1/stream/frame` 持续送帧。参见[长上下文实测](experiments/MLX_CACHE.md)与[原版单变量桌面对照](experiments/macarena/observer_eval/README.md)。

打开[本地控制台](http://127.0.0.1:8790/console)提交服务端任务。请勿提交 `.env.local`。当前分支的 `start_app.sh` 默认打开[独立桌面](DESK.md)，显式指定 `--window` 时转到[单窗口只读预览](STREAM.md)。

在 **系统设置 → 隐私与安全性** 中授予实际控制桌面的进程 **辅助功能** 和 **屏幕录制** 权限。只有使用语音输入才需要麦克风权限。

### 本地三页 PPT 验收

[历次 PPT 证据和耗时](experiments/macarena/observer_eval/SLIDES.md)分别列出文字输入、首次落盘、最后修改、运行结束和逐页核验。目前没有复核到 30 秒内的合格整题记录。隔离来宾中的 Impress 兼容性回归单列。

按[任务定义](experiments/tasks/yarlung_tarim_water_vapor_3slides.json)准备无私人信息的桌面，启动已配置模型的主运行时。关闭后台脚本，在终端执行：

```bash
SKYDIVE_RUN_VISIBLE_PPT=1 .venv/bin/pytest -s tests/test_visible_presentation.py
```

默认题为雅江水汽输送。可在测试命令前加 `SKYDIVE_PPT_TASK=qiongzhou`、`taiwan` 或 `tsushima`，三道桥梁题共用[施工方案评分规则](experiments/tasks/qiongzhou_bridge_3slides.json)。每题使用独立新会话。客户端和主运行时均需设置 `SKYDIVE_DESKTOP_TRIAL=1`、`SKYDIVE_CAPTURE_DISPLAY_ID=<实际显示器 ID>`、`SKYDIVE_TRIAL_START_APP='Google Chrome'`，先把新的 Chrome 空白窗口和 PowerPoint 启动页放在指定屏幕上。参见[耗时分析和验收口径](docs/desktop-ppt-latency.md)。

只有输入 `RUN` 才会操作真实电脑。测试只向本机运行时提交指令，不生成文件、不下载素材。MiniSkydive 必须在浏览器取图、在演示客户端编辑保存。确认成品后按回车停表，再逐项评分。必须全部通过且用时严格小于 30 秒；普通单元测试不计为实测成绩。

### 运行测试

```bash
# 提前准备调度器与调试追踪单元测试
PYTHONPATH=src .venv/bin/python tests/test_speculative.py

# 核心流式与会话回归（需安装 pytest）
.venv/bin/pytest -v tests/test_streaming_dispatch.py tests/test_post_action_fresh_frame.py tests/test_skydive_session.py
```

### 快捷键

| 快捷键 | 功能 |
| :--- | :--- |
| 按住麦克风 | 按住录音，松开发送，`Esc` 取消 |
| `⌥Space` | 显示 / 隐藏悬浮控制栏 |
| `⌥D` | 开启 / 退出屏幕绘画模式 |
| `Esc` | 停止当前任务（或在绘画模式下清除屏幕墨迹） |

---

## 实测数据与报告

[最新的上游对照](experiments/macarena/observer_eval/RESULTS.md)先跑干净上游，再只加实时观察。两次交叉复测中两组均分别通过 11/12、8/12。两轮共同成功的 7 道题平均耗时 74.79 秒和 74.51 秒，加上观察器冷启动后为 76.54 秒。整题增益未验证。

旧第 8–12 轮的 25 对官方任务都使用 Terra low 和同题会话复用，两侧均未启用 0.8B。对照满分 21 题、提前准备满分 20 题。20 对共同满分的平均用时从 30.46 秒降到 27.00 秒，12 对更快。[按历史提示的示例应用分组](experiments/macarena/observer_eval/GENERALIZATION.md)，排除重合应用后节时率从 11.4% 变为 6.3%。这是事后分析。

历史登记 35 个候选，其中 27 个直接返回动作，26 个能匹配实际输入和成功回执。另有 5 个因弹窗取消、1 个超时、1 个被替代、1 个缺终止记录。回执本身无法证明命中或任务完成。

完整报告：[docs/route12-web-drag-results.md](docs/route12-web-drag-results.md) · [experiments/macarena/streaming/SUMMARY.md](experiments/macarena/streaming/SUMMARY.md) · [STREAM.md](STREAM.md)

---

## 致谢与协议

感谢 **SkyDive** 在 macOS 桌面操控与原生悬浮交互设计方面提供的启发。本项目基于 [Apache-2.0 License](LICENSE) 开源。
