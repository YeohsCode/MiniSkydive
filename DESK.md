# 同一台 Mac 上的独立工作区

实验功能。运行 `./start_app.sh` 会在当前 macOS 登录会话添加名为 MiniSkydive 的 1440×900 扩展显示器。应用仍在你的 Mac 上运行，使用原有登录、原有文稿和原有权限。移入的是窗口本身。请先在无敏感信息的副本上试用。

## 操作

1. 打开想交给模型的文稿，保留普通窗口，退出全屏，再切回自己的其他应用。当前仅接收已经运行的后台应用。
2. 从访达把应用图标拖入预览区，或点击文本编辑、Safari、PowerPoint 快捷项。每个应用绑定一个窗口。如果应用有多个窗口，会选它当前的焦点窗口。先核对预览，再提交指令。
3. 菜单栏图标可以显示、隐藏或打断。关闭面板后任务继续。运行中点击预览会请求打断。已经发给应用的单次操作仍可能完成。
4. 空闲时，在画面内点击或滚动。选中文字后可复制到工作区内存，切换到另一个窗口后粘贴。仅支持向系统公开了选区的普通文字控件，不支持图片、文件或富文本剪贴板。窗口操作使用原应用的保存机制，可能直接修改真实文件。
5. 将左侧图标拖到移出区，或右键移出。先撤销操作，再恢复原位置和尺寸。退出会尝试还原所有窗口、清空工作区剪贴板并释放扩展屏。异常退出、窗口被关闭或应用不接受移动时位置可能无法还原。

## 适用范围

- 这是同一个 WindowServer 下的扩展屏。鼠标位置由工作区记录，预览绘制指针。点击依赖目标窗口内的辅助功能控件，按键定向发给进程。复制读取选区，粘贴用私有文字缓冲区。没有系统鼠标移动、全局键盘投递或通用剪贴板回退。此机制不能阻止目标应用自身激活、改变剪贴板或弹出新对话框。
- 窗口进入前台、移动、切换文稿窗口或失去身份验证时，停止继续输入。应用的画布、另存为窗口、全屏放映等可能无法控制。隐藏面板会停止预览输出，模型继续在本地接收已选窗口的视频。激活应用、切换文稿及新建窗口需要重新核对。
- 本机入口只用本地 Qwen3.6-35B-A3B。工作区和其他应用共享算力。当前实现使用非公开的 CGVirtualDisplay 接口，在 macOS 15.5 上验证了挂接和释放。系统升级可能影响兼容性。增加或移除显示器时系统可能短暂重排窗口。实测范围见[原生 PowerPoint 回归](experiments/stream_decision/NATIVE_PPT.md)。
- 原有服务器和 MCP 仍有独立的控制通路。旧版[虚拟机实验](VM_EXPERIMENT.md)只从 `./start_app.sh --vm` 进入，使用独立来宾与输入通路。ModelBest 的授权和实测范围仅限旧来宾实验。

## 构建和检查

在已配置的 Apple Silicon Mac 上，使用 Swift 6、本项目的 Python 3.12 环境 `.local/pairenv` 和 Homebrew llama.cpp、pkg-config。需要辅助功能和窗口采集权限。推理使用 [GGUF 目录](https://huggingface.co/lmstudio-community/Qwen3.6-35B-A3B-GGUF/tree/main)中的 Q4_K_M 和 BF16 视觉投影。可用 `--model-dir` 显式指定目录。启动器也会在本机和已挂载盘的 LM Studio 标准目录查找。构建的应用依赖当前工作树。

```sh
./start_app.sh --package
./start_app.sh --verify
./start_app.sh --hidden
./start_app.sh --keep-warm
```

前两项不挂接显示器。后两项是两种启动方式。短时保留权重最多 30 秒，每题重新初始化视觉上下文。运行离线单元测试时不启动任何应用。

```sh
export PYTHONPATH="$PWD/src:$PWD/stream_runtime:$PWD/experiments:$PWD/experiments/macarena:$PWD/experiments/macarena/observer_eval"
.local/pairenv/bin/python -m unittest stream_decision.test_native
```
