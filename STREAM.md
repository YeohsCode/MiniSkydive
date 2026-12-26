# MiniSkydive 的 macOS 单窗口入口

macOS 14 以上，Apple Silicon，Python 3.12，Swift 6，已登录且可调用 `gpt-6.1-terra` 的 Codex CLI。这个分支使用原生 MiniSkydive 浮窗。上游 DMG、HTTP 接口、API Key、旧的安装脚本均不用于这个分支的流式入口。

## 从源码启动

在仓库根目录建立环境。用 `--windows` 查看窗口编号。**只选择可以交给远端模型查看的测试窗口。** 即使只读，`--visual-terra` 也会将指令、所选窗口的 JPEG 历史和操作反馈经已登录的 CLI 发给 Terra。若用了语音，指令包含转写文字。远端服务的数据处理受账号和服务设置约束。

```bash
uv venv --python 3.12
uv pip install -r requirements-stream.lock
./start_app.sh --windows
./start_app.sh --visual-terra --window 123
```

把 123 换成目标窗口编号。显式图文模式默认无本地观察器，只显示提议的操作类型。窗口关闭、移动、尺寸或所有者变化会中止会话。Ctrl+C 或退出浮窗释放会话。停止单个任务会保留当前窗口的视频流。

- 在浮窗输入指令。首次启动需要系统屏幕录制权限，实际采集进程是 Python。
- 开启语音前运行 `./start_app.sh --fetch silero-vad sensevoice-int8`。默认不录音，按住麦克风录音，松开才提交完整语音。首次授权后重新按住；按 Esc 或超过 20 秒会取消本次录音。
- `--once --instruction '…'` 只跑一题。只读模式可用 `--region X Y W H` 限制窗口区域。坐标采用窗口相对坐标。默认每题最多 8 次主请求，最长 120 秒。
- `--execute` 允许对指定的前台窗口发送真实 Quartz 输入，要求辅助功能权限。现阶段定位不稳定，建议保留默认只读。已发出的输入无法撤回。后续视频必须确认输入结果。
- `--record-model-text` 会把模型文字及语音转写写到标准输出，仅在测试页面开启。不要公开含个人信息的日志。

## 主模型与可选的连续观察

[WindowTask](stream_runtime/skydive_live/window.py) 在每题开始时创建独立的开发版 `SkyDiveRuntime`，从所选窗口的同一条视频流取图。主模型保留视觉历史、推理、定位、决策和在线验收。临时历史保存在内存，关闭跨题记忆、终端工具、跨窗口操作和模型回退。这一路径独立于 WebSocket 的 `config.toml`，禁用候选预取和批量派发。不能当成[干净上游的基线](experiments/macarena/observer_eval/PLAN.md)。

要加本地观察器，先下载和核对固定版本的权重。可设置 `HELLJUMPER_MODELS` 指向已有的同布局目录。下面两组选一组即可。

```bash
./start_app.sh --fetch efficientstream-mlx
./start_app.sh --visual-terra --window 123 --observer efficientstream-mlx

./start_app.sh --fetch minicpm-o-4_5-mlx-4bit
./start_app.sh --visual-terra --window 123 --observer minicpm-o-4_5-mlx-4bit
```

这条路径使用 MLX 自建的流式视觉缓存。OpenBMB 官方双工协议在独立环境做[单独的真实窗口测试](experiments/DESKTOP.md)，没有把监听、空输出或不完整的轮次转成操作。两种观察器均明确选择，加载失败即停止。

观察器按 4 FPS、500 毫秒一批消费连续窗口视频。有相同来源和像素证据的变化可以提醒主模型，或拦下尚未派发的输入。无需观察器给出坐标。完成要求主模型确认，且审核图像来自最后一次操作之后的视频，有可见变化。这个检查仍可能误判，重要结果需要独立核对。[实测](experiments/macarena/observer_eval/RESULTS.md)没有证明观察器能稳定提速。

`--execute` 限于所选前台窗口中的点击、短文本及少量按键。全遮、窗口变化或无法确认前台时停止或拒绝派发。`--execute --once --one-click` 最多允许一次鼠标点击。矩形遮挡估计可能漏掉系统界面，焦点检查之后仍可能出现弹窗。不要用此模式处理敏感数据、授权、对外发送或不可撤销的操作。

## 接入位置

[Swift 会话](app/Sources/MiniSkydiveKit/Session/SkydiveSessionClient.swift)与[本地会话](src/skydive_agent/stream_session.py)通过父子进程管道交换任务、停止事件、麦克风 PCM 和状态。沿用 MiniSkydive 的浮窗、任务列表、语音采集、热键、字幕与会话消息。配置界面显示窗口和操作权限。单次只读测试不注册全局快捷键。

## 旧文字入口的区别

为保持现有数据范围，省略 `--visual-terra` 仍使用旧的 `terra_controller`，默认加载 EfficientStream，`--plan-only` 仅适用于此入口。它可能等待本地模型返回定位结果，已经停止用作 MiniSkydive 的观察实验。以下说明只针对这条历史路径。

`terra_controller` 选用 Codex stdio。实机 [model/list](experiments/results/model-list.json) 返回 text 和 image，未列出视频通道。当前适配器只传任务和状态文字、证据出处及动作回执。文字可能包含页面内容或口述信息。这是这个适配器的选择，无法据此判断其他系统或 Skydive 内部的协议。

这个入口不会启动上游的截图历史、WebSocket 服务器或全屏坐标执行器，不写截图、录音、视频文件。执行层采用窗口范围受限的 Quartz 事件。未接入上游原来的图片推理循环。其他平台的上游代码留在仓库中，未参与 macOS 实测。

## 验证

[真实 TravelHub 测量与失败记录](experiments/RESULTS.md) · [包含的运行时代码及许可](stream_runtime/README.md)

```bash
PYTHONPATH=src:stream_runtime .venv/bin/python experiments/check_stream.py
swift test --package-path app --filter 'wireCommandParsingAndMapping|frameDiffRectDetection|inkParsingAndProjection|inkPaletteColors'
```

上述检查只覆盖已有记录和工程函数。重新推理须按实验报告启动真实窗口。
