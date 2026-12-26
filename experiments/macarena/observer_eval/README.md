# 原版 MiniSkydive、视频观察与会话复用

[两条独立视频决策路线](../../stream_decision/RESULTS.md)分别验证让 MiniCPM-o 5.5 主持工具调用，或让本地 35B 持续写入视觉上下文。[独立桌面](../../../DESK.md)使用另一个登录环境。这些试验不进入这里的 A/B 成绩。

[本地 35B 跨请求缓存实测与双工方案](LOCAL35.md)单独比较同一个主模型开启和关闭缓存的效果。没有更改应用默认模型或原版 A/B 分数。

开发版 v8 的[输入边界修复和独立文档协议](revisions/TYPE.md)单独冻结。资料中的 v7 本地实验可在提交 `c672c37` 上复核。

[结论与逐题结果](RESULTS.md) · [三页 PPT 的效果和耗时](SLIDES.md) · [开工计划](PLAN.md) · [冻结题面](tasks.json) · [首次协议](PROTOCOL.md) · [交叉复测](revisions/SECOND.md) · [开发分支单步验收](revisions/REVIEW.md) · [故障复核](revisions/INCIDENTS.md) · [本地 4B 的单独检查](../../MLX_CACHE.md)

针对旧题优化和样例偏向，见[提交记录、敏感性分析与迁移检查](GENERALIZATION.md)。主对照只涉及 A、B，D 单独考察传输。开发分支与上游分开报告。当前开发代码与已计时版本的区别见[第六版说明](revisions/FOURTH.md)、[单窗口工程检查](revisions/WINDOW.md)和[第七版媒体时间检查](revisions/STREAM.md)。

## 运行边界

本目录评估完整文字指令。A 加载干净的上游工作树。每一步由上游 MiniSkydive 生成请求、接收带图历史、解析动作、派发、反思和决定终止。MacArena 提供一次性 macOS 来宾和输入通道。题目自拟，不是 MacArena 官方分数。上游组的共同适配和唯一增量如下。

| 组别 | 同题 Terra 会话 | 额外本地模型 | 目的 |
|---|---|---|---|
| A | 每次重新开线程 | 无 | 原版加共同环境适配 |
| B | 每次重新开线程 | EfficientStream-0.8B 4-bit | 测画面变化提醒与过时动作拦截 |
| D | 仅在完整前缀相符时复用 | 无 | 测传输方式，保留主模型和最终核验 |

三组都启动真实 Terra CLI，无本地或其他云端模型兜底。发给该服务的内容包括实验题面与来宾应用图像。主模型保留上游 JPEG 协议。本地观察只接收持续视频流，不随主模型请求取图。复核使用视频后续帧、窗口状态和应用内容，复核信息不会用于规划。禁止以主机个人桌面或包含私人资料的 VM 替代专用来宾。

## 复现条件

1. 按[配对环境](../../paired/README.md)配置 Python 3.12 的 `.local/pairenv`、干净的 `../MiniSkydive-upstream` 工作树、本机已登录并具备相应模型权限的 ChatGPT CLI、已校验权重及离线语音依赖。上游提交、版本和服务配置见[首轮记录](RESULTS.md)。无需启动历史的 `start_app.sh`。
2. 备好[已授权的 MacArena 底盘](../README.md)、可用的显示器窗口捕获、来宾二进制和私有的 `/Volumes/SkyPairRAM` 内存卷。设置 `ARENA_STORAGE` 指向独立 APFS 存储。一次只运行一个副本。测试只向来宾发输入，禁止录像、共享主机文件或把历史图片写到普通磁盘。
3. 先编译本地 Vision 读图程序，核对提交、源码清单及工程测试。计分前可用 pilot 预检。不同日期的在线页面、服务负载和模型可用性可能变化。出现变化应预先记录，不能改动题面继续当作同一轮。

```sh
d=experiments/macarena/observer_eval
swiftc -O "$d/ocr.swift" -o .local/macarena-bin/ocr
shasum -a 256 -c "$d/frozen.sha256"
"$d/run.sh" -m unittest discover -s "$d"
"$d/run.sh" "$d/bench.py" A pilot scratch
```

### 启动与复核

所有命令在仓库根目录运行。新批次使用唯一的字母数字标签。目录重名即停止。先完成整组 A，再逐项核对记录后决定是否启动其他组。不得对已有计分题无条件自动重试。

