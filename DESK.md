# 独立桌面

本分支在 Apple Silicon Mac 上把电脑操作交给临时 macOS 虚拟机。它有独立的登录会话、窗口、键盘、指针和剪贴板。打开工作区能看到实时画面，隐藏后任务继续。宿主不接收模型产生的按键、粘贴或点击。桌面和主模型的实测分开报告，见[隔离与任务结果](experiments/stream_decision/RESULTS.md)。

## 使用

在已配置的工作树里双击 `app/build/MiniSkydiveDesk.app` 或运行以下命令。应用依赖这份工作树和本地磁盘，请保留在 `app/build` 里。

```sh
./start_app.sh
./start_app.sh --desk --hidden
```

两条命令任选一条。第二条只在菜单栏显示图标。单击重叠窗口图标切换显示和隐藏，右键可打断或结束桌面。首次准备要启动临时系统，主窗口可以先收起。一次只开一个工作区。

1. 点左侧的文本编辑、Safari 或计算器，或从访达拖入独立桌面已安装的其他 `.app`。拖入时只传应用标识，来宾打开自己的实例。应用多时可以滚动左侧列表。把已加入的图标拖到左侧移出区，或右键选择「从独立桌面移出」。这会打断当前任务、撤销操作权并隐藏来宾里的应用。重新加入可以继续使用。移出不会清理数据，结束临时桌面时才会清除。
2. 在指令框输入任务，点击开始。一次只授权当前应用。Safari 可按用户指令里的单个 HTTPS 地址直接打开一页，也可以点页面上的链接。直接打开只接受简单域名和路径，拒绝登录信息、端口、IP、查询参数和片段。此限制只针对直接导航命令，来宾通过 NAT 联网，网页本身的请求和跳转不受这个 URL 解析器过滤。
3. 点击打断、在任务运行中点击画面、提交新指令或从菜单栏打断。先让旧指令失效，已发往来宾的一次操作可能完成。切换或移出应用前也会先打断。面板隐藏时可以从菜单栏打断，无需先调出预览。
4. 空闲时在画面内点击、滚动。右键画面可将当前应用中的选区或计算器结果复制到来宾剪贴板，前提是该应用支持复制。切回文本编辑，在插入点粘贴、保存，也可手动输入或撤销。手动跨应用复制由用户触发。没有全局快捷键。预览过期、目标应用不在前台或指向别的进程时会拒绝输入。宿主上的正常复制粘贴只服务于用户自己操作的应用。
5. 拖入 UTF-8 的 `.txt` 或 `.md` 文件可编辑副本，最多 32 KiB。请在打开文本编辑之前拖入，否则该会话已有空白文稿。每个桌面目前一份。原文件不会被覆盖。先保存，再点「导出已保存副本」，在宿主选择一个新文件名。导出只读这份已保存的副本，输出为纯文本。模型无权操作宿主文件选择器。磁盘和编辑器一致只说明保存状态，仍需核对内容。
6. 关闭窗口只隐藏，右键菜单里的「结束临时桌面」会要求确认。退出、异常中断或主进程被终止可能丢失未导出的内容。请先导出成果。异常退出也可能留下一次性磁盘或临时目录。

