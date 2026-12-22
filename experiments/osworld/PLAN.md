# OSWorld 2.1 本地流式组

仅使用相邻 helljumper 的 benchmarks/osworld/streaming.json 和 host.py，沿用其官方固定任务、Ubuntu 只读底盘、独立写层、站点生产构建、reset、step、evaluate、动作白名单、4 FPS QEMU 显示流与 1.5 秒时效检查。每题先 A 后 B，各一次有效运行，环境或传输错误单列。首题 052 沿用 Helljumper 的 16 次主模型请求上限，其他题同预算，外层 900 秒、200 动作。依次核验 052、068、101、033、047、048。缺依赖明确标记，不补自制题。任务按原指令和官方 evaluator 判定。052 要到 Le Meurice 的 Deluxe Suite 预订页，不输入个人资料。068 跳跃达到 100，101 观察花瓶填工作簿，033 采集演示，047 和 048 正常通关。

两组从干净的 19013b5915ab38c379f2b08d48a160fa17e654bd 加载 SkyDiveRuntime.submit_text，原版快慢模型、视觉消息、解析、反思与历史。统一使用 paired/terra.py 的 gpt-6.1-terra 低推理适配器。Python 公开 frame_provider 和 CallbackExecutor 连接 Ubuntu。原生 MacOSExecutor 不能对 Linux 来宾派发，明确标为上游运行时加 OSWorld 适配，不能视为原生桌面端到端原版。只允许来宾桌面可见操作。禁用 shell、备用后端、录屏、跨任务记忆和宿主机输入。上游 JPEG 历史临时放内存卷。A 无观察，B 唯一增加 EfficientStream 0.8B 4-bit 对同一连续流的状态提示与变化信号。只在模型确认刷新且快动作请求期间出现明显画面变化时拦截未执行的输入，交回原版重判。无定位、等待读数或评分职责。

保留任务与环境摘要、主模型图像数和时序、观察器来源、拦截、真实动作与后续画面变化摘要。主指标为预算内提交、官方满分且可见终态复核通过的比例和共同成功题的整题时间。另列首次实际操作、误操作、假完成、打断效果和冷启动。没有配对证据不推断增益。已调试题作为回归。
