# 第八轮（路线 B · `speculative_v2`）· 原版与流式调度版正式对照

2026-12-23。按新版交接计划（路线 B）冻结。在 `route7` 发现上游单行约束与可选候选说明冲突导致 `0/70` 触发后，已在独立回归题 `0cbfcae1` 上验证 `speculative_v2`（替换 `_FAST_OUTPUT` 约束，实测 `2/2` 注册与快路径派发、重叠 `1,182.77ms`、后续回合复用 `9/9`）。本轮使用[五道全新未调试官方题](tasks.json) × 2 组 = **10 次正式运行**。

## 实验设计与唯一变量

- **`baseline`**：干净上游 `19013b5` 的 `SkyDiveRuntime.submit_text`，GPT-6.1 Terra low + **同任务会话复用**，无 0.8B 观察器，无旧版连续编辑。
- **`streaming`**：与 `baseline` 保持完全相同的底层执行器、视频源、双重等待、反思规则、初态和会话复用，**仅替换为 `speculative_v2` 双行候选协议、SSE 行级实时分离、按需 `probe_guest_state` 前提核验（仅在存在待验证候选时调用）和可取消条件派发**。
- **共同预算**：900 秒、36 步、36 次请求。候选快路径派发占用正式步数并经同一 `CallbackExecutor` 真实执行与写入上游历史。

## 五道冻结题目与可见成功条件

1. `6ddeb5ae`（Stocks）：启动 Stocks 并点击 **AAPL** 查看其详细股价页面，前台窗口标题含 `AAPL`。
2. `0e224b29`（Dictionary）：启动 Dictionary 并打开显示其版本号的 About 窗口。
3. `23c1acf7`（System Settings）：在 `System Settings > Appearance` 将强调色设为 **Red**（`AppleAccentColor == 0`）。
4. `1329d65e`（Maps）：进入 Maps 并打开应用 **Settings** 窗口。
5. `3af2b777`（Web + Calculator）：读取 CTF badge 链接中的算式并在 Calculator 中计算显示 `80.80`（`com.apple.calculator LastResultValue`）。