普通 [macOS 空间](https://support.apple.com/guide/mac-help/work-in-multiple-spaces-mh14112/mac)可以移动窗口，同一会话的[通用剪贴板](https://developer.apple.com/documentation/appkit/nspasteboard/general)由应用共享。这里采用独立系统，不能跨系统搬运正在运行的应用进程、未保存的窗口或登录状态。来宾没有共享个人目录、宿主剪贴板、USB、麦克风或摄像头。预览通过 [ScreenCaptureKit](https://developer.apple.com/documentation/screencapturekit/sccontentfilter) 绑定指定来宾窗口，核实 PID、图层和尺寸。渲染层低于壁纸，不接收用户的鼠标事件，不捕获系统组合键。画面或来宾失效时不接管宿主。虚拟机和模型仍共用本机算力和内存。

## 拖入其他应用

例如把访达中的「词典」拖到实时画面。来宾在 `/Applications` 和 `/System/Applications` 顶层查找同一应用标识，要求只有一个匹配项，并且有普通前台窗口。不会复制或安装本机程序。若来宾未安装、存在多个匹配项、只有后台进程、出现首次使用弹窗或无法核实窗口，先查看状态栏提示。系统设置、终端、密码和自动操作等应用受限。

加入后会核对来宾进程号、安装路径、应用标识、可见窗口和输入焦点。新增应用支持点击、滚动和导航，模型不能用这个入口输入文字、粘贴或另开应用。切换应用由用户操作。应用本身可能联网。文本编辑的保存和导出只用于工作区文稿。

## 模型怎样编辑文稿

模型从视频读出准备替换的原文，并同时提交原文和新内容。工作区在选中全文和粘贴前都会重新核对。原文不符时不粘贴，不把文件内容返回给模型。首次核对失败后允许模型再试一次。手动输入和撤销仍由用户控制。模型一次最多提交 1,024 个原文字符和 1,024 个替换字符，单次生成的令牌预算还会限制实际长度。原文一致只能证明选中了所描述的文字，无法保证新内容正确。请在导出前核对画面。

## 选择模型

连续给本地模型派任务时，可执行 `./start_app.sh --desk --keep-warm`。这会在当前桌面保留本地模型权重最多 30 秒，复用期间占用统一内存。首次任务仍需载入。每次结束重置注意力缓存、循环状态和采样器，新任务重新观察。中断或读取失败时丢弃进程。默认不保留权重。该选项不能与 `--modelbest` 同时使用。

默认本地运行。一个任务使用一个 Qwen3.6-35B-A3B 实例和一份持续视频上下文。需要 [GGUF 目录](https://huggingface.co/lmstudio-community/Qwen3.6-35B-A3B-GGUF/tree/main)中的 `Qwen3.6-35B-A3B-Q4_K_M.gguf` 与 `mmproj-Qwen3.6-35B-A3B-BF16.gguf`。检查过的[权重摘要](experiments/macarena/observer_eval/LOCAL35.md)和实测设备见原记录。启动器会查找用户和外接盘上的标准模型目录。找不到唯一匹配时可显式指定。

```sh
./start_app.sh --desk --model-dir "$VISION_GGUF_HOME"
```

以下选项会使用可能计费的 [ModelBest MiniCPM-o 5.5 实时接口](https://platform.modelbest.cn/console/docs/api/o5_5)。只在运行任务时发送指令、整张来宾画面、工具状态和静音音轨。即使隐藏面板，正在运行的任务仍继续发送。请勿在这种模式下导入敏感内容或在画面里留下私人资料。没有自动切换后端。

```sh
./start_app.sh --desk --modelbest
```

密钥保存在项目根目录 `.env.dev` 的 `MODELBEST_API_KEY` 字段，文件权限 `0600`。该文件不应加入 Git、日志或应用包。仅访问官方 WSS 域名，拒绝重定向。网络确需指定出口时，可在该文件中同时填写 `MODELBEST_INTERFACE` 和 `MODELBEST_IPV4`。命令行的一对 `--interface` 和 `--ipv4` 优先。仅作用于该连接，仍校验官方域名证书，不调整系统 DNS 或 Safari 网络配置。更换网络或服务地址变化时请重新核对，两项一起去掉可恢复普通解析。连接或证书失败时终止云端任务，不切换模型。

## 从源码准备

实测环境为 Apple Silicon、macOS 15、Python 3.12、Swift 6、Homebrew 的 llama.cpp 12359、pkg-config 和 sshpass。使用[配对环境](experiments/paired/README.md)的 `.local/pairenv` 与[已获授权的 MacArena 底盘](experiments/macarena/README.md)和 `.local/arenaenv`。依赖固定版本的干净 MacArena 和相邻上游工作树，以便复核实验。`ARENA_STORAGE` 指向已配置的 APFS 存储根。没有已核验的底盘时不会尝试安装系统、修改权限或回到个人桌面。系统可能需要用户授予捕获窗口权限。工作区不使用宿主辅助功能来发送操作。

```sh
./start_app.sh --desk --package
./start_app.sh --desk --verify
./start_app.sh --desk --verify-live
```

打包只构建本地启动应用。第二条构建独立来宾程序与本地推理进程、核验工作树和基础盘，并在屏外检查空面板。第三条实启一个临时系统，不显示宿主窗口，不调用模型，核对视频传输、手动编辑、计算器到文本编辑的跨应用复制、文件回读、词典和时钟的拖入、切换、移出和退出。用专用拖放剪贴板测试接收端，所有测试输入均发往来宾。启动时若出现 MacArena 的可选代理列表缺失日志，工作区不会使用该代理池。

使用已准备好的本地模型核对输入隔离、文稿和打断。诊断只采样宿主鼠标位置、前台进程号和剪贴板变化计数，只报告变化次数。用户同时工作会让数字变化。

```sh
d=experiments/macarena/observer_eval
export PYTHONPATH="$PWD/src:$PWD/stream_runtime:$PWD/experiments:$PWD/experiments/macarena:$PWD/$d"
export NO_PROXY=localhost,127.0.0.1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
.local/pairenv/bin/python -m unittest discover -s experiments/stream_decision
.local/pairenv/bin/python -m stream_decision.verify_panel
.local/pairenv/bin/python -m skydive_desk.check --model-dir "$VISION_GGUF_HOME"
.local/pairenv/bin/python -m skydive_desk.check --keep-warm --model-dir "$VISION_GGUF_HOME"
```

## 范围

新桌面采用独立输入通道。旧单窗口脚本和 `skydive_agent.stream_session` 命令行保留[只读预览](STREAM.md)，拒绝 `--execute`。原版 API、MCP、历史实验和过去构建的应用仍可能操作个人桌面。隔离保证只适用于这里的独立桌面。Impress 在一次性评测环境单独安装，当前基础盘没有安装它。
