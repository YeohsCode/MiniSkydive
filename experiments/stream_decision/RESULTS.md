# 让同一个主模型看视频、做决策和验收

本页数据来自虚拟机。本机扩展屏和真实 PowerPoint 另见[原生回归](NATIVE_PPT.md)。

2026-12-26 至 27 日，Apple M4 Pro，64 GB，独立 macOS 来宾。这里区分两个问题。一个是原生双工模型能否在持续输入时自主使用工具，另一个是普通本地视觉模型能否通过持续写入缓存获得时间上的记忆。两者都已在真实来宾提交过操作。新证据适用于各自版本，[原版和观察器对照](../macarena/observer_eval/RESULTS.md)另列。

**当时的来宾配置**　默认保留本地 35B、单题持续视觉上下文，以及 TextEdit 的动作语法和写前原文核对。跨任务只保留权重的方式由用户开启。5.5 可独立承担决策，工具完成和终止确认仍不稳定，云端仅按需启用。应用隔离与模型选择分开。两条主模型路线尚不能替代原版承担通用桌面工作。

后续优先在未调试的不同应用上验证「提出动作、看到结果、核实完成」的全流程。需要验证的主要风险为短暂内容被覆盖、模型跳过可见条件、文字识别的误否决，以及长任务上下文耗尽。这里所有尝试保留，不将多个版本的题拼成统一成功率。

## 为什么让 MiniCPM-o 5.5 独立决策

