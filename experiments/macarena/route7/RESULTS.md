# 第七轮（路线 B）· 原版与流式调度版实测结果

2026-12-23 22:48–23:08，按[冻结协议](PLAN.md)完成[五道新题](tasks.json) × 2 组（`baseline` / `streaming`）= **10 次正式运行**。均使用干净上游 MiniSkydive `19013b5` 的 `SkyDiveRuntime.submit_text`、GPT-6.1 Terra low、**同任务会话复用**、`guest_open_a` 启动器、相同实时来宾窗口视频源和相同 `200ms + 180ms` 双重等待，**均不加载 0.8B 观察器**。

**核心结论：流式调度增益未验证（候选触发 0/70）。** 两组官方满分与严格确认成功率均为 **5/5**，后续回合会话复用均为 **100%**（`baseline` 61/61、`streaming` 65/65）。但 `streaming` 组中 `CANDIDATE_PROMPT` 虽已确认送达（首轮 `inputTokens` 每题稳定多出 **+215 至 +218** tokens），`GPT-6.1 Terra low` 在全部 70 次快速决策中**输出 `CANDIDATE:` 0 次**，因此未实际触发任何候选注册、条件核验或快路径派发。

## 逐题成绩与证据核对

时间单位为秒，排除来宾开机、初始化、评分延迟与事后盲读。`reuse` 统计排除首轮与终态盲读后的后续回合。

| 任务 | 应用 | `baseline` | `streaming` | 差值（`streaming - baseline`） | `baseline` / `streaming` 复用 | 候选生成 / 快路径派发 |
|---|---|---:|---:|---:|---:|---:|
| `0cbfcae1` | Safari 无痕浏览 | 39.36（1.0，12 次） | 42.49（1.0，12 次） | +3.13s（+8.0%） | 11/11 · 11/11 | 0 / 0 |
| `a204124e` | Reminders | 39.70（1.0，11 次） | 42.09（1.0，11 次） | +2.38s（+6.0%） | 10/10 · 10/10 | 0 / 0 |
| `89f88c8c` | Contacts | 59.03（1.0，13 次） | 47.57（1.0，13 次） | -11.47s（-19.4%） | 12/12 · 12/12 | 0 / 0 |
| `48a16605` | Finder + Reminders | 76.19（1.0，18 次） | 67.53（1.0，19 次） | -8.66s（-11.4%） | 17/17 · 18/18 | 0 / 0 |
| `5024b5cb` | Maps（`force_ec2` 本地运行） | 39.95（1.0，12 次） | 61.71（1.0，15 次） | +21.76s（+54.5%） | 11/11 · 14/14 | 0 / 0 |
| **五题平均** | — | **50.85s**（5/5） | **52.28s**（5/5） | **+1.43s（+2.8%）** | **61/61 · 65/65** | **0 / 0** |

### 可见证据逐题核查

1. `0cbfcae1`（Safari 无痕浏览）：两组终态盲读均确认 Safari 处于 **Private** 无痕窗口，显示 `huggingface/diffusers` 仓库（`Code` / `main`、`7,164 commits`、`7.6k forks`、`35.2k stars`），官方均 `1.0`。
2. `a204124e`（Reminders）：`baseline` 终态处于 `Completed` 列表可见 `Easter egg`（`1 Completed`）；`streaming` 终态停留在 `Reminders` 列表，显示 `All Reminders Completed` 与 `1 Completed`，未切入 `Completed` 列表但官方确认 `Easter egg` 在已完成集合内，均 `1.0`。
3. `89f88c8c`（Contacts）：两组终态均确认 `Work` 列表选中且联系人 `Yumi Asai` 手机为 `969-81`，官方均 `1.0`。
4. `48a16605`（Finder + Reminders）：两组终态均确认 `Reminders` 列表含全部 4 条未完成项（`Submit weekly report`、`Follow up on pending emails`、`Prepare zoom link`、`Prepare slides`），与背后预览的桌面 `TODO.txt` 顺序一致，官方均 `1.0`。
5. `5024b5cb`（Maps）：`baseline` 明确打开 Glasgow 城市卡片（`City · Scotland, United Kingdom`、`626,410`）；`streaming` 搜索框为 `Glasgow, Scotland`、窗口标题 `Anderston/City/Yorkhill, Glasgow — Glasgow`、地图定位格拉斯哥，但右侧列表中同时可见一条标为 `Permanently Closed` 的同名条目，保守单注记，官方均 `1.0`。

## 为什么 0/70 次触发候选？

1. **提示词已送达，排除注入故障**：逐题对比首轮 `terra_output.usage.inputTokens`：
   - `0cbfcae1`：10266 → 10484（+218）
   - `a204124e`：10264 → 10480（+216）
   - `89f88c8c`：10280 → 10495（+215）
   - `48a16605`：10276 → 10493（+217）
   - `5024b5cb`：10259 → 10477（+218）
2. **根因是提示词直接冲突与过度保守**：上游 `runtime.py` 第 47–50 行的 `_FAST_OUTPUT` 强制要求 `"Emit exactly one GUI command ... No thinking or prose."`，而我们在同一轮末尾追加的 `CANDIDATE_PROMPT` 仅将其写为 `"Optionally, on a SECOND line only when..."` 并附带严格 JSON schema。`GPT-6.1 Terra low` 在 70 次快速决策中全部遵循单行约束，未产生任何 `CANDIDATE:` 行。
3. **归因限制**：由于候选实际触发 0 次，上表 `50.85s` vs `52.28s`（`+2.8%`）以及单题 `-19.4%` 至 `+54.5%` 的波动均来自追加说明文本、模型随机性与操作路径差异（如 `5024b5cb` 为 12 vs 15 次请求），**不能据此评价流式调度器本身的速度或准确率**。

## 工程验证与故障留档

- 首次启动时 `GuestVision.generate()` 缺少 `extra=None` 参数，导致 `baseline-0cbfcae1-route7` 在 `0.1s` 内报 `TypeError`（0 次 Terra 调用），原目录已完整留档至本地 `runs/macarena/route7-crash-extra-sig/`；修复并断言签名一致后重新完成全部 10 次正式运行。
- 所有 10 份正式记录均通过 `audit.py` 严格校验与 `runs/macarena/route7-evidence.sha256` 封存。

## 下一步建议（未改动本轮冻结协议）

1. **修订候选生成方式并先做单题回归诊断（阶段 2）**：不要在保留 `"Emit exactly one GUI command"` 原话的同时再附加“可选第二行 JSON”。应二选一验证：
   - 方案 2A：在 `streaming` 的 `FAST_ACTION` 请求中替换（而非追加）`_FAST_OUTPUT` 段落，给出 1–2 个极简的 `CANDIDATE:` 正反例（例如 `open_app "Safari"` 后可准备 `hotkey CMD+L` / `wait`），先在**独立回归题**上实测候选生成率、首动作延迟、重叠时间与误发率；
   - 方案 2B：测试单独的轻量状态机/模板候选（仅针对 `open_app` / `open_url` 等明确启动动作的下一拍准备，不替主模型做未知定位），仍经 `StreamingScheduler` 与 `probe_guest_state` 严格核验。
2. 只有在回归题上观测到**真实候选生成 + 真实计算/执行重叠 + 弹窗/切窗/过期/前置失败零误发**后，再冻结第八轮新题做整题 `baseline` vs `streaming` 对照。