```sh
d=experiments/macarena/observer_eval
set -- N1 N2 N3 N4 W1 W2 W3 W4 X1 X2 X3 X4
"$d/series.sh" A example "$@"
# 完成 A 的逐题核对后，使用相同标签依次运行 B 和 D
"$d/series.sh" B example "$@"
"$d/series.sh" D example "$@"
```

每题在 `runs/observer26/<标签>/<组>-<题>` 生成仅本机留存的时间线和应用读数。审核者需逐项查看初态、命令、前台、干扰、后续视频 OCR、必要时的盲读和保存内容，按[复核样例](reviews/main1.json)填入 `reviews/<标签>.json`。其中 `sha256` 对应 events.jsonl。不得仅凭 completed、动作回执、OCR 命中或模型自报填写成功。进展证据以最先可确认的回执后画面为准，它是时间上界。误操作和链接编号自 1 起数实际派发，不含被拦提议。只有输入风险明确且当前画面能证明拦截价值时填 averted。无足够证据时填 unclear。

```sh
python3 "$d/audit.py" example A B D --csv /tmp/example.csv --timeline /tmp/example.jsonl
```

`audit.py` 按任务校验原始日志哈希、共同配置、模型、真实来宾状态、来源帧、派发与后续回调次序、观察器信号和人工判据。留出集单加 `--holdout`。原始记录不随仓库上传。可共享的 CSV 与紧凑时间线只保留时序、计数、动作类型、前台应用及证据索引。用 `timeline()` 中的字段顺序读取事件数组，第一项是相对指令提交的毫秒数，第二项是事件名。`observation` 的后三项是提交序号、采样帧号和采样时刻。来源哈希可与本地记录校对，脱敏表不能单独还原屏幕。


## 复测和开发分支

首轮只有一批新题。后续重复使用同一组题，记录为回归。D 因剔除取证缺失后的完成率下降，未进入第二、三轮。新系列必须另起标签。以下为执行顺序，各阶段之间要复核证据。正在运行的进程或已有记录都不能因成绩不理想而重试。

```sh
d=experiments/macarena/observer_eval
"$d/crossover.sh" secondExample BA
# 复核并执行 audit 后，交换顺序
"$d/crossover.sh" thirdExample AB
```

只有在操作前的环境准备失败且确认没有 `begin`、请求或输入时，才将该目录移入本机 `incidents` 并按原顺序重建。开始过但没有完整取证的记录一律保留失败。原始事件仍需校验，不能创建替代的 result.json。复测后只根据[预先确定的门槛](revisions/SECOND.md)决定是否开启 H。

开发分支用单独的 K、V 标签。K 关闭提前送验，V 只开启 `single_action_review`。两组从本仓库源码加载，屏蔽本机事实探测，保留相同的主模型和来宾。这个试验只覆盖单步输入回退路径。它和上游 A、B、D 分开计分。

```sh
python3 "$d/development.py" checkExample --pilot
# 检查试跑的实际送验画面、文件结果和输入，合格后另开计分标签
python3 "$d/development.py" developmentExample
python3 "$d/audit.py" developmentExample K V --csv /tmp/dev.csv --timeline /tmp/dev.jsonl
```

本次 `devcheck` 按[安全分段约定](revisions/SAFETY.md)保留了干预前的首场 K。只有复核这批本机原始记录时才加 `--separate-safety`。两侧单场保留在各自总数，配对统计剔除版本不同的题。`direct_review` 标出送验请求与是否被拒绝，`direct_verdict` 的后三项是实际核验请求编号、完成与继续标记。两者和最终的人工核对分别记账。只有脱敏表时可执行 `python3 "$d/summary.py" devcheck`。

### 离线复算与证据边界

下列命令只读仓库内的脱敏表、时间线和人工复核项，无需虚拟机、登录或本地权重。完整审计仍需要原日志。时间线记录每轮请求到响应、出错、改口覆盖或任务结束的间隔。操作可能与流式生成重合，不能把输入耗时再加到模型总时间。发生重试通知的请求时长包括该请求的全部阶段，不能全算作重试开销。

```sh
d=experiments/macarena/observer_eval
python3 "$d/summary.py" main1
python3 "$d/summary.py" cross2
python3 "$d/summary.py" cross3
python3 "$d/replication.py"
```

