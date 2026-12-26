# 第八轮（路线 B · `speculative_v2`）· 原版与流式调度版实测结果

2026-12-23 23:42 – 2026-12-24 00:03，按[冻结协议](PLAN.md)完成[五道全新未调试题](tasks.json) × 2 组（`baseline` / `streaming`）= **10 次正式运行**。均使用干净上游 `19013b5` 的 `SkyDiveRuntime.submit_text`、GPT-6.1 Terra low、**同任务会话复用**、`guest_open_a` 启动器和相同 `200ms + 180ms` 双重等待，**均不加载 0.8B 观察器**。

**核心结论：路线 B 已首次真机跑通（正例提速显著、弹窗拦截安全），跨批次整题增益待复验。**
- 在多步确定性任务 `3af2b777`（Web + Calculator）上，Terra 真实生成并注册 **9 条候选（另 1 条被构建器安全拒绝）**，其中 9 次通过探针并免去本轮 Terra 调用，8 次匹配成功输入回执，`terra_calls` 从 **25 降至 15**，端到端用时从 **94.68s 降至 70.08s（-24.60s，-26.0%）**。但该题两组官方评分均返回 `0`（盲读均明确显示正确结果 **`80.8`**），故保留官方 `0` 分不混入共同官方满分均值。
- 在 `1329d65e`（Maps 设置）上，首次启动弹出真实通知提示框，`guest_probe.py` 准确测出 `modal_visible: True`，调度器当场**取消**待发的 `hotkey CMD+,`（`modal_intercepted`），零盲打并回退 Terra 后取得满分 `1.0`。
- 在其余 3 道官方满分题上，`streaming` 均保守未发候选（`reg=0`），因此共同官方满分 4 题的平均用时差（`30.92s → 26.73s`，`-13.5%`）**不能归因于快路径派发**。

## 逐题成绩与候选统计

| 任务 | 应用 | `baseline` | `streaming` | 差值 | 复用（`base`/`stream`） | 历史计数（`reg/rej/fast/ver/can`） | 旧 overlap 字段（ms） |
|---|---|---:|---:|---:|---:|---|---:|
| `6ddeb5ae` | Stocks | 42.86s（1.0，9 次） | 29.38s（1.0，8 次） | -13.48s（-31.4%） | 8/8 · 7/7 | `0 / 0 / 0 / 0 / 0` | 0.0 |
| `0e224b29` | Dictionary | 26.87s（1.0，6 次） | 25.74s（1.0，6 次） | -1.13s（-4.2%） | 5/5 · 5/5 | `0 / 0 / 0 / 0 / 0` | 0.0 |
| `23c1acf7` | System Settings | 32.38s（1.0，5 次） | 25.19s（1.0，5 次） | -7.19s（-22.2%） | 4/4 · 4/4 | `0 / 0 / 0 / 0 / 0` | 0.0 |
| `1329d65e` | Maps | 21.56s（1.0，5 次） | 26.62s（1.0，4 次） | +5.06s（+23.5%） | 4/4 · 3/3 | `1 / 0 / 0 / 0 / 1 (modal)` | 0.0 |
| `3af2b777` | Web + Calculator | 94.68s（0*，25 次） | 70.08s（0*，24=15T+9F） | -24.60s（-26.0%） | 24/24 · 14/14 | `9 / 1 / 9 / 9 / 0` | **4,905.9** |
| **共同官方满分 4 题均值** | — | **30.92s**（4/5） | **26.73s**（4/5） | **-4.18s（-13.5%）** | **21/21 · 19/19** | `1 / 0 / 0 / 0 / 1` | 0.0 |

`*` **`3af2b777` 评分口径注记**：两组终态盲读均明确确认 Calculator 显示了正确结果 **`80.8`**（`baseline`：`3+12÷5×12+91×7÷13 = 80.8`；`streaming`：`12÷5×12+3+91×7÷13 = 80.8`），但官方脚本检查 `defaults read com.apple.calculator LastResultValue` 均返回 `False`，疑为 macOS 15 Calculator 偏好存储变化。按冻结规则保留官方 `0` 分，不计入共同官方满分均值。

## 真实正例与安全拦截证据

1. **`3af2b777` 快路径复核，2026-12-26**
   - `calc_two`、`five`、`one`、`three`、`nine`、`multiply`、`divide`、`equals` 与实际输入回执相符。第 10 个请求中的 `plus` 被解析为空键表并拒绝。第 11 个请求的普通点击被错误归入 `plus`。因此保留表中历史字段作对照，不能将 `ver` 解释为效果已核实。
   - 9 条注册发生在各自父动作回执后约 548–1377 ms。旧字段合计 4,905.9 ms 表示执行区间与模型请求有交叠，不能证明准备工作在执行中完成或节省了这么多时间。见[跨轮复核](../streaming/SUMMARY.md)。
   - `state_probe` 中位耗时 **137.0 ms**，`prep_to_dispatch` 约 **385–422 ms**（首轮冷探测 `342 ms`），相比原版 ~2.0s 的 Terra 往返显著缩短。
   - **安全注记**：第 9 条 `equals` 是点击坐标 `click 452 584` 且未变窗口标题；在后续协议迭代中建议限制仅允许确定性快捷键/按键或经目标控件核验的点击，进一步收紧坐标类候选的安全性。
2. **`1329d65e` 真实弹窗拦截**：
   - `maps_settings`（`hotkey CMD+,`，`require_no_modal: true`）注册后，Maps 首次启动弹出 *"Get Notified when Friends Share Their ETAs"* 提示框，`state_probe` 准确返回 `modal_visible: True`（冷探测 `845.5 ms`），调度器立即触发 `candidate_cancelled(modal_intercepted)`，未盲打快捷键并回退 Terra 完成任务（`1.0`）。
3. **独立回归诊断 `diag-streaming-v2-0cbfcae1`（不计入正式成绩）**：
   - Safari 无痕浏览任务，`score=1.0`，后续回合复用 `9/9`，注册并零 Terra 派发 `private_window` (`hotkey CMD+SHIFT+N`, 探测 `312 ms`, 重叠 `420 ms`) 与 `search` (`press ENTER`, 探测 `137 ms`, 重叠 `763 ms`)，两步决策仅 `0.31s` 与 `0.14s`。

## 工程留档与收尾

- `streaming-1329d65e-route8` 首次运行时因 `protocol.py` 的 `cancel_active` 传入了与 `trial.py` 的 `log()` 同名的 `ns` 参数而触发 `TypeError`（恰发生在弹窗拦截取消日志写入瞬间）；原目录已完整留档至本地 `runs/macarena/route8-crash-ns-collision/`。修复为 `cancel_ns` 后接续完成最后 3 份运行。
- 全部 10 份正式记录已通过 `audit.py` 与 `runs/macarena/route8-evidence.sha256` 校验。

## 结论与下一步

- 这轮实际生成了候选，计算器任务的 Terra 调用减少，还记录了一次弹窗拦截。旧 `overlap_ms` 包含父动作执行时间，不能直接估计隐藏了多少等待。调试过的工作流随后进入了提示，详见[历史复核](../streaming/SUMMARY.md)和[示例偏向](../observer_eval/GENERALIZATION.md)。
- **暂不默认开启**：5 道正式题中仅 `3af2b777` 触发了快路径（且其官方评分受 macOS 15 偏好键影响），其余 4 题为单步/视觉依赖任务未触发快路径。需再用**另一批多步未调试新题**复验整题成功率、用时和误发率，同时收紧坐标类候选的安全约束并核查冷态 `state_probe` 耗时（~845 ms）。
