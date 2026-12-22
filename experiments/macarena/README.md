# MiniSkydive 在 MacArena 上的本地测试

[五题协议](PLAN.md)和[任务清单](tasks.json)按 MacArena 自有任务冻结。Ubuntu 的结果不合并。本机采用 Apple Silicon、macOS 15、APFS 外接盘，依赖上游干净工作树和[既有配对环境](../paired/README.md)。镜像、授权内容、原始日志及运行时目录不提交。

## 环境

从 [MacArena](https://github.com/MacPaw/MacArena/tree/dcdc7d366da12641578ab90f085d69db91651c58) 固定版本克隆到项目根目录下的 .local/MacArena。使用[官方 MacArena.utm 包](https://huggingface.co/buckets/macpaw-research/MacArena)，只取该包内四份文件。[清单](bucket.json)记录路径、大小和 Xet 哈希。通过环境变量 ARENA_STORAGE 指定外接盘的两级子目录，默认 /Volumes/Andrew ek 4T/MiniSkydive/MacArena。预留至少 180 GB。系统需要 Xcode 命令行工具、sshpass 及已获屏幕录制权限的运行环境。代码不修改主机权限。

```bash
uv venv --python 3.12 .local/arenaenv
uv pip install --python .local/arenaenv/bin/python -r experiments/macarena/host-requirements.txt
shasum -a 256 -c experiments/macarena/frozen.sha256
CHECK_WEIGHTS=1 experiments/macarena/preflight.sh
```

下载命令为 `python3 -u experiments/macarena/download.py "$ARENA_STORAGE"`。同目录重新运行按分块日志复查并接续。每块 16 MiB，检查 Content-Range、对象标识和本地 SHA-256。下载完毕后由 storage.py 校验每份完整文件的 Xet 哈希，将 ASIF 解包成稀疏 raw，读回核对全部逻辑字节的 SHA-256。保留只读底盘和原始下载文件。每题的每个实验组独立克隆，使用完即移除副本。

### 首次校验记录

2026-12-22 首次运行时，hf-xet 1.8.2 和 1.5.0 对同一份附带 PNG 均给出与清单不同的值。重新从官方 HTTPS 地址取回 PNG 和 AuxiliaryStorage，分别与原下载的 SHA-256 一致。对照官方 Xet 重建记录，PNG 的 56 块中，两块大小为 8128 字节，当前工具在达到 8192 字节前忽略这两个分界，因此只产生 54 块。

按旧版分块方式从偏移 8127 开始扫描，保留首次匹配，最大块 131072 字节。按 [Xet 文件哈希规范](https://huggingface.co/docs/xet/hashing)对所有原始字节独立重算，四个结果与冻结清单逐一相符。主磁盘共 66,899,148,800 字节，1,042,289 块。原始清单未改。storage.py 记录这批已核实的对象在 hf-xet 1.8.2 下的对应摘要，转换前使用该版本重读并严格检查长度和摘要。现场诊断代码与输出保留在本机 runs/macarena 的 xcheck.py、xcheck.c、oldxet.log、oldxet-small.log 和 whole.log 中。

### 来宾授权与复现

保持原始 base.raw 只读。在独立 APFS 副本内完成 macOS 权限设置。本轮由用户在 2026-12-22 授权，操作只发给该虚拟机的 VZVirtualMachineView。来宾 macOS 15.6.1 识别到的负责进程为 sshd-keygen-wrapper，因此这些授权覆盖这台来宾内从 SSH 发起的相应操作。没有向宿主进程授予权限。保持来宾隔离，不要开放端口转发到外网。

在来宾内通过与实验一致的 SSH 会话请求辅助功能。系统设置中确认相应开关开启。通过 AppleScript 分别读取 Notes 的笔记数、Reminders 的列表数和 Contacts 的联系人数，确认每项针对这台来宾的访问提示。确认可以移动和复位指针、打开并关闭 Finder 窗口、在来宾 Downloads、Documents 及 Desktop 中创建和清理临时文件。退出设置和应用，执行来宾正常关机。测试时不运行任何自动批准弹窗的脚本。

将关机后的副本保存在存储根目录的 authorized 子目录。config.plist、AuxiliaryStorage 和 guest.raw 设为只读。receipt.json 中的 from 为原始底盘 SHA-256，files 按文件名记录 size、mtime_ns 和 sha256。只在离线完成校验后封存。每次开机使用新的可写克隆，开始任务前对来宾 Python 执行权限、指针移动和复位检查。缺少授权副本会中止。授权前的旧记录使用 first 标记，禁止覆盖。

本批对三组的 Terra 决策和反思统一补充一条环境说明，明确只读限制属于宿主工具，来宾用户目录可写。原始题目不变，具体说明见 trial.py 的 GUEST_CONTEXT 和每次运行的 config。与 first 之间存在权限和环境说明两项差异，不能把跨批次的表现变化归因于观察器。

## 运行

在项目根目录执行 `experiments/macarena/batch.sh authorized`。核对镜像、构建启动器并依次运行首批五题。每题依次 A、B、C。缺失评分或审计失败会中止。相同标记再次运行只复查已有完整结果，遇到未完成目录需先核实故障阶段，不能以重跑覆盖有效失败。禁止并行运行同一队列。

- 官方 UTM 控制命令在本机超时。guest.swift 使用同一 Apple Virtualization 框架和官方硬件标识、辅助存储、启动盘、1920×1200 显示与 8 GiB 内存。指定六个虚拟 CPU，禁用主机文件夹及剪贴板共享。显示面板不接收鼠标，ScreenCaptureKit 只读取该进程的指定虚拟机窗口。采集上限 24 FPS，观察器按 4 FPS 取样，显式区分空闲通知与断流。
- machine.py 通过官方来宾网络标识确认连接，另核对登录用户和机型。SSH 仅转发回环服务。只部署原版上传文件中必需的服务端路由，不运行上游整套安装脚本、批量授权脚本或录屏接口。来宾中原有依赖不够时单独准备 Python 环境。服务就绪探测只返回显示尺寸。模型只接收视频对应的画面和任务指令。
- environment.py 仅加载列表式评分任务所需的模块。使用 MacArena 的 DesktopEnv.reset、step、evaluate 和官方任务中的初始化、评分命令。使用上游 PythonController 执行限定的键鼠动作并检查返回码。原版 open_app、open_url 转换为来宾 Spotlight 操作，文本使用来宾剪贴板粘贴。所有操作和官方脚本只用于来宾。没有向宿主桌面执行任务的回退路径。
- 两款观察器都按视频缓存读数，仅把状态作为不可信提示。候选打断需同时满足模型报告刷新、全屏至少 2% 和目标区域至少 8% 的灰度差异超过 24。目标区域为主模型已给出的指针位置附近。打断只撤销尚未派发的指针动作，不取消文字输入。格式、窗口和时效检查不能确定内容真伪。
- 证据按 runs/macarena/组别-题号前缀-标记 保存。score.json 含官方分数和无题面读图。events.jsonl 保留真实请求、派发、后续视频和观察器事件。audit.jsonl 的 eligible 仅表示满足自动条件，需核对读图、初态和操作记录，不能单凭此字段断言成功。复核使用同一模型家族，未做独立人工盲评。

## 第二轮与复核

首轮结束后在 [second/PLAN.md](second/PLAN.md) 冻结了五道新题。执行 `experiments/macarena/batch.sh changes` 时，首轮源清单和新清单分别校验。队列只运行新题的 A 和 B。A 没有本地观察器，B 持续使用 EfficientStream-0.8B 的视频编码、时间上下文和帧间比较，停止自由文本问答。相邻主模型请求间发生模型确认的刷新，且距离当前不超过 2500 毫秒、全屏灰度差超过 24 的像素占比至少 2% 时，传入固定的画面变化提示。原有指针打断判断保持不变。观察器不会等待主模型逐帧请求，主模型也无需等候本地推理结果。

```bash
.local/arenaenv/bin/python experiments/macarena/report.py authorized
.local/arenaenv/bin/python experiments/macarena/report.py changes
```

每行一个已审计任务。report.py 会重新检查固定版本、前后视频时间和评分一致性。first_input_s、first_change_s 是首次输入和首次派发后检测到像素变化的时间，均不直接等于首次语义有效响应。stream_events 包含队列丢弃的通知，commits 只计算有编号的真实提交，dropped_samples 单独计数。复核终态证据和评分要求后再统计成功率。

### 第二轮事后补测

[补测协议](second/SUPPLEMENT.md)单独冻结。原 A/B 批次完成后使用 `experiments/macarena/batch.sh changes --supplement-c`，只运行 C，先检查同题的 A/B。复核命令 `.local/arenaenv/bin/python experiments/macarena/report.py changes` 会包含已完成补测的 C。model_refreshes 统计观察器模型报告变化的总次数，refreshes 只统计有待决操作画面可供比较时记录的信号，change_notices 才是实际传给主模型的提示次数。网络和主模型响应时间存在波动，需同时检查 terra_s 和整题耗时。

## 第三轮 · 会话和动作流

[冻结协议](stream/PLAN.md) · [公开研究和接口边界](stream/RESEARCH.md) · [汇总](stream/RESULTS.md)

在上文同一环境与专用 SkyPairRAM 内存盘下运行。默认路径沿用既有授权来宾。初始底盘和已完成的正式评分不可覆盖。

```bash
PYTHONPATH="$PWD/../MiniSkydive-upstream/src:$PWD/stream_runtime:$PWD/experiments/paired" \
  .local/pairenv/bin/python experiments/macarena/stream/check_stream.py
caffeinate -i experiments/macarena/batch.sh stream
.local/arenaenv/bin/python experiments/macarena/stream_metrics.py >runs/macarena/stream-summary.jsonl
.local/arenaenv/bin/python experiments/macarena/report.py stream
```

- 只允许 5 个任务。D、E 分别和同题 A 比较，D 不启用连续编辑，E 不启用会话复用。E 只在单个字段内允许点击、全选、输入的特定组合。首个 GUI 动作后 2.5 秒超时，回调超过 500 毫秒、帧未前进或相对首动作画面至少 2% 的像素灰度差超过 24 时阻止后续派发。保留每条指令的原来宾执行和后续视频回执。触发阈值无法保证输入焦点相同。
- stream_metrics.py 只读取已评分的任务，复核语义结果前先查 score.json 中的 blind_read 及 action.emit。输出 stream-turns.csv、stream-episodes.csv 和 stream-groups.csv。后两者按回合合并分布，长任务的权重更高。多动作回合只用第一条测请求到派发。p50 取中位数，p95 取上取整排名。summary 中 eligible 仍须结合可见证据，不代表强验收结果。
- setup_ms 从进入线程准备到线程就绪，首轮包含 app-server 启动。admission_ms 到 turn/start 获得本地受理。first_ms 从受理到首段非空文本，包含不可分离的网络、调度和服务端推理。tail_ms 到整轮输出结束。output_dispatch_ms 允许负值。action_ms 是指令派发到来宾回执的累计时长，含回看时间。不同计时区间可能重叠。动作后盲读完全排除在用量和耗时之外。
- 复用仅在相同系统提示且完整历史逐字段匹配（上轮答复去首尾空白）时启用。压缩、反思改写或历史变化会使匹配失效，从完整历史重新开始。输入图像计数是客户端传输份数，不是新增视觉 Token。模块关闭时销毁临时进程。看不到真实视频输入的推理接口时不把 D 标为视频流。

## 第四轮 · 会话复用后叠加单个能力

[冻结协议](combo/PLAN.md) · [结果](combo/RESULTS.md)。沿用同一运行环境。A 为原版加共同来宾适配，D 为同题复用。F 在 D 上加持续观察，G 在 D 上加受限编辑。F 不叠加连续编辑，G 不加载本地观察器。观察器的当前提醒只拼到发送给 Terra 的输入里，比较上游历史时保留无提醒的原始前缀。之前的提示在同一线程内仍可见。

在项目根目录执行。仅首次运行需要干净的批次目录与专用内存卷。已评分的记录可以通过后两行复核，不需要再开来宾。

```bash
set -o pipefail
caffeinate -i experiments/macarena/batch.sh combo 2>&1 | tee -a runs/macarena/combo-batch.log
.local/arenaenv/bin/python experiments/macarena/stream_metrics.py combo >runs/macarena/combo-summary.jsonl
.local/arenaenv/bin/python experiments/macarena/report.py combo >runs/macarena/combo-report.jsonl
```

保留原始 combo-batch.log。MacArena 会把评分脚本的标准错误并入输出，文档权限错误也可能返回状态为 success 的零分。audit.py 从评测日志单列 grader 状态，不改写官方分数。缺失原始评分日志时禁止把记录自动纳入可确认结果。shell_review 标识从已经执行成功的键鼠事件中识别出的 Spotlight 终端启动，需要单独复核。两项检查均不保证识别所有环境问题或违规。eligible 仍需结合盲读和成功条件人工核对。

追加的只读 TAR 检查在官方评分后才开始，不参与基准运行。来宾对 Documents 拒绝读取时，不能把空列表或标有 PermissionError 的字段解释为未归档、已压缩或内容有误。结果和代码保留在本地 runs/macarena 下。第五题前阻止了显式启动 Spotlight 的组合键及常见终端名输入。原有 open_app 和 open_url 的内部操作不变。

## 第五轮 · 来宾启动与新题复验

[冻结协议](native/PLAN.md)和[清单](native/tasks.json)限定五道新题。[实测报告](native/RESULTS.md)列出逐题证据和配对耗时。按 A、D、F 顺序独立还原来宾。三组相同的 open_app 先用上游别名，经来宾应用目录唯一匹配后用 open -a 启动。匹配忽略大小写、空格、连字符和下划线，不猜测相近应用名。找不到或重名时返回启动失败，不通过 Spotlight 尝试其他应用。检查包标识、阻止受限应用和键盘输入前核对前台的限制仍生效。仅对本批启用新启动方式。成功发送启动请求后仍须通过后续画面判断应用是否可用。

图像题的官方初始化为异步操作。fixtures.py 只检查来宾原有输入文件，在官方等待后最多额外等 45 秒。图像可解码且与 A 的 SHA-256 一致才开始计时。此检查不向模型传入文件内容、文件名或路径。评分后只读核对原文件，fixture_after 不参与官方评分。缺少访问权限时记录未核实。来宾用 Finder 复制临时文件的独立测试表明，评分器在 Pictures 能读到内容，在 Documents 能读元数据但内容访问被拒。不会为评分调整系统权限。

沿用前述环境和专用内存盘。在项目根目录执行，保留整批标准输出供 grader_status 复核。

```bash
set -o pipefail
mkdir -p runs/macarena
caffeinate -i experiments/macarena/batch.sh native 2>&1 | tee -a runs/macarena/native-batch.log
.local/arenaenv/bin/python experiments/macarena/stream_metrics.py native >runs/macarena/native-summary.jsonl
.local/arenaenv/bin/python experiments/macarena/report.py native >runs/macarena/native-report.jsonl
```

已评分记录仅使用最后两行复核。每次决策原始输出、控制器回执与视频变化存在本地 runs/macarena 下。报告中的严格验收还要逐项检查首尾盲读、操作和评分是否支持冻结条件。

## 第六轮 · 观察器触发原版实时事件

[协议](live/PLAN.md)和[五题清单](live/tasks.json)使用 MacArena 固定提交随附的 macOSWorld 子集。仅作本地非商业研究。保留 MacArena 的来宾镜像与 DesktopEnv 适配，和前五轮 MacArena 自有题分表。[第六轮报告](live/RESULTS.md)包含逐题复核和实际等待时间。独立副本内的初始化命令可能清空备忘录，禁止在真实用户环境执行。网页题没有预处理命令，使用空配置正常启动。它带有 force_ec2 字段，实际测试在本地来宾运行。

H 和 D 共用同题会话复用。H 由连续视频观察器的刷新回调驱动 relay.py。若与上游已看到的参考画面相比出现足量新变化，且符合时效和间隔要求，就通过 SkyDiveRuntime.push_live_stream_update 交给原版运行时。运行时自行处理动态帧、等待和反思。H 禁用上一批的每请求文字提醒与指针拒绝，不让观察器接管决策或完成判定。事件数不等于实际唤醒次数。

在上文环境和专用内存卷下从项目根目录执行。保留批次标准输出，不覆盖已有评分。

```bash
set -o pipefail
mkdir -p runs/macarena
caffeinate -i experiments/macarena/batch.sh live 2>&1 | tee -a runs/macarena/live-batch.log
.local/arenaenv/bin/python experiments/macarena/stream_metrics.py live >runs/macarena/live-summary.jsonl
.local/arenaenv/bin/python experiments/macarena/report.py live >runs/macarena/live-report.jsonl
.local/arenaenv/bin/python experiments/macarena/live/timeline.py >runs/macarena/live-waits.csv
```

后三行只读已有运行记录、重建本地表格与审计输出。timeline.py 将已完成的 wait 的派发与执行回执配对，记录从本轮请求开始到 wait 发出前是否有事件，以及 wait 执行中是否有事件。delta_ms 是上游约束后的等待目标减去实际时长。较小的负数可由调度开销造成。需结合日志判断，不能把每个差值视为观察器产生的净加速。
