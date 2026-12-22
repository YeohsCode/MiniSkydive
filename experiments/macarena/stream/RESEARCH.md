# Skydive 的闭环、Token 和复刻边界

2026-12-22 核对官方说明、第三方协议和实际源代码。这里把对桌面动作的反馈闭环、客户端事件循环与模型服务端调度分开。计量对象也分别是会话秒、传输帧、模型输入和执行指令。

## 哪些结论站得住

| 结论 | 依据 | 不能推出什么 |
|---|---|---|
| 执行时仍然接收实时画面和语音，用户可改变方向 | [OpenAI 公开说明](https://openai.com/index/meet-skydive/) | 单个常驻模型、固定推理频率、每帧完整编码 |
| 客户端可以处理分批、增量和取消指令 | [Opendyv 协议](https://github.com/OttoOps/opendyv/blob/01ec2f840c4148483b661c953aa302754c079816/docs/protocol.md#L83-L108) 和 [jarvis-arc 观察](https://github.com/TKasperczyk/jarvis-arc/blob/aa401c3f7e03dc167535915535098af1165e81fa/skydive-research/README.md#L367-L379) | 多条必然来自一次推理，或模型必然使用推测执行 |
| 一个反馈闭环可以由采集、推理、执行多个异步工作单元驱动 | 执行后屏幕反过来影响决策。上游 MiniSkydive 的 runtime.py 第 1196–1276 行已有逐行解析和独立执行队列 | 凭外部时序确定 OpenAI 内部有几个循环 |
| 官方使用 Credits 时按秒计费，默认和最快每分钟分别为 50 和 500 | [官方价格表](https://help.openai.com/en/articles/12642688-chatgpt-rate-card-for-plus-pro-and-business) | 从价格、时长或音视频带宽推导 Token 数 |
| Terra 公开 API 支持图像输入，型号页未列原生音视频支持 | [Terra 型号页](https://developers.openai.com/api/docs/models/gpt-6.1-terra) | 私有 Skydive 推理端限制相同，或同一线程会自动获得实时视频能力 |

本机使用 ChatGPT 内置 codex-cli 0.179.0。用 app-server generate-json-schema 的默认与 --experimental 两套输出核对。turn/start 和 turn/steer 的 UserInput 可用图像，后者要求匹配活跃 turn。实验性 thread/realtime 有 appendAudio、appendText、appendSpeech，未找到 appendVideo 或逐帧视觉增量协议。离散追加一张图不能证明在持续解码期间吸收实时视频。按项目约束不以轮询发截图代替原生视频输入，不切换主模型。当前能实测的上限是跨轮复用上下文、流式输出和并发观察。

## 逐帧遥测追踪

1. [FrameTelemetry 与 FrameTokenTotals](https://github.com/OttoOps/opendyv/blob/01ec2f840c4148483b661c953aa302754c079816/crates/opendyv-protocol/src/events.rs#L164-L184) 的 frame_token_totals 可缺失。计数字段允许缺失及 null，反序列化后的零可能丢失缺测信息。没有说明增量、累计、缓存拆分和媒体类型。
2. [含 100 的样例](https://github.com/OttoOps/opendyv/blob/01ec2f840c4148483b661c953aa302754c079816/crates/opendyv-protocol/src/events.rs#L1023-L1029) 验证解析器。不能用作每帧 Token 数据。
3. [应用分发器](https://github.com/OttoOps/opendyv/blob/01ec2f840c4148483b661c953aa302754c079816/crates/opendyv-app/src/runner.rs#L6055) 没有汇总此事件。[问题 305](https://github.com/OttoOps/opendyv/issues/305) 也记录了仅记录事件类型的行为。[Windive PR 29](https://github.com/tic-top/windive/pull/29) 允许用缺少 metrics 的帧确认。帧确认本身无法计量推理。
4. 未找到可复核的生产逐帧样本。要测每分钟消耗，需要带时间和单位说明的实际记录，分别统计静止、界面变化和执行期间的缺失率、重复帧和重置。确认计数语义前禁止直接求和。此次没有接入私人 Skydive 会话，没有采集主机屏幕或账号信息。

## 可迁移的做法

- [NanoSkydive](https://github.com/TianyuCodings/NanoSkydive/blob/2b945f06a3acd4b567d4beb5f7590cbd526807ac/nano.py#L96-L109) 按换行切分流，[运行中逐条处理](https://github.com/TianyuCodings/NanoSkydive/blob/2b945f06a3acd4b567d4beb5f7590cbd526807ac/nano.py#L362-L393)。上游同样已有该能力，E 仅放宽稳定编辑的动作数量，并限制连续派发。屏幕像素门槛无法证明输入焦点正确，不能泛化到敏感操作。
- [Open-Skydive 预热](https://github.com/lancelin111/open-skydive/blob/408c2edda2af1c897cdf46df2769512d479c841c/cloud/skydive_cloud/inference.py#L447-L478) 单独请求一个输出 Token。其[测时代码](https://github.com/lancelin111/open-skydive/blob/408c2edda2af1c897cdf46df2769512d479c841c/cloud/skydive_cloud/cli.py#L148-L175) 用合成图，先等预热完成，后启动触发计时。命中缓存的首动作时间不能当成突然出现的新目标到鼠标落点的延迟。D 只复用同题对话，不做提前发图或额外预热。
- 实验中 Terra 的 thread/tokenUsage/updated 以线程和 turn 匹配，取最后一次 last。inputTokens 包含已缓存前缀。未缓存输入按 inputTokens 减 cachedInputTokens 计算。reasoningOutputTokens 包含在输出中，不能二次相加。日志中的 Token 汇总仅适用于这条本地调用链。