本机保留原始事件时，`python3 "$d/observer_timing.py" cross2` 还能按来源、到达和请求时间复算观察窗口上界。另有 `python3 experiments/macarena/streaming/recheck.py` 用旧批次原始哈希清单重算第 8–12 轮的候选输入归属，不启动模型，不改分。

`by_deadline` 按全组统计在 30、60、120、240 秒内严格完成的题数。失败再快也不会计入。`sensitivity` 在共同通过的任务中逐次去掉一对，或整类去掉原生应用、网页、跨应用任务。它只反映对样本构成的敏感程度。`warning_outcomes` 每个请求最多计一次变化，分开记录已发输入、未发输入、拦截及其复核结果。`averted_lead_s` 是首次预警到确认有用的拦截之间的实际间隔。更早取消还须承担误判和重算成本。

### 本地 4B 和历史版本

[本地检查](revisions/LOCAL.md)只比较同一 MLX 服务在相同工作负载下是否保留上一轮前缀。L 不保留，R 允许最多 16,384 token。日志标识 4 表示该实验，使用的是复测版本的来宾适配器。历史 K/V 分别使用版本 3 和 5。编号不代表测试先后。

在当前工作区可用 `python3 "$d/check_revisions.py"` 核对各次源码。脚本只修改临时副本。加 `--weights` 可核对本地模型，否则列出未查的文件数。首轮 36 份事件均没有协议摘要字段，归属见[取证记录](revisions/INCIDENTS.md)。摘要只说明已知文件内容，不能固定网页、网络和服务端状态。

严格复跑旧协议需在独立实验副本中恢复以下版本，不应改动正在采集数据的工作区。

1. 当前版本 8 核对 `revisions` 下的 `type.sha256`、`development8.sha256`、`slides8.sha256`、`gguf8.sha256` 和 `local-slides.sha256`。按 `check_revisions.py` 在临时副本中只还原清单内的文件。逆向应用 `type.patch` 并切换到 `stream.sha256`，以 `development7.sha256`、`slides7.sha256` 和 `gguf.sha256` 核对第七版。逆向应用 `stream.patch` 得到第六版，用 `fourth.sha256`、`development6.sha256` 和 `slides6.sha256` 核对。开发分支与上游分开验证加载路径。旧版还原只用于离线核对，不要用缺少权限拦截的适配器发输入。
2. 再逆向应用 `fourth.patch`，选择 `safe.sha256`，得到 K/V 主体使用的版本 5。再逆向应用 `safe.patch`，选择 `third.sha256`，得到第一场 K 与演示题使用的版本 3。这两版的开发源码都用 `development.sha256` 核对。
3. 逆向应用 `third.patch`，选择 `second.sha256`，得到两次交叉回归使用的版本。检查 L/R 时还需核验 `revisions/local.sha256`。
4. 逆向应用 `second.patch`，选择 `scoring.sha256`，得到首轮取证勘误后的版本。再逆向应用 `calculator.patch`，选择 `initial.sha256`，得到首轮初始版本。

历史 [L/R 顺序](revisions/LOCAL.md)为 `L R / R L`。已按协议停止，不能补齐为完整批次。新实验需要先对齐来宾安全检查并独立登记。

### 专项证据

- [PPT 复核与计时](SLIDES.md)包括旧稿的结构、操作和文件时间，承接[兼容性试验](revisions/SLIDES.md)。版本、模型、客户端和初态的差异都要保留。
- [独立随机验证](GENERALIZATION.md)把应用状态、输入和观察信号拆开验证。使用测试程序本身报告的选项，不把主模型的自述当作操作效果。
- [本地 4B 试验](revisions/LOCAL.md)因两组各一次假完成按规停止，文件显式以 `-partial` 命名。`audit.py` 在 `--stopped` 下要求核对两侧至各自停止点为止的全部尝试与评阅，额外启动也会报错。通常的 `summary.py` 只接收完整题集。

```sh
d=experiments/macarena/observer_eval
python3 "$d/check_revisions.py"  # 加 --weights 另核对本地模型
python3 "$d/signal_report.py"
# 有本机原始事件时才运行以下完整审计
python3 "$d/audit.py" offline L R --stopped --csv /tmp/offline-partial.csv --timeline /tmp/offline-partial.jsonl
python3 "$d/signal_report.py" --audit signalFirst
python3 "$d/window_report.py" | cmp - "$d/results/window-checks.json"
```
