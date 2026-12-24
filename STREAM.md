# MiniSkydive · EfficientStream 0.8B 实验分支

macOS 14 以上，Apple Silicon，Python 3.12，Swift 6，已登录且可调用 `gpt-6.1-terra` 的 Codex CLI。这个分支使用原生 MiniSkydive 浮窗。上游 DMG、HTTP 接口、API Key、旧的安装脚本均不用于这个分支的流式入口。

## 从源码启动

在仓库根目录执行以下命令。模型会按固定版本下载并验证文件校验值。如果已有同布局的模型目录，可先设置 `HELLJUMPER_MODELS` 指向该目录，跳过已验证的文件。

```bash
uv venv --python 3.12
uv pip install -r requirements-stream.lock
./start_app.sh --fetch efficientstream-mlx
./start_app.sh --windows
./start_app.sh --window 123
```

把 123 换成目标窗口编号。请先选择无私人数据的测试窗口。默认只提出操作。窗口关闭、移动、尺寸或所有者变化会中止会话。Ctrl+C 或退出浮窗释放会话。停止单个任务会保留当前窗口的本地视频观察。

- 在浮窗输入指令。首次启动需要系统屏幕录制权限，实际采集进程是 Python。
- 开启语音前运行 `./start_app.sh --fetch silero-vad sensevoice-int8`。默认不录音，按住麦克风录音，松开才提交完整语音。首次授权后重新按住；按 Esc 或超过 20 秒会取消本次录音。
- `--once --instruction '…'` 只跑一题。`--plan-only` 只取第一轮规划。只读模式可用 `--region X Y W H` 限制窗口区域。坐标采用窗口相对坐标。
- `--execute` 允许对指定的前台窗口发送真实 Quartz 输入，要求辅助功能权限。现阶段定位不稳定，建议保留默认只读。已发出的输入无法撤回。后续视频必须确认输入结果。
- `--record-model-text` 会把模型文字及语音转写写到标准输出，仅在测试页面开启。不要公开含个人信息的日志。

## 选择观察模型

默认使用 EfficientStream 0.8B。要试 MiniCPM-o 4.5 MLX 4-bit 的本地视频观察器，在两个命令中使用同一模型标识。

```bash
./start_app.sh --fetch minicpm-o-4_5-mlx-4bit
./start_app.sh --window 123 --observer minicpm-o-4_5-mlx-4bit
```

这条路径使用 MLX 自建的流式视觉缓存。OpenBMB 官方双工协议在独立环境做[单独的真实窗口测试](experiments/DESKTOP.md)，没有把监听、空输出或不完整的轮次转成操作。两种观察器均明确选择，加载失败即停止。

普通和浮动窗口的矩形用于估计遮挡，透明区域可能被高估，更高层的系统界面不计入。估计全遮时会话停止。采集日志分别记录最近一次完整缓冲区和像素变化时间。输入后只有画面变化才能进入结果核验。点击要求两个不同缓存提交的标签与位置互相吻合，仍不能保证命中。`--execute --once --one-click` 最多允许发出一次鼠标点击，拒绝其他输入。默认保持只读。

## 接入位置

[Swift 会话](app/Sources/MiniSkydiveKit/Session/SkydiveSessionClient.swift)与[本地会话](src/skydive_agent/stream_session.py)通过父子进程管道交换任务、停止事件、麦克风 PCM 和状态。沿用 MiniSkydive 的浮窗、任务列表、语音采集、热键、字幕与会话消息。配置界面显示窗口和操作权限。单次只读测试不注册全局快捷键。

本地 Python 进程直接从指定窗口的 ScreenCaptureKit 流读取视频，按时间戳采样 4 FPS，每 500 ms 封装。默认的 EfficientStream 以 MLX INT4 线性层和 INT8 共享词表持续推理。视觉记忆跨任务延续，指令与可过期画面分开。缓存追问不重复编码图片。新页面或处理缺口可以撤销未执行计划。

`terra_controller` 选用 Codex stdio。实机 [model/list](experiments/results/model-list.json) 返回 text 和 image，未列出视频通道。当前适配器只传任务和状态文字、证据出处及动作回执。文字可能包含页面内容或口述信息。这是这个适配器的选择，无法据此判断其他系统或 Skydive 内部的协议。

这个入口不会启动上游的截图历史、WebSocket 服务器或全屏坐标执行器，不写截图、录音、视频文件。执行层采用窗口范围受限的 Quartz 事件。未接入上游原来的图片推理循环。其他平台的上游代码留在仓库中，未参与 macOS 实测。

## 验证

[真实 TravelHub 测量与失败记录](experiments/RESULTS.md) · [包含的运行时代码及许可](stream_runtime/README.md)

```bash
PYTHONPATH=src:stream_runtime .venv/bin/python experiments/check_stream.py
swift test --package-path app --filter 'wireCommandParsingAndMapping|frameDiffRectDetection|inkParsingAndProjection|inkPaletteColors'
```

上述检查只覆盖已有记录和工程函数。重新推理须按实验报告启动真实窗口。
