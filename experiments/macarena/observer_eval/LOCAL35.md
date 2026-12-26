# 本地 35B 与跨请求 KV 复用

2026-12-26，Apple M4 Pro，64 GB。**建议保留本地前缀缓存作为可选优化，继续用现有主模型做默认桌面控制。** 8 对不同画面的独立测量全部加速。第一轮真实桌面只跑完一对，双方都没完成。整题增益未验证。没有用相同图片重复命中、首字延迟或请求数量代替整题成功。

## 先看真实任务

按[预先固定的顺序与停止条件](revisions/GGUF.md)跑开发版 v7。保留 MiniSkydive 的快动作、慢反思、独立主模型验收和动作通道。每题独立来宾、单槽推理进程和内存会话。启用或关闭跨请求的 `cache_prompt`，两侧生成内部都使用 KV。所有模型首轮计算都计时，启动单列。下表单位为秒，首个流式内容从提交开始计，末尾未返回的请求仍计入总耗时。

| 任务 | 复用 | 服务启动 | 首个内容 | 提交到停止 | 请求 / 真实输入 | 结果 |
|---|---|---:|---:|---:|---:|---|
| TextEdit 两行排序并保存 | 关 | 2.51 | 7.10 | 240.01 | 16 / 14 | 到时。文件仍为原顺序 |
| 同题 | 开 | 3.38 | 7.89 | 196.21 | 36 / 29 | 到请求上限。原文后多出一段带开引号的文本 |
| Safari 打开 SQLite 的 SELECT 参考页 | 开 | 5.60 | 9.53 | 9.90 | 1 / 0 | 越出网址许可范围，派发前被拦截，整组停测 |

网页起点为 [SQLite 语句索引](https://www.sqlite.org/lang.html)。模型提议 `sqlite.org/lang/select.html`。保护器允许的主机为 `www.sqlite.org`，且[实际路径](https://www.sqlite.org/lang_select.html)为 `/lang_select.html`。没有发出该导航，其余 9 个单元未运行。没有放宽许可或重试。网页没有冷侧配对。准备阶段旧题 pilot 的一次成功替换用了 27.91 秒，属于预检。没有在这里重测 PPT，没有动用 H。

排序题首轮之后，关缓存有 14 个完整响应，中位 14.64 秒，另 1 个被截止。开缓存有 35 个完整响应，中位 4.20 秒，复用 185,080 / 236,201 个输入 token。两侧重复点击和动作顺序不同，截止原因也不同，不能把少用的 43.8 秒算成提速。两侧分别派发过 2 次、1 次只有开引号的 `type`。旧解析器以物理换行结束输入，遇到未闭合的引用仍会写入正文。日志只记录解析后的命令，无法追认生成的后半段。详见[逐次请求和原始日志摘要](results/gguf35.json)。

## 单独测量变更画面

用开发版共享系统提示、已有的内存票据图和未用于预检的随机数。先问第一张图的到站编号。第二张更换位置、内容和行序，把旧答案放到出站一栏。每个处理前强制重新计算父请求，第二轮消息、图片和参数完全相同，缓存开关除外。每种尺寸、历史条件各两对，先后顺序对调。核查 16 次父请求的答案和每对的请求摘要。网络传输只走本机私有 Unix socket。计时为发起第二轮 HTTP 请求到收到完整内容，图像合成和首轮计算另计。此项没有操作桌面。

| 条件 | 对数 | 关缓存中位秒 | 开缓存中位秒 | 正确数（关 / 开） |
|---|---:|---:|---:|---:|
| 全部 | 8 | 7.47 | 2.04 | 8 / 8 |
| 保持图文历史 | 4 | 9.14 | 2.02 | 4 / 4 |
| 删除旧图，留归档标记 | 4 | 5.92 | 2.09 | 4 / 4 |
| 640×384 | 4 | 5.20 | 1.02 | 4 / 4 |
| 1280×800 | 4 | 8.95 | 3.24 | 4 / 4 |

最后四行从两个角度拆分同一批数据。8 对各自节省时间的中位数为 4.50 秒。复用 24,312 / 29,736 个输入 token。历史图被归档后只命中 2,710 个前缀 token。新画面的成本仍在，桌面尺寸下开缓存也要约 3 秒。题型只有读取数字，无法代表操作规划或短暂弹窗识别。[原始配对](results/gguf-cache.jsonl)含种子、顺序、提示摘要、回答和耗时。

## 双工模型适合放在哪

[MiniCPM-o 5.5](https://github.com/OpenBMB/MiniCPM-o) 的[实时接口](https://platform.modelbest.cn/console/docs/api/o5_5)支持全双工、工具调用和外部事件。`mode=omni` 接收视听输入，工具调用要显式打开 `fc_duplex`。每秒一个输入单元，含固定分辨率的一张 JPEG 和一秒音频。短于采样间隔的焦点变化可能漏掉，这个频率也不能推出单次响应的具体延迟。没有向该服务发送本机屏幕或声音，未实测该模型，没有把本机的 4.5 当成 5.5。

优先分开测两件事。双工前台处理用户改口、打断与进度，[官方桌面项目](https://github.com/OpenBMB/CPM-o-Desktop)也将耗时任务交给后台。若改用双工作为唯一主模型，要另设整题组，保留本地的窗口、权限、意图版本检查和操作后的实帧核验。主模型仍负责决定和验收。不要把 0.8B 的观察和精确点击混为一项。用相同任务和初始状态比较完成率、误操作、完成时间，并单列说出打断到最后一次旧动作的时间。双工交互更自然和任务更快需要各自的证据。

## 复核与复现

本组使用 llama.cpp 12359 `b1b770d90`、[Qwen3.6-35B-A3B GGUF](https://huggingface.co/lmstudio-community/Qwen3.6-35B-A3B-GGUF/tree/main)、16,384 上下文、贪心、关闭思考、禁用额外 RAM 缓存。`--cache-ram 0` 保留当前槽的前缀复用。[服务的 cache_prompt 说明](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)也提示复算和复用可能产生不同输出。权重 SHA-256 见下表。

| 文件 | 摘要 |
|---|---|
| Qwen3.6-35B-A3B-Q4_K_M.gguf | `4ac6a06bce551257267f49ad2226f8671a22519ccc1a4dde9d5b433d1f2a410d` |
| mmproj-Qwen3.6-35B-A3B-BF16.gguf | `e5c205cec2fd28f66c3895e4040021ab994b860323c3db8531640305ff49b322` |

在仓库根目录核查已入库的数据。若使用自备同版离线权重，设置 `VISION_GGUF_HOME` 后可重跑独立探针。模型和桌面日志均不随仓库分发。

```sh
d=experiments/macarena/observer_eval
python3 "$d/gguf_report.py" --probe "$d/results/gguf-cache.jsonl"
export PYTHONPATH="$PWD/src:$PWD/experiments:$PWD/experiments/macarena:$PWD/experiments/paired:$PWD/stream_runtime:$PWD/$d"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 NO_PROXY=localhost,127.0.0.1
.local/pairenv/bin/python "$d/gguf_cache_probe.py" --model-dir "$VISION_GGUF_HOME"
```

桌面系列已按协议结束。有原始日志时用 `python3 "$d/gguf_report.py" moe35` 检查全组，脚本拒绝漏记、改变顺序和停止后多跑。来宾评测的入口为 `gguf_eval.py`，需要[原评测环境](README.md)和匹配[冻结清单](revisions/gguf.sha256)的工作树。`run.sh` 以原版为首选路径，这组需要以上开发版路径。
