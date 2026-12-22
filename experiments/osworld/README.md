# 在本地 OSWorld 2.1 运行 MiniSkydive

按[五题分批方案](BATCHES.md)执行，保留原[实验协议](PLAN.md)的模型、职责和预算。见[实测与限制](RESULTS.md)。需要已配置的相邻 helljumper 项目、该项目的 .local/all 和 .local/osworld，以及 [paired 的 Python 环境、内存卷、模型和干净上游工作树](../paired/README.md)。在 MiniSkydive 仓库根目录执行。宿主机需启动 OrbStack，使用本地 Docker socket。每次启动都校验底盘并创建独立来宾系统，单次初始化在 Apple Silicon 软件模拟下可能耗时数分钟。脚本不向 Mac 桌面派发输入。

```bash
shasum -a 256 -c experiments/osworld/protocol.sha256
.local/pairenv/bin/python experiments/osworld/preflight.py
experiments/osworld/run.sh A 052 trial1
.local/pairenv/bin/python experiments/osworld/audit.py runs/osworld/A-052-trial1
```

核对 A 的真实派发、终态读图、任务摘要和评分后再启动同题 B。第三个参数是新的字母数字标记，已有目录拒绝覆盖。正式可比性还需检查初态内容和干扰，审计脚本不代替画面核验。

```bash
experiments/osworld/run.sh B 052 trial1
.local/pairenv/bin/python experiments/osworld/audit.py runs/osworld/{A,B}-052-trial1
python3 ../helljumper/benchmarks/osworld/compare.py runs/osworld/{A,B}-052-trial1/score/run.json --task 052
```

- launch.py 启动本地站点生产构建与原有 host.py，原始指令只来自 host 的 begin 消息。素材和 evaluator 只在 host 端使用。033 的 setup 要联网安装包并克隆 LIBERO。047、048 需要固定版本的授权 ZIP。
- bridge.py 用同一条来宾显示流提供原版的 1280×720 JPEG 和 B 的连续视频。原版快动作按像素输出，转换至 host 的 0–1000 坐标。按键转为 Linux，滚动只保留上下方向，不支持的动作明确报错。主机根据最新帧再次检查目标并调用 env.step，收到带回执的后续帧才把控制交回上游。回执后像素变化仅用于审计。任务完成由上游反思，显式提交 DONE 后还要核对 evaluator 和后续画面。
- B 保留 paired 的异步文字提示。快动作请求开始时记住视频帧，之后仅当 0.8B 报告页面刷新且当前视频相对该帧至少 2% 的灰度像素差超过 24 时，撤销该请求尚未派发的输入。已派发的事件无法撤回。不会取消正在生成的 Terra 请求，也不额外等待观察器。
- 运行日志在 runs/osworld 下。score/run.json 保留上游分数、时间、环境与代码摘要，score/题号/actions.jsonl 记录真实输入。events.jsonl 包含模型输出和画面摘要，勿公开可能受限的题目内容。未启用录屏。主机计时包含 ready 握手和 B 冷启动，运行时计时排除初始化和事后复核。复核使用独立 Terra 会话，缺少独立人工判定。

也可用 `experiments/osworld/pair.sh 068 trial2` 顺序运行同一题，A 生成正式分数且日志通过一致性检查后才启动 B。两次评测均保留原有评测器的结果和额外的终态读图。主模型的 16 次上限包含快速动作和慢速反思。复核调用不回传给主模型，不计入上限。动作协议检查可在根目录运行以下命令。

```bash
UPSTREAM="$PWD/../MiniSkydive-upstream" \
PYTHONPATH="$PWD/../MiniSkydive-upstream/src:$PWD/stream_runtime:$PWD/experiments/paired" \
.local/pairenv/bin/python experiments/osworld/check_protocol.py
```

[空格键兼容性与首次环境失败](SPACE.md) · [归档字段](results/README.md)。完成配对后，在根目录运行 `.local/pairenv/bin/python experiments/osworld/archive.py 052 trial1`，会重新执行审计及 Helljumper 的比较工具并导出结果。


## 五题一批

首批固定 052、101、068、048、047。第二批固定 044、045、049、080、088，来自同一版 all.json，另核验离线清单。只运行点名的单题。新题由 heldout.py 在独立主机进程中接入 Helljumper host.run，仅替换分组选择和资源清单校验函数。正式采集前检查首批结果与优化方案的校验清单。保留原有 Ubuntu 环境、截图流和评分器。

授权用户需按 Helljumper 的 source.json 准备固定版本的任务脚本及素材，放在相同的上游目录和缓存，文件不随本项目分发。以下命令只检查第二批依赖，不启动虚拟机或运行任务。

```bash
uv pip install --python ../helljumper/.local/all/bin/python --target .local/osworld-extra --no-deps --only-binary :all: -r experiments/osworld/extra-requirements.txt
experiments/osworld/check-heldout.sh
```
