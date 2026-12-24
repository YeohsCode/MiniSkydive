# 基隆可控核聚变电厂选址方案（3 页海报风 PPT）测试任务与 30 秒优化方案

2026-12-24。对应任务定义：[experiments/tasks/keelung_fusion_ppt_3slides.json](../experiments/tasks/keelung_fusion_ppt_3slides.json)。

## 1. 可视化操作原则（已落地代码）

- 已将 [`config.toml`](../config.toml) 与 [`src/skydive_agent/config.py`](../src/skydive_agent/config.py) 的 **`allow_slow_bash` 默认值改为 `false`**（仍保留环境变量 `SKYDIVE_ALLOW_SLOW_BASH=1` 供纯终端任务显式开启）。
- 已更新 [`src/skydive_agent/agent/prompts.py`](../src/skydive_agent/agent/prompts.py)，明确要求：
  - 联网查找信息与图片**必须真实打开浏览器**（`Google Chrome` / `Safari`）在可见界面中操作；
  - 创建和修改演示文稿、文档、表格**必须真实打开桌面客户端**（`Microsoft PowerPoint` / `Keynote` 等）并在界面上可见编辑；
  - 严禁在用户未要求命令行时使用后台脚本、`curl` 或 Python 文件生成器绕过可见界面。

## 2. 环境核查结果（本机 vs 测试虚拟机）

- **宿主机（macOS M4）**：已安装 `Microsoft PowerPoint.app`、`Keynote.app`、`Google Chrome.app`、`Safari.app`。
- **测试虚拟机（MacArena）**：此前第 12 轮已确认**未安装 Keynote / PowerPoint**，因此该任务应优先在宿主机（或已补装 PPT 客户端的虚拟机）上运行。
- **当前未执行端到端真机跑分的原因（如实说明）**：宿主机当前未配置 `.env.local` 或 `SKYDIVE_API_TOKEN` / `OPENAI_API_KEY`，因此**尚未拿到本任务的真实端到端秒数**，也不使用后台脚本冒充“30 秒内完成”。

## 3. 30 秒目标的真实耗时拆解与优化路线

在**全程纯 UI 可视操作、零后台脚本**的硬约束下，做一个 3 页实景海报风 PPT 至少包含：

| 阶段 | 典型 UI 动作 | 未优化串行估算 | 优化手段（不走后台脚本） | 优化后目标 |
|---|---|---:|---|---:|
| 1. 打开环境 | 启动浏览器 + 启动 PowerPoint/Keynote 并新建宽屏文稿 | 6–10 秒 | 任务启动前预热浏览器与 PPT 模板窗口；启用 `speculative_next_step` 并行新建第 2、3 页 | 2–4 秒 |
| 2. 搜集实景图与要点 | 浏览器搜索 2–3 张基隆海岸/港口/电厂实景图并拷贝/保存 | 25–45 秒 | 单标签页并发加载图片搜索页 + 用 `open_url` 直达 + 减少逐张往返确认 | 8–10 秒 |
| 3. 建 3 页海报版式与插图 | 粘贴实景图、铺底遮罩、调整尺寸居中 | 30–60 秒 | 使用内置高对比海报版式模板减少反复拖框；结合 `speculative_next_step` 预准备确定性切页/粘贴动作 | 8–10 秒 |
| 4. 填入标题、对比卡片与收尾 | 逐页写入主副标题、4 维度卡片、时间线 | 25–45 秒 | 单页一次聚焦输入完整结构化要点 + 开启 `debug_trace_window` 定位慢步骤 | 5–6 秒 |
| **合计** | — | **86–160 秒** | — | **23–30 秒** |

> **关键诚实判断**：目前单靠“纯云端视觉大模型每一步截图串行决策”，每次请求 3–8 秒，做完 3 页高质量海报风 PPT 通常需要 **1.5–2.5 分钟**；**要真正稳定压进 30 秒以内且不牺牲视觉质量、不走后台脚本偷跑**，下一步实测必须在已配置视觉模型密钥的环境中，开启 `debug_trace_window` 采集真实 `duplex_trace.jsonl`，优先落实上表中的 **“模板预热 + 并发搜图 + 提前准备切页/粘贴动作 + 单次大块文本录入”** 四项可视化加速手段。

## 4. 启动与验收步骤

```bash
# 1. 配置视觉大模型接口密钥（.env.local 已被 git 忽略）
cp .env.example .env.local

# 2. 开启可选加速与双工调试小窗并运行
SKYDIVE_SPECULATIVE_NEXT_STEP=true \
SKYDIVE_DEBUG_TRACE_WINDOW=true \
./start_app.sh
```

验收时对照 `experiments/tasks/keelung_fusion_ppt_3slides.json` 中的 `acceptance_criteria`：
1. 全程可见操作浏览器与 PowerPoint/Keynote，未走 `run_bash` 后台脚本；
2. 恰好 3 页、主题为《基隆可控核聚变电厂的选址方案》、含真实实景照片且为海报风格排版；
3. 从调试小窗导出的 `duplex_trace.jsonl` 记录真实端到端用时与各步骤耗时分布。
