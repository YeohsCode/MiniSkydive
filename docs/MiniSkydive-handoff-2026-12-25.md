# MiniSkydive macOS 交接与状态总结 · 2026-12-25

> **2026-12-26 复核**　以下保留为历史交接。[逐份检查旧文稿和时钟](../experiments/macarena/observer_eval/SLIDES.md)后，七次批处理均暂停或用尽步骤。最后一次在 24.745 秒收到正文批次回执，47.19 秒落盘，184.98 秒暂停。现有证据不支持下文的 25–33 秒 PPT 整题成绩。模型首字、局部缓存时间和整题耗时分开统计。缓存复用受上下文上限及提交历史影响，未找到桌面主流程持续调用流式预灌接口的证据。用新结果做架构决策时，先看[桌面对照](../experiments/macarena/observer_eval/README.md)和[缓存检查](../experiments/MLX_CACHE.md)。

**核心进展：云端 Terra 主链路通过通用运行时优化与 AX 控件直达，将 3 页带图科普 PPT 压进 25–33 秒（中位首字 1.79s），屏幕画花 2/2 通过；本地 `Qwen3-VL-4B-Instruct-4bit` 已实现真正的多模态 O(1) 增量 KV-cache 与 `/v1/stream/frame` 实时视频帧预灌入（单轮从 17–26s 降至 2.39–4.19s），但 4B 稠密模型自身多步纠偏智商不足，未能独立完成 3 页复杂 PPT。** 新发布的 **MiniCPM-o 5.5（35B-A3B MoE，原生全双工 + LES 2.0）** 在架构上最贴合“实时视频流 + 小激活速度 + 大模型智商”，但目前仅开放 API，开源权重尚未放出。

> 按 [AGENTS.md](../AGENTS.md) 约定：本轮未在同一任务集上重跑未改造上游 `19013b5915ab38c379f2b08d48a160fa17e654bd`（A 组），因此**相对上游基线的观察器单变量增益未验证**。

---

## 1. 版本与本机环境状态

- **分支**：`codex/terra-stream-ablation`（已推送至 `origin/codex/terra-stream-ablation`）
- **本轮新增提交（基于 `3e1a6ac`）**：
  - `9ad7b0c`：`feat(runtime)` — 新增通用桌面事实便签（`desktop_facts.py`）、受监护多步阶段批执行（`batch_actions_max=6` + `batch_guard`）、滞后批量图片裁剪（`recent_image_limit=4`）、分段耗时观测；彻底删除图片传输特例 `image_transfer.py` 及硬编码。
  - `362ac41`：`feat(macos)` — 新增 macOS AX 可点击控件发现与 `click_ax "Label"` 原生点击（优先 `AXPress`，回退精确逻辑中心点）；`prompts.py` 改为优先 `Copy Image` + 确认 `Clipboard type: image` + `cmd+v` 直贴，解除强制走 `Save Image As` 嵌套文件框。
  - `6b60c0d`：`feat(mlx)` — 集成离线 `Qwen3-VL-4B-Instruct-4bit` 本地 OpenAI 兼容服务（`mlx_vlm_server.py`）、`skydive-agent vlm-serve` CLI、`pyproject.toml` `[mlx]` 可选依赖、单元测试及中英文 README。
  - `bff4535`：`feat(mlx)` — 绕过 `mlx_vlm 0.8.5` 在后缀含图时丢弃前缀缓存的限制，基于 `Qwen3-VL` `get_input_embeddings` + 3D M-RoPE `get_rope_index` 实现**真正多模态 O(1) 增量 KV-cache** 及 `POST /v1/stream/frame` 实时视频帧预灌入；同步修复 `parser.py` 引号后缀容错与 `runtime.py` `recall_history` 连续上限（最多 2 次）。
- **本机硬件与环境（macOS Apple Silicon M4）**：
  - **内存**：64 GB 统一内存；单屏 `2560×1440` 主屏。
  - **磁盘**：当前剩余约 **58 GiB**（下载新大模型前需关注空间余量）。
  - **权限**：`/Applications/Antigravity.app` 已授权辅助功能（`accessibility` / `post_event`）与屏幕录制（`screen_capture`）；已重新构建 `app/build/MiniSkydive.app`。
  - **本地权重目录（`.local/models/`，已 gitignore）**：`qwen3-vl-4b-instruct-4bit`（2.9 GB）、`minicpm-o-4_5-mlx-4bit`、`efficientstream-mlx`。
  - **Git 暂存**：`git stash` 中保留了一份 pull 前的 `scripts/run_keelung_ppt_terra.py` 本地实验改动。

---

## 2. 实测结果汇总

### 2.1 云端 `gpt-6.1-terra` + 方向 A（通用优化）

| 测试项 | 关键配置 | 实测结果 | 备注 |
| :--- | :--- | :--- | :--- |
| **3 页带图科普 PPT** | 批执行 + 滞后裁剪 + AX `click_ax` + 剪贴板直贴 | **25–33s** 完成搜图直贴排版并落盘（3 页各有不同实景图）；中位首字 **1.79s**；3 页纯文字写作 14s | 对比 12-24 基线（6 分 29 秒未完成、平均首字 17.66s）速度显著提升，但为多变量开发回归 |
| **屏幕画花（“在屏幕上给我画一朵花”）** | 打包后 `MiniSkydive.app` + Metal GPU 透明水彩渲染 | **2/2 成功**：10.65s / 11.73s（10 笔透明叠加） | 验证了原生客户端绘制与运行时联动正常 |

