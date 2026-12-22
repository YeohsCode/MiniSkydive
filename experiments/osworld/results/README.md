## 证据格式

各题保留从原始 run.json、actions.jsonl 和 events.jsonl 复核出的指标、终态盲读、主机比较结果及原文件哈希。完整原始文件保留在本机 runs/osworld 中，未复制题库、素材、画面、站点状态或录屏。

- host_seconds 是 host 计时，包含代理握手和观察器加载。runtime_seconds 是提交到上游返回或预算中断的时间。guest_step_seconds 是实际 env.step 调用累积用时，已包含在前两项里。
- first_guest_input_seconds 记录首次实际派发的时间，不能推断首次有效响应。actions 统计派发给来宾的请求，不包括 WAIT 和 DONE。ack_with_change 是第一次带回执的后续帧已发生变化的次数，无法单独证明因果。
- host_target_changed 是 OSWorld 自带保护层拒绝的次数。interrupts 只统计 0.8B 触发并实际阻止的输入。B 的本地状态文字和打断是两个通道。
- timeout 是该版 host 对非 DONE 终止的统一标记。host 的 decision_limit 同时涵盖预算用尽和运行时提前暂停，具体原因看 metrics.status 和 model_calls。无满分且按时提交的共同成功样本时，不计算成功任务提速。
