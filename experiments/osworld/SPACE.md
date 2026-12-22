# 空格键兼容性 · 2026-12-22

068 首轮 A 的第 5 个请求产生 press SPACE。Helljumper host.action 接受 PRESS space，返回键名 space。固定版 OSWorld 的 PythonController.execute_action 在发送事件前抛出 Key must be one of，官方动作表只有字面空格。未执行该按键，未评分。证据保留在 runs/osworld/A-068-first 的 host.log、events.jsonl 和 score/068/failure.json。

对照 host 的 KEYS、MODIFIERS 和运行时 desktop_env/actions.py，差集只有 space。已在两组共用的协议转换中把无修饰的空格转换为 TYPE 加分隔符和一个空格，host 解析为单字符 TYPING，来宾走原有 pyautogui.typewrite。带修饰键的空格明确返回不支持。沿用原有题目、步数、时间、主模型和评分器。未改变 052 已执行的任何键。此修正早于 101 首次推理和 068 有效 A 组。068 按回归题报告。