### 2.2 本地离线 `Qwen3-VL-4B-Instruct-4bit` + 多模态增量 KV-cache

| 指标 | 修复前（`mlx_vlm` 原生 APC） | 修复后（自研 3D M-RoPE 增量 KV-cache） |
| :--- | :--- | :--- |
| 模型加载 / 常驻内存 | 0.48s / 2.88 GB | 0.48s / 2.88 GB（峰值 3.77–4.87 GB） |
| 连续 5 轮新增图像 TTFT | 随历史线性膨胀（11s → 26s） | **恒定 1.01s → 1.09s**（O(1) 增量追加） |
| 真实 PPT 会话缓存命中与单轮耗时 | 缓存失效，17–26s/轮 | **命中率 91.4%–98.3%，单轮 2.39s–4.19s**（快 5×–7×） |
| **整题 3 页复杂 PPT 验收** | 未完成 | **未完成**：推理速度已达标，但 4B 模型在 `ax_control_not_found:Create` 后机械复读 4 轮不换策略，**多步纠偏智商不足** |

### 2.3 工程回归验证

- **Python 核心回归**：`75 passed`（通过 `PYTHONPATH=src:.venv/lib/python3.12/site-packages uv run --offline --no-project --python .venv/bin/python --with pytest` 运行；全量测试另有 16 项因 `.venv` 未安装 `silero-vad` 失败，与本轮改动无关）。
- **Swift 客户端单测**：`cd app && swift test -q`，`8 passed`。

---

## 3. 已排除路线与关键结论

1. **串行回合制主循环外挂 0.8B 旁路观察器**：在现有架构下仅能节省 1–3s，打包后的 `MiniSkydive.app` 也不强依赖 0.8B；问题瓶颈在于主模型首字耗时与无效回合，而非外挂小模型。
2. **强制浏览器 `Save Image As` 嵌套文件框**：macOS 3 层保存弹窗极易引发焦点丢失与保存卡死，已移除特例并改为通用 `Copy Image` + 剪贴板类型确认 + `cmd+v` 直贴。
3. **依赖 `mlx_vlm` 默认前缀缓存做多图长会话**：`mlx_vlm 0.8.5` 的 `_apc_suffix_is_text_only` 在后缀包含新图像时会放弃全部历史 KV-cache，导致越聊越慢；已在 `mlx_vlm_server.py` 用自研增量 KV-cache 解决。
4. **用 4B 稠密模型独立承担复杂多步桌面任务**：速度与内存已满足端侧要求，但遇到界面异常/控件名不匹配时缺乏换路能力，需更大有效容量（如 30B–35B 稀疏 MoE）或云端主模型。

---

## 4. 新模型调研：MiniCPM-o 5.5 评估

面壁智能 / OpenBMB 于 **2026-12-23** 发布 **MiniCPM-o 5.5**（原生全双工全模态 Agent，**35B-A3B MoE**，支持边听/看/说边通过 `OmniAgent-Flow` 调用工具，配套 `DuFlex` 与 `CPM-o Desktop`）。

| 部署方式 / 精度 | 预计磁盘体积 | 预计运行时内存 | 本机 M4 64GB（余 58 GiB 盘） | 普通 16GB / 24GB 业务机 |
| :--- | :--- | :--- | :--- | :--- |
| FP16 / BF16 原版 | ~70–75 GB | ~75–80 GB | ❌ 磁盘与内存均超标 | ❌ 不可行 |
| 8-bit 量化（全量常驻） | ~37–40 GB | ~42–46 GB（官方未优化基线 42.4 GiB） | ⚠️ 内存够，磁盘紧 | ❌ 内存不够 |
| **4-bit 量化（标准 MLX / GGUF）** | **~20–23 GB** | **~24–28 GB** | ✅ **推荐**（3B 激活速度快，不换页） | ❌ 16/24G 不够；32G 勉强 |
| **官方 LES 2.0 端侧引擎** | ~20+ GB（SSD） | **~7.58 GiB**（官方实测降 82%） | ✅ 极省内存（本机无需换页） | ✅ **16GB 可跑**（需官方引擎 + 高速 SSD） |

- **当前状态**：**仅上线官方 API 与在线体验，开源权重尚未发布**（HuggingFace 尚无 `MiniCPM-o-5.5` 权重或 MLX/GGUF 量化版）。
- **结论**：架构上最贴合“普通业务电脑本地实时视频流 + 35B 级智商 + 3B 级速度”，值得作为下一阶段主力候选；现阶段可先观望权重发布或申请官方 API 做同题能力验证。

---

## 5. 下一步建议

1. **补齐上游单变量基线（若需做论文/汇报级归因）**：在冻结的新题集上跑一次未改造上游 `19013b5915ab38c379f2b08d48a160fa17e654bd`（A 组），与当前主干形成严格可比数据。
2. **跟进 MiniCPM-o 5.5（API 预研 → 权重开源后本地接入）**：
   - 短期：若需提前验证其 GUI 操控与纠偏智商，可接入官方 API 跑一轮 3 页 PPT 同题测试；
   - 开源后：清理 `.local/models/` 旧缓存腾出磁盘，优先下载 **4-bit MLX** 接入本机 `mlx_vlm_server.py`（或直接评估官方 `CPM-o Desktop` / LES 2.0 端侧引擎对 16GB 业务机的支持）。
3. **巩固云端主链路泛化**：使用未参与调试的新原生应用与网页任务（如表单、表格、多窗协作）检验方向 A 的 `click_ax` + 桌面事实便签的泛化完成率与稳定性。
