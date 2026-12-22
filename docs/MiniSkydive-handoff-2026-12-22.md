# MiniSkydive 研发交接与后续计划

更新于 2026-12-22，第六轮结束。实验分支为 [codex/terra-stream-ablation](https://github.com/YeohsCode/MiniSkydive/tree/codex/terra-stream-ablation)，本报告对应代码 [099ed91](https://github.com/YeohsCode/MiniSkydive/commit/099ed916e13757d592b3f3d57a9d80640a260cba)。本次交接没有启动第七轮。临时来宾已退出，专用内存盘已卸载。

## 一分钟接手

**总目标**是在原版 MiniSkydive 的电脑操作链路上增加本地实时视频观察，让真实任务完成得更准、更快。首要指标是整题正确完成率与端到端用时，另查假完成、误操作、过早放弃及有效打断。Token 和调用次数用于解释耗时。

**当前位置**是从“实时事件能进入运行时”到“事件能否改善整题结果”的验证阶段。已跑通干净上游、独立来宾、会话复用、视频观察与事件接入。尚未证明观察器有稳定整题增益，也未将实验方案设为产品默认。

**当前取舍**是保留 A 作基线，优先用 D 做后续优化对照，H 保持实验开关。下一步先复核现有日志，定位主模型何时把局部成功当作完成、何时把加载当作阻塞。用量紧张时只做离线检查，暂缓新模型调用。

## 总计划与进度

| 阶段 | 状态 | 已有证据或下一步 |
|---|---|---|
| 1. 拆解 Skydive 的速度来源 | 已完成第一轮研究 | 将并发观察、推理会话、流式动作、结果反馈分开验证。公开材料不能确定其内部循环数量、每帧 Token 或真实总用量，见[研究记录](../experiments/macarena/stream/RESEARCH.md) |
| 2. 建立可比基线 | 已完成 | 从早期 OSWorld 转到 MacArena，本地 Apple Silicon macOS 来宾，每次从同一授权只读底盘克隆。旧定位实验与 OSWorld 结果不混入 |
| 3. 分离速度变量 | 已完成首轮对照 | 第三至六轮重复观察到 D 在共同成功题上耗时下降。连续编辑、自由文本和变化提示未显示稳定增益 |
| 4. 视频触发上游反馈 | **当前阶段** | 第六轮 H 接通原版事件入口，观察到等待时间缩短。仍缺等待中途唤醒、减少假完成和提高成功率的证据 |
| 5. 新题验证与应用集成 | 未开始 | 先用新题验证结果核查和异步状态处理，再决定哪些能力进入桌面产品，保留独立开关和回退路径 |

## 六轮实测

六批各五道，共 30 个题位、29 个不同任务 ID、95 份正式运行记录。包含回归题、评分受阻及协议违规记录，不能把 95 当成有效独立样本。首轮未授权时的故障批次 `first` 另存。前五轮来自 MacArena 自有题，第六轮来自其收录的 macOSWorld 子集，使用本地来宾，含一道标记为 `force_ec2` 的网页题，各批分开解释。

| 批次 | 对照 | 主要发现 |
|---|---|---|
| [1 · authorized](../experiments/macarena/RESULTS.md) | A / B / C | 修复来宾输入权限后各组官方 4/5、严格 3/5。前三题已参与调试，按回归处理 |
| [2 · changes](../experiments/macarena/second/PLAN.md) | A / B / C | 各组官方 5/5，四题有终态支持。0.8B 变化报告中位延迟 0.78 秒，MiniCPM-o 为 2.63 秒。队列丢弃分别为 0.43% 和 38.53%，见[结果及补测](../experiments/macarena/RESULTS.md) |
| [3 · stream](../experiments/macarena/stream/RESULTS.md) | A / D / E | 四道新题各组通过 2 道。共同成功两题上，D 比 A 少用 51.4% 时间，E 少用 12.7% |
| [4 · combo](../experiments/macarena/combo/RESULTS.md) | A / D / F / G | 严格各 2/5。共同两题 D 比 A 少用 57.2%，F 和 G 比 D 多用 35.3% 和 9.2%。归档题 G 通过来宾终端操作，已剔除并补强限制 |
| [5 · native](../experiments/macarena/native/RESULTS.md) | A / D / F | 严格 3/5、2/5、3/5。共同两题 D 比 A 少用 60.4%，F 比 D 多用 1.6%。D 少通过墙纸题，A 和 D 在裁图题假完成 |
| [6 · live](../experiments/macarena/live/RESULTS.md) | A / D / H | 官方 4/5、4/5、3/5，严格 3/5、3/5、2/5。A 与 D 共同通过三题，平均 202.59 → 68.71 秒。D 与 H 共同通过两题，平均 82.13 → 80.96 秒 |

每题每组一次，A 固定先跑，服务调度、网络和路径选择有差异。只在同批、同题、双方确认成功时比较耗时。第五轮起共用来宾原生应用启动适配，跨轮百分比不能直接合并。第六轮若把独立窗口证据不足的播放列表也计入，H 比 D 反而慢 3.2%。**会话复用的速度信号最稳定，准确率提升和观察器的整题增益仍未验证。**

## 关键机制与失败线索

- **会话复用。** D 在系统提示和历史前缀匹配时仅发送增量，同题保留线程，跨题清空。第四轮共同两题中，后续请求到派发中位数从 7.82 秒降到 2.06 秒，未缓存输入从 171,547 降到 42,181 Token。历史角色及序列化也变化，不能全归因于缓存。
- **视频观察。** 当前机器优先用 EfficientStream-0.8B MLX 4-bit 做画面变化观察。MiniCPM-o 4.5 MLX 4-bit 只做相同职责对照。刷新次数没有真值标签，不能推出识别准确率。尚未验证 Terra 原生持续视频输入。
- **事件等待。** 第六轮 H 处理 1,030 个采样、报告 310 次刷新、向上游推送 14 次。官网到地图题中，D 用时 117.73 秒，H 为 92.40 秒。四次等待开始前已有新帧，触发上游约 550 毫秒的等待分支，比原定四次 1 秒合计少约 1.80 秒。没有事件在等待中到达。请求到输出累计相差 21.82 秒，不能把整题差值都算给观察器。见[逐次等待](../experiments/macarena/live/waits.csv)。
- **验收失真。** 裁图时已有文件名却未满足尺寸条件。备忘录显示标题正文，内部格式却未通过脚本。播放列表名称正确也未充分证明独立窗口已打开。评分器读不到其他应用在文稿目录创建的文件，与预览应用自己无法保存是两类故障。保留原始官方分，单列证据不足、环境失败和真实操作错误。
- **异步状态。** 墙纸应用和音乐载入都出现过提前停止。画面改变只说明需要重新观察，静止也无法证明任务完成。优先看主模型最终收到了哪一帧、该帧是否足以核实用户目标。

## 代码与接入边界

先读 [AGENTS.md](../AGENTS.md) 和 [MacArena 运行说明](../experiments/macarena/README.md)。固定上游工作树 `../MiniSkydive-upstream` 在 `19013b5915ab38c379f2b08d48a160fa17e654bd`，MacArena 在 `.local/MacArena` 的 `dcdc7d366da12641578ab90f085d69db91651c58`。本地 `871a0ee`、`74d5af2` 已替换过核心链路，不能当原版基线。

- A 通过 [trial.py](../experiments/macarena/trial.py) 调用上游 `SkyDiveRuntime.submit_text`。各组共用实时来宾 `frame_provider`、`CallbackExecutor` 和 GPT-6.1 Terra low 适配。主模型保留视觉、规划、定位、执行和反思职责。
- [terra.py](../experiments/paired/terra.py) 管同题会话复用。[observer.py](../experiments/paired/observer.py) 持续接收视频。[relay.py](../experiments/macarena/relay.py) 核对刷新时效、顺序与像素差，向上游 `push_live_stream_update` 推送变化。
- B/C 为 A 加不同观察器，E 为 A 加受限连续编辑。F 为 D 加观察器变化提示和候选指针打断，G 为 D 加受限连续编辑。H 为 D 加实时事件，关闭 F 的文字提醒与指针打断。
- 不让观察器规划、精确定位或最终验收。只要主流程必须等本地模型输出坐标、框或定位 JSON，就停下检查职责。不得用按决策发截图、录像、替代后端、自制 HTML 或模拟结果填补验证空缺。只操作一次性来宾，禁止模型使用终端。

## 后续计划

1. **先离线复盘，不花 Terra 用量。** 沿第五轮裁图、墙纸，第六轮音乐和官网地图的时间线，核对最后一次操作、后续帧、观察器事件、反思输入与停止理由。对缺少中间证据的结论标为未知。已有任务只作回归。
2. **补足可观测性。** 在实验适配层记录反思消费的帧序号、帧龄、距最后动作的时间，以及等待是超时、队列已有帧或中途收到新帧。只存元数据。先做离线契约测试，再用独立来宾检查评分权限及必要应用，避免改动已评分样本。
3. **第七轮建议只改结果核查。** 尚未选题、未启动。以 D 为对照，仅在原版反思入口增加一条通用要求，让主模型逐项核对可见终态，缺证据时选择一次有界的核查动作或如实报告阻塞。保持原始 A，新增实验组与 D 只差这一项。先冻结五道未调试的官方题，覆盖真实网页、原生应用和可部分完成的任务。按题先跑 A，再跑对照。不要同时改等待策略、换观察器或改评分。
4. **下一批再单测异步等待。** 在新五题中单独比较 D 与 H 的候选改进，记录实际消费、等待中途唤醒、过早暂停、误打断和整题结果。若事件通常晚于上游读帧，先核查事件延迟和重复过滤，再决定是否调整采样。不要用更高推送数代替正确率。
5. **进入产品前的判断。** 只有在不同批次的新题中维持准确率、降低整题时间且不增加假完成，才考虑默认启用。若样本太少或结论随验收口径反转，保持实验开关，继续报告不确定性。

## 下次从这里开始

本地原始证据在 `runs/macarena/`，不随 Git 提交。仓库内已保留[第六轮逐题数据](../experiments/macarena/live/episodes.csv)、[请求汇总](../experiments/macarena/live/groups.csv)和各轮冻结协议。以下命令只读本机已有记录，无需开机或调用模型。

```bash
git status -sb
git -C ../MiniSkydive-upstream rev-parse HEAD
git -C .local/MacArena rev-parse HEAD
shasum -a 256 -c experiments/macarena/live/frozen.sha256
shasum -a 256 -c runs/macarena/live-evidence.sha256
.local/arenaenv/bin/python experiments/macarena/report.py live | wc -l
.local/arenaenv/bin/python experiments/macarena/live/timeline.py | wc -l
```

末两项应分别为 15 条运行记录和含表头的 38 行等待记录。新批次要先在 [storage.py](../experiments/macarena/storage.py)、[batch.sh](../experiments/macarena/batch.sh)、[trial.py](../experiments/macarena/trial.py) 和审计脚本中登记协议、题库和分组。直接把未知标签传给现有脚本会回落到首轮题目。不要提前开跑。
