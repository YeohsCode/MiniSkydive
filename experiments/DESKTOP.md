# macOS 原生桌面对照 · 2026-12-21

**保留 0.8B 作为默认观察器，两个模型都不适合直接负责精确点击。** 在两道原生应用题上，加入复核后两组均为 0/2 可执行提议。另一次受限实操发送过一次鼠标点击，画面未确认结果。当前默认只读。

## 最后一轮只读复测

系统计算器要求点数字 8。文本编辑打开临时富文本文档，要求点粗体。实际浮窗连接指定窗口，ScreenCaptureKit 连续采集，采样 4 FPS，500 ms 一组，窗口内存处理。两端用同一[题单](desktop-tasks.json)、定位协议和 gpt-6.1-terra，至多三次调用。模型固定版本及校验值在每份日志首行。静止时系统会发送 idle 回调。所有采样点的目标应用均在前台，普通与浮动窗口矩形的估计遮挡不超过 1.51%，没有采样积压丢弃。没有使用 AX 控件、OCR 或额外图片推理。两道题用于调试与复测，不能衡量未见题准确率。

| 观察器与原始记录 | 首次缓存查询 | 会话至失败 | 失败点 |
|---|---:|---:|---|
| [0.8B 计算器](results/desktop/es-Calculator.jsonl) | 840 ms | 15.82 秒 | 回答为数组，字段不合约定，报点 10,8 |
| [MiniCPM 文本编辑](results/desktop/mini-TextEdit.jsonl) | 1891 ms | 21.68 秒 | 中心 100,100，另问边界纵向 20–40，格式和位置都不吻合 |
| [MiniCPM 计算器](results/desktop/mini-Calculator.jsonl) | 1784 ms | 28.25 秒 | 模型称看不到标有 8 的按键，等待核验失败 |
| [0.8B 文本编辑](results/desktop/es-TextEdit.jsonl) | 825 ms | 17.12 秒 | 返回小数点 0.52,0.11，缺完整证据结构 |

按表中顺序执行。首次查询包含等待缓存可读的时间。会话从 configuration 到 task_result，不含进程启动和权重加载。不能推算成功用时。最后一次计划用完预算后仍可能空等，复测后增加预算耗尽退出和禁止无剩余核验额度时执行的保护，未对这两项重新计时。

## 改造过程

- [0.8B 计算器](results/desktop/original-es-Calculator.jsonl)与[文本编辑](results/desktop/original-es-TextEdit.jsonl)第一次分别报 8,8 和 1000,1000，未给出可解析的定位。两组复测时共同缩短中心点提示，另问实际标签与边界，不把首答透传给第二问。要求来自后续提交、同一页面、无中间像素更新、相同标签、点在框内。拒绝面积达到窗口一半的宽泛框。这是保守的工程选择，可能误拒大控件。同一模型两次同意仍可能同时出错。
- MiniCPM 原始 MLX 观察器重复处理静止画面，[计算器](results/desktop/original-mini-Calculator.jsonl)和[文本编辑](results/desktop/original-mini-TextEdit.jsonl)分别跳过 12 和 20 个采样，追问均超时，未调用 Terra。仅复用视觉特征并取消无用的自发报告后，[计算器](results/desktop/reuse-Calculator.jsonl)和[文本编辑](results/desktop/reuse-TextEdit.jsonl)仍超时。
- 修复新一轮写入让已发布提交暂时不可见的问题。MiniCPM 只在系统明确通知 idle 且仍引用同一像素对象时延长现有视觉片段，保留实际视觉来源帧号。完整新缓冲区仍经过模型。除首组外，每组中位处理耗时从 639/891 ms 降到 [39](results/desktop/idle-Calculator.jsonl)/[43](results/desktop/idle-TextEdit.jsonl) ms，代表静止窗口。此时粗体出现合规提议 133,33，未执行该点。
- 加入边界复核前的[一次实操](results/desktop/click-TextEdit.jsonl)重新规划后得到 10,35。程序在临时文档内发送一次点击，后续 8 秒没有新的像素变化，记录 unverified_input。没有继续操作。一次更早的实操尝试在定位前因采集停止异常退出，无输入。没有保留临时文档、图片或录像。
- OpenBMB 官方协议独立运行。使用同一份 MLX 4-bit 权重，经重排在 PyTorch MPS 上运行发布代码，关闭音频生成。对[计算器](results/desktop/official-Calculator.jsonl)和[文本编辑](results/desktop/official-TextEdit.jsonl)各传两个连续视频单元，共八个采样。两次视觉提交均为监听，随后文字追问均返回不完整的发言标记。没有把残缺输出作为答案，没有调用 Terra。计算器有一次与其他窗口重叠，表外单独重跑取前台记录。此检查不代表音频双工验收。

## 复测方法

先按 [STREAM.md](../STREAM.md) 安装环境及两款权重。若应用已打开，测试脚本会退出，避免操作已有窗口。结果目录需使用新名称。默认只读，编号 0 为计算器，1 为文本编辑。仅显式指定 1-click 才允许在临时文档中发出至多一次鼠标点击。

```bash
export PYTHONPATH=src:stream_runtime
.venv/bin/python experiments/desktop.py efficientstream-mlx runs/new-es 0 1
.venv/bin/python experiments/desktop.py minicpm-o-4_5-mlx-4bit runs/new-mini 1 0
uv venv --python 3.12 .venv-duplex
uv pip install --python .venv-duplex/bin/python -r requirements-duplex.txt
.venv-duplex/bin/python experiments/desktop.py official runs/new-official 0 1
```
