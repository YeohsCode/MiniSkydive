# MiniSkydive 与 Helljumper 的只读对照 · 2026-12-21

**两个入口均为 0/2 可验证操作提议。** 这轮验证了实时采集、模型调用和中断重规划。没有得到能安全发送的点击位置，没有执行点击，不能计算任务成功用时。

## 方法

在唯一的主屏上启动系统 Chrome 的隔离窗口，加载本机 TravelHub 兼容站点。窗口为 1440 × 960，按窗口连续采集。先写下[两道题](stream-tasks.json)，目标未用于定制提示。这两类页面以前做过其他题。两端都用真实 EfficientStream‑0.8B MLX 4-bit compact 和 GPT‑6.1 Terra。每题最多三次规划，65 秒超时。两端共用同一套状态规划逻辑，比较的是集成效果。独立检查页面源代码确定控件名，未把 DOM、AX 或外部答案输入给模型。

| 任务 | 入口与日志 | 三次规划累计 | 首个点击目标 | 原始定位回答 |
|---|---|---:|---|---|
| FAQ 分类 | [MiniSkydive](results/restrictions-mini.jsonl) | 15.59 秒 | Travel Restrictions | Yes, found=true, x=10, y=10 |
| FAQ 分类 | [Helljumper](results/restrictions-hj.jsonl) | 14.23 秒 | Travel Restrictions | Yes, found=true, x=10, y=10 |
| 招聘地点 | [Helljumper](results/locations-hj.jsonl) | 17.25 秒 | All Locations dropdown | Yes, found=true, x=500, y=500 |
| 招聘地点 | [MiniSkydive](results/locations-mini.jsonl) | 21.10 秒 | Location field | Yes, found=true, x=460, y=460 |

这里累计的是 `state_plan.latency_ms`，不含采集、加载和本地查询。FAQ 先跑 [MiniSkydive 初版](results/restrictions-initial.jsonl)，再跑 Helljumper。初版依赖相邻工作树，定位同样失败，三次规划累计 18.79 秒。招聘页先跑 Helljumper，MiniSkydive 初次收到[中断](results/locations-cancelled.jsonl)，已撤销规划但单次会话继续采集。手动结束测试实例后，修复单次模式退出和快捷键行为。随后在独立环境中先复测招聘页，再复测 FAQ。表里 MiniSkydive 取独立环境结果。不同轮次有网络和启动波动，不能据此宣称加速。

本地模型均未提供约定的完整 JSON 和证据标签。拒绝这些回答可以避免直接点击未经核实的位置，但也意味着没验证坐标是否命中。招聘页还在没有任何输入时声称下拉列表已经展开。程序拦截了完成声明。MiniSkydive 招聘页启动时处理队列两次积压，各跳过两个采样帧。缓存查询的额外视觉编码数均为零。

## 语音中断

[实验程序](voice_interrupt.py)在真实 Swift 客户端连接、首次 Terra 请求确认启动后，以原速送入固定版本、校验过的公开中文录音。从 Silero 发出起声事件到本地取消旧任务约 72 ms，不包含检测语音起点的时间，期间没有派发旧计划。起声到最终转写之间，0.8B 又提交了 11 次视频状态。最终转写到第二次 Terra 启动约 0.87 秒，第二次规划耗时 9.42 秒，返回 LOOK。两次启动均为文字输入。[原始记录](results/interrupt.jsonl)含模型版本和真实转写。这段录音与页面任务无关，只验证打断和重新发起规划。回放绕过实际拾音，未验证现场语音和改口后的任务正确性。随后增加了并发取消保护，防止旧任务清掉同时提交的新任务。键盘与语音同时触发的场景尚未实机复测。

## 复测

在根目录启动目标站点的独立测试窗口，按题单逐题设置窗口编号和指令。启动过一次客户端后可运行语音实验。输出到标准输出，未把原始画面或音频写进实验记录。归档删除了对话标识和冗余的底层指标。

```bash
./start_app.sh --window 123 --once --instruction 'Show the Travel Restrictions category of the FAQs. Do not open any answer, follow links or contact support.' --max-calls 3 --seconds 65 --record-model-text
PYTHONPATH=src:stream_runtime .venv/bin/python experiments/voice_interrupt.py 123
```
