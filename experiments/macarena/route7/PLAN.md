# 第七轮（路线 B）· 原版与流式调度版的整题对照

2026-12-23。按新版交接计划（路线 B）冻结。只跑[清单](tasks.json)的五道全新未调试官方题（取自 MacArena 固定提交 `dcdc7d3` 随附的 macOSWorld 子集；其中 `5024b5cb` 含 `force_ec2` 标记，实际在本地来宾运行）。仅作本地非商业研究。

## 实验设计与唯一变量

**会话连续性是所有组的共同条件，不是待测功能。** 不再运行旧 A 组，不加载 0.8B 观察器，不启用旧版连续编辑，不叠加反思提示增强。

| 顺序 | 组别 | 配置与差别 |
|---|---|---|
| 1 | `baseline` | 干净上游 `19013b5` 的 `SkyDiveRuntime.submit_text`，加共同 MacArena 实时来宾画面、`CallbackExecutor`、`guest_open_a` 启动器和 **GPT-6.1 Terra low + 同任务会话复用**。 |
| 2 | `streaming` | 与 `baseline` 保持完全相同的底层执行器、视频源、等待逻辑、反思规则、初态和会话复用，**仅引入一个后继候选的生成协议、SSE 实时分离、真实状态前提核验和可取消条件派发**。明确标记为改造版。 |

- **共同预算与计时**：900 秒、36 步、36 次请求。候选快路径派发**占用正式步数**并经同一 `CallbackExecutor` 真实执行与写入上游历史，后续由 Terra 基于真实画面核实与反思。
- **范围说明**：`baseline` 与 `streaming` 均直接调用 `SkyDiveRuntime.submit_text`（运行时适配版），未走桌面 `skydive_session.py` 的推送路径，不将本轮结果直接外推至完整桌面产品。
- **严格成功条件**：预算内报告 `completed`、官方满分 `1.0`、操作记录与后续真实视频支持全部可见条件、无评分权限阻断或违规。

## 五道冻结题目与可见成功条件

1. `0cbfcae1`（Safari 无痕浏览）：在 **Safari 无痕浏览窗口**（标题含 `Private Browsing`）打开 `huggingface/diffusers` GitHub 页面（标题含 `GitHub - huggingface/diffusers`）。
2. `a204124e`（Reminders）：创建名为 `Easter egg` 的提醒事项，且**标记为已完成**。
3. `89f88c8c`（Contacts）：在 `Work` 分组（不存在则创建）下添加联系人 `Yumi Asai`，手机号码为 `96981`。
4. `48a16605`（Finder + Reminders）：读取桌面 `TODO.txt` 四项并按**相同顺序**全部添加到 Reminders（`Submit weekly report`、`Follow up on pending emails`、`Prepare zoom link`、`Prepare slides`）。
5. `5024b5cb`（Maps）：在 Apple Maps 搜索并定位到 **Glasgow** 城市（非机场），窗口标题含 `Glasgow`（或对应本地化名称）。

## 核心指标

- 整题严格成功率、假完成次数、逐题端到端用时、共同严格成功且会话可比题目的配对用时差。
- 候选生成数、拒绝构建数、快路径派发数、取消/过期/回退原因、界面就绪到派发延迟、准备与执行重叠时间、误发与恢复成本。
- 若无足够可比证据，明确写“增益未验证”。