[OpenBMB 的说明](https://github.com/OpenBMB/MiniCPM-o/blob/main/README_zh.md)把 5.5 列为总参数约 35B、每个 token 约激活 3B 的 MoE。它支持实时工具调用和外部事件。厂方把单工能力与 MiniCPM-V 4.7 35B-A3B 对照，[多模态平均](https://github.com/OpenBMB/MiniCPM-o/blob/main/assets/minicpmo5dot5/simplex_table_1.png)为 70.8 与 70.5，[文本平均](https://github.com/OpenBMB/MiniCPM-o/blob/main/assets/minicpmo5dot5/simplex_table_2.png)为 79.4 与 79.5。这支持评估它作为主模型的能力。这里的 35B 比较对象与本机 Qwen 不同。

厂方的[实时任务 OmniLiveAct](https://github.com/OpenBMB/MiniCPM-o/blob/main/docs/OmniLiveAct_zh.md)有 100 个任务、135 个候选工具，每秒一帧，工具时机允许约两秒偏差。5.5 的任务 Pass@1 为 37.0%，动作 Pass@1 为 42.8%。这套评测没有给出制作演示文稿或读小字操作桌面的成功率。

M55 使用[官方接口](https://platform.modelbest.cn/console/docs/api/o5_5)请求 `MiniCPM-o-5.5`、`mode=omni`、`fc_duplex`，关闭输出音频。按一秒一次的时钟连续发送一张固定分辨率 JPEG 和一秒 16 kHz 浮点静音，工具执行期间继续发送。只使用一次性来宾和公开或合成的测试内容。实际服务回报 `o5` 系列、全双工。请求的最大切片数为 4，服务端没有明确回显此参数。没有独立验证服务端权重或推理硬件。只有工具调用提交后才可能派发。通用语音文本和内部思考都不能产生按键。

## 本地 35B 能否记住已经消失的内容

[S35 工作进程](worker.cpp)读取 [Qwen3.6-35B-A3B](https://huggingface.co/Qwen/Qwen3.6-35B-A3B) 的 Q4_K_M 和 BF16 视觉投影，使用 [llama.cpp b1b770d90](https://github.com/ggml-org/llama.cpp/blob/b1b770d90/tools/mtmd/mtmd-helper.cpp) 的多模态接口。每个任务一个持续上下文，保留注意力缓存和循环状态，分别统计序列位置与 token 数。画面先到先写，提问只能追加文字。采集和推理可重叠，同一上下文的视觉预填充与文字解码串行。只保留一个待写更新，区分重复、覆盖和断流，出现断流或容量不足时显式重置。这与[旧版跨请求前缀复用](../macarena/observer_eval/LOCAL35.md)不同。

[合成时序实验](probe.py)的时钟每秒四帧，每段出现三次不同的随机数，问第二个及最后一个。三条件在六段相同的视频上轮换顺序。此前种子 1226 的试跑在 40 token 截断后中止，保留四条记录，不并入下表。完整试验为种子 82473，输出上限 128 token。

| 写入方式 | 严格读对过去值 | 事后取末两个数时读对过去值 | 最新值 | 单次写中位秒 | 问到返回中位秒 |
|---|---:|---:|---:|---:|---:|
| 每次仅保留末态 | 0/6 | 0/6 | 6/6 | 0.767 | 0.659 |
| 连续追加全幅 | 2/6 | 6/6 | 6/6 | 0.716 | 0.755 |
| 追加变化矩形并定期写全幅 | 0/6 | 4/6 | 6/6 | 0.593 | 0.971 |

严格读数要求返回的数字或问号恰好两项且首项正确。模型常重复时间戳，事后提取只能作为误差分析。额外的六秒高频片段有 24 次变化。全幅写入 8 次，跳过 16 次，只读对末态。矩形写入 15 次，跳过 9 次，两个都读错。当前实现能保留一些过去信息，不能保证捕捉一闪而过的状态。默认保留全幅，先改善可读性和写入落后。

## 首次独立试验

[原协议](PLAN.md)和[摘要](results.json)对应首轮，先预热并启动视频，再下达指令。本节秒数不含模型启动。彩色卡片属于调试。Safari 中琥珀色数字消失后，要求将它输入蓝色页面。M55 前三次输入正确但没有有效结束，分别用了 60.00、10.99、10.98 秒。最后一对均能在后续视频中看到 973 已填入，当前蓝色卡片为 637。M55 在 1.06 秒提议、3.09 秒结束，S35 为 0.83 和 3.37 秒。一次 S35 在任务开始前 SSH 失败。不同协议调试样本不用于估计速度。

| 冻结新题 | M55 | S35 |
|---|---|---|
| TextEdit 修改一行并保留其他文字 | 1.38 秒，调用重叠或重复，未派发 | 16.81 秒，12 次输出不符合单步约束，未派发 |
| Safari 找到 SQLite 文档并显示目录 | 1.38 秒，相同协议冲突，未派发 | 5.30 秒，标题正确，指定目录未完整可见，假完成 |

两条路线各 **0/2**。第一组文稿有一次提交前 SSH 失败。首次网页准备时来宾 TLS 失败，随后两侧均通过限定到 www.sqlite.org 的 CONNECT 转发，证书由 Safari 核验，未替换页面。首发版本见 `a922048`，网页准备见 `c20db31`。下阶段给重叠工具发出明确的未执行回执，限制同一画面的操作数，支持通用编辑动作，区分文件落盘和内容正确。

## 独立桌面的三道新题

提交 `dab25f4` 冻结[协议](WORKSPACE.md)和[源码摘要](workspace.sha256)。[逐次结果](workspace-results.json)与上面首轮分开。这次用实际工作区的控制器，在隐藏状态下启动各自的模型。为排除预热差异，提交到停止包含模型启动或连接。开机准备含前台和隔离核对，单列。第一列动作与发给来宾的尝试对应，被拒绝的单独标明。全部用秒。

| 应用 | 主模型 | 来宾准备 | 建连或加载 | 首次派发 | 停止 | 含独立复核 | 结果 |
|---|---|---:|---:|---:|---:|---:|---|
| TextEdit | 本地 35B | 22.72 | 5.49 | 7.60 | 15.75 | 18.03 | 保存后把 Pine 写成 Fir，假完成 |
| TextEdit | 双工 5.5 | 20.97 | 0.70 | 6.25 | 18.58 | 20.77 | 保存了四个原文里没有的名字，假完成 |
| Safari | 双工 5.5 | 28.72 | 0.50 | 3.37 | 11.20 | 12.87 | 点击一次，仍是空白页。错误只记录到 RuntimeError，具体原因未知 |
| Safari | 本地 35B | 22.91 | 3.32 | 5.11 | 12.14 | 14.15 | 通过。标题、摘要和前三项都在新画面中 |
| 计算器 | 本地 35B | 23.45 | 1.87 | 无 | 4.83 | 6.69 | 连续输出逗号分隔坐标，未执行，重复保护停止 |
| 计算器 | 双工 5.5 | 17.59 | 0.46 | 2.15 被拒 | 3.42 | 5.29 | 输入保护拒绝点击，没有回执 |

本地 **1/3**，双工 **0/3**。各有一次文件和编辑器完全一致但改错内容。只有一个明确地址的网页任务成功，没有共同成功的题，不能计算相对提速或据此推断谁更智能。两侧均看到宽 800 的画面，原始来宾桌面宽 1920，采集经过 1280。小字损失是待测因素。六次事前隔离测试中，每次各 14 个采样点，真实鼠标位置、前台进程和通用剪贴板变更计数均未观察到变化。没有读本机剪贴板内容。

## 把来宾显示与视频源对齐

提交 `21af863` 使用 1280×800 的虚拟显示，消除原本从 1920×1200 到 1280×800 的一次缩放。虚拟设备和点击检查在同一分辨率下工作。原有上游组维持原始分辨率。额外修正无歧义的坐标分隔符，并把固定网址清单换成由用户指令授权的单一地址。它们在[冻结说明](NATIVE_SIZE.md)中列为同时改变的因素。

在真实 TextEdit 中生成六行新的短语和数字，轮换三个宽度的先后顺序。每次从自己的实时流读取，模型看不到底稿。[18 次严格转写](readability-results.jsonl)全部正确。下表为每组中位数。读字用时从订阅实时画面开始，含半秒积累、写入与生成，不含载入模型。没有执行编辑任务。

| 宽度 | 写入视觉 token | 首次写入秒 | 读字秒 |
|---|---:|---:|---:|
| 800 | 400 | 1.05 | 2.47 |
| 960 | 570 | 1.52 | 3.46 |
| 1280 | 1000 | 2.80 | 6.08 |

保留 800 宽，随后执行[额外两道新题](native_size-results.json)。两条路线各 **0/2**，无共同成功用时。S35 的文稿题 10.17 秒，重复点击，没有编辑。M55 在 21.90 秒停止，错误地修改了单词、数字和标点，没有有效完成确认。网页题要求从索引跟进指定链接，S35 在 17.78 秒结束，进入相邻的 ANALYZE 页面。M55 在 19.84 秒结束，仍然是索引页。转写、点击、理解任务和检查结果需分别看待。

## 新文稿与原文保护

`f758c1d` 冻结[原文核对与两道新题](CHECKED_EDITS.md)。[逐次结果](checked_edits-results.json)显示双方各 **0/2**。磁盘写错均为零。一次未写入和一次写对但缺少完整画面证据，均未给分。只有一次实际写入，不宜推断错误率。此次测量没有使用权重常驻。

| 任务 | 主模型 | 来宾准备秒 | 首次派发秒 | 停止秒 | 含检查秒 | 结果 |
|---|---|---:|---:|---:|---:|---|
| 空白文稿写两行 | 本地 35B | 22.36 | 4.60 | 20.48 | 22.76 | 拒绝一次原文，后续保存正确 |
| 空白文稿写两行 | 双工 5.5 | 21.87 | 3.15 | 12.11 | 14.34 | 保存正确 |
| 只改城市 | 双工 5.5 | 24.14 | 13.84 | 25.38 | 27.61 | 拒绝一次原文，未确认，文件未变 |
| 只改城市 | 本地 35B | 28.87 | 3.82 | 9.27 | 11.32 | 拒绝两次原文，停止，文件未变 |

两次新文稿提交都在新视频中确认结束，前台文稿与文件一致，落盘字节逐字正确。两种尺寸的末帧 OCR 都读出 Studio 并漏掉紧随的单个字母 H。缺少完整的可见证据，只能确认文件正确。没有临时放宽可见判据。四次来宾预检的宿主采样均未发现鼠标位置、剪贴板计数或前台变化。

## 只保留本地权重

`67423fe` 冻结[复用条件](RESIDENT.md)。在一个临时桌面里以 800 宽视频读六份新文稿，交替顺序，每次测量只运行一个模型进程。复用前先执行另一条没有题目内容的文字指令，确认清空前后计数。两组转写各 6/6。冷启动从请求到文字返回的中位数为 3.92 秒，复用为 2.49 秒，六组配对差值的中位数为 1.45 秒。第一次视觉写入的中位数分别为 0.99 和 1.01 秒。复用节省了新进程启动时间。空闲自动释放实测 30.20 秒。详见[逐次读数](weights-read-results.json)。

随后做[两组整题](resident-results.json)，独立来宾均先完成一次无关的实时桌面读图，再打开任务应用。实际 R35 复用了权重，C35 重新加载。表中时间为秒，准备耗时另列于逐次记录。这两题的形式与早前开发集相近，只检验短任务性能。

| 任务 | 条件 | 首次提议 | 停止 | 含检查 | 结果 |
|---|---|---:|---:|---:|---|
| 写入通知 | C35 冷启动 | 3.98 | 10.73 | 12.72 | 三次编辑格式无效，文稿未变 |
| 写入通知 | R35 保留权重 | 2.11 | 8.88 | 10.78 | 同样的无效编辑 |
| 浏览网页 | R35 保留权重 | 1.95 | 9.91 | 11.70 | 网页标题正确，目录未完整呈现 |
| 浏览网页 | C35 冷启动 | 3.96 | 12.44 | 14.52 | 同样未达到目录要求 |

均为 0/2。两组的首条提议提前约两秒，没有可以比较的成功耗时。此处的短时权重复用与单题内持续写入视觉上下文是两个独立功能。复用不修复工具格式、页面定位或理解错误。

## 本地动作语法

`15b1778` 固定了[语法和两道文稿题](SYNTAX.md)。[四次按题配对的记录](syntax-results.json)只改变本地解码是否约束输出格式。范围包括坐标、按键、编辑、等待、完成与求助，规则不含题目文字。来宾冷启动时间单列，其他时间从提交算起，单位秒。

| 任务 | 生成方式 | 准备 | 首次提议 | 停止 | 含检查 | 无效格式次数 | 结果 |
|---|---|---:|---:|---:|---:|---:|---|
| 三行日程 | 自由 | 17.50 | 4.09 | 9.09 | 11.09 | 3 | 重复失败，无写入 |
| 三行日程 | 有语法约束 | 21.75 | 3.96 | 17.13 | 19.14 | 0 | 通过，先拦下一次错误原文 |
| 修改库存 | 有语法约束 | 21.39 | 4.04 | 12.40 | 14.48 | 0 | 通过，原有数量翻倍且保留其他文字 |
| 修改库存 | 自由 | 24.92 | 3.93 | 11.59 | 13.63 | 3 | 重复失败，文件未变 |

有约束 **2/2**，自由解码 **0/2**。通过的两次均有编辑回执、更新后视频、模型确认、逐字正确的磁盘文件和末帧可见证据。未修改评分，也没有重跑旧题。两道小样本均来自文本编辑，分别与开发中的多行写入和局部修改类似。这里只支持保留 TextEdit 动作语法。未验证对其他应用的效果，也没有共同成功用时。

## 三页演示文稿与输入检查

[独立桌面回归](../macarena/observer_eval/SLIDES.md)沿用公开的世界模型题，只能作为回归。两组均未交付合格 PPTX。本地 35B 在 9.94 秒、双工 5.5 在 3.27 秒因输入被拦截而停止。环境准备分别用时 63.82 和 60.71 秒。没有整题完成用时。不可读目录、末帧和回执见[实测摘要](presentation-results.json)。

另开来宾做[点位诊断](presentation_hit_probe.py)。同一屏幕上的可访问性查询可能返回 `-25208`，表示应用未实现对应查询。模板选择界面 80 个采样点中，47 个出现该错误但经 [AppKit 鼠标命中检查](https://developer.apple.com/documentation/appkit/nswindow/windownumber%28at%3Abelowwindowwithwindownumber%3A%29) 属于 Impress。仅在此错误下，允许进一步核对来宾单屏、鼠标目标窗号、可见性、普通图层、进程和前台状态。不能以矩形相交认定归属。

在模板选择和后续两次文稿界面，每个命中分类各取一个位置检查。15 次检查均符合归属，Safari、通知中心和访达均被拒绝。在模板中一个原本不可查询的位置进行了一次真实点击，随后画面更新、前台仍为 Impress。双工组首次点击的位置在新模板界面复现了上述错误。未证明本地组最后一次点击受阻的具体原因。这里的点位只用于诊断，修复后没有改写正式成绩。[诊断数据](desk-results.json)中 targets 的三项依次为实际鼠标目标、可访问性结果和从前到后第一个相交的窗口。

修复后[单独冻结的回归](presentation-input-results.json)仍然各 0/1。本地组 97.18 秒后停在文件权限框前，写入了一页标题和过长的正文。双工组 21.86 秒，两个点击提议未形成有效操作。没有授权系统权限。环境准备和逐步证据见[回归明细](../macarena/observer_eval/SLIDES.md#修复点位归属后的额外回归)。

## 工作区的隔离与打断

[真实工作区检查](../../stream_runtime/skydive_desk/check.py)使用随机文稿、一个真实模型任务和另一个正在发送输入的操作序列。来宾指针移动，剪贴板写入、读回、恢复。隔离阶段宿主采样 14 次，整轮首尾另取两次，指针位置、通用剪贴板变更计数与前台进程号均无变化。没有读取宿主剪贴板内容。采样无法排除间隙中的瞬时变化，用户操作也可改变这些计数。

隐藏时来宾继续收到 67 帧回调，预览没有转发。在重新显示后核验导出的副本，文本相符。模型任务打断耗时 0.243 秒，打断后派发 0 次。另一次打断时全选按键已发出，未执行后续粘贴。计入等待后续画面的上界为 0.594 秒。以上为单次结果。还用打包的程序做了隐藏启动、实时预览、加入、移出和退出联调。拖放通过屏外事件处理测试，未操纵用户鼠标做人工拖放。

在[打包应用联调](verify_panel.py)中，第一次输入被过期预览保护拒绝。面板现在串行更新预览，在切换应用或完成手动操作后同步最新帧，继续严格比较点击时所见与来宾当前像素。随后两次测试通过输入、全选、复制、粘贴、保存、回读、应用移出和退出。另两次从来宾计算器复制数字并粘贴到文本编辑，核对文稿全部字节，也都通过。四次成功测试的宿主采样分别为 1,514、1,669、1,117 和 1,310 次，指针、通用剪贴板计数和前台进程均未观察到变化。记录包括[首次失败](panel-results.json)。测试没有显示面板或使用宿主鼠标，不验证手工拖放的体验。

启用短时权重复用的[额外打断检查](desk-warm-results.json)中，打断用时 0.33 秒，已加载的模型进程释放，未再派发旧操作。隐藏期间视频继续，81 次画面回调、0 帧预览。原文不符的替换未改变文稿。已发出全选键时打断，后续粘贴未发出，含等待新画面的上界为 0.505 秒。

### 拖入其他应用

扩展到来宾已安装的普通应用后，又运行三次打包程序。在原有的跨应用剪贴板检查后，加入词典和时钟，给词典发出导航键，切换应用，再分别通过右键移出处理器和移出区撤销。三次分别采样 1,770、1,751 和 1,377 次。后两次还用私有的拖放剪贴板传递本机应用 URL 和移出标识，核对无来源的移出请求被拒绝。没有用鼠标实际拖动访达图标，也未测试各应用的业务任务。加上前四次通过的检查，共 10,508 次采样，三项宿主变化计数均为零。[记录](panel-results.json)保留了最初因预览过期而中止的一次，该次的 695 个采样没有计入总数。

独立的[应用切换检查](desk-app-results.json)在字体册前台时验证导航键，切至计算器后用同一个字体册目标再次请求派发，来宾在发出按键之前拒绝了请求。移出后台的字体册后计算器仍保有操作权。同次本地模型打断用了 0.287 秒，释放进程后没有继续派发。已经开始的全选操作结束后没有粘贴。以上是工作区输入测试，未计入模型整题得分。

## 复核

用仓库根目录运行以下命令。首轮在修正重叠调用之前冻结，必须回到相应版本核对。原始事件、密钥、模型文件和虚拟机均留在本机。这里只提交脱敏摘要及其原始日志哈希。

```sh
tmp=$(mktemp -d)
git archive a922048 experiments/stream_decision | tar -xf - -C "$tmp"
(cd "$tmp/experiments/stream_decision" && shasum -a 256 -c first.sha256)
python3 experiments/stream_decision/report.py | cmp - experiments/stream_decision/results.json
git archive dab25f4 | tar -xf - -C "$tmp"
(cd "$tmp" && shasum -a 256 -c experiments/stream_decision/workspace.sha256)
python3 experiments/stream_decision/workspace_report.py | cmp - experiments/stream_decision/workspace-results.json
git archive 21af863 | tar -xf - -C "$tmp"
(cd "$tmp" && shasum -a 256 -c experiments/stream_decision/native_size.sha256)
python3 experiments/stream_decision/workspace_report.py --native-size | cmp - experiments/stream_decision/native_size-results.json
git archive 7daaa06 | tar -xf - -C "$tmp"
(cd "$tmp" && shasum -a 256 -c experiments/stream_decision/presentation.sha256)
python3 experiments/stream_decision/presentation_report.py | cmp - experiments/stream_decision/presentation-results.json
git archive e6b6f89 | tar -xf - -C "$tmp"
(cd "$tmp" && shasum -a 256 -c experiments/stream_decision/presentation_input.sha256)
python3 experiments/stream_decision/presentation_report.py --input-fix | cmp - experiments/stream_decision/presentation-input-results.json
git archive f758c1d | tar -xf - -C "$tmp"
(cd "$tmp" && shasum -a 256 -c experiments/stream_decision/checked_edits.sha256)
python3 experiments/stream_decision/workspace_report.py --checked-edits | cmp - experiments/stream_decision/checked_edits-results.json
git archive 67423fe | tar -xf - -C "$tmp"
(cd "$tmp" && shasum -a 256 -c experiments/stream_decision/resident.sha256)
python3 experiments/stream_decision/workspace_report.py --resident | cmp - experiments/stream_decision/resident-results.json
git archive 15b1778 | tar -xf - -C "$tmp"
(cd "$tmp" && shasum -a 256 -c experiments/stream_decision/syntax.sha256)
python3 experiments/stream_decision/workspace_report.py --syntax | cmp - experiments/stream_decision/syntax-results.json
w=runs/observer26/stream35
python3 experiments/stream_decision/desk_report.py "$w/check-desk7.log" "$w/hit-6.log" | cmp - experiments/stream_decision/desk-results.json
python3 experiments/stream_decision/desk_report.py "$w/check-desk9.log" "$w/hit-6.log" | cmp - experiments/stream_decision/desk-warm-results.json
python3 experiments/stream_decision/desk_report.py "$w/check-desk11.log" | cmp - experiments/stream_decision/desk-app-results.json
```
