# 独立桌面

2026-12-26。`start_app.sh → start_stream.sh → skydive_agent.stream_session` 的单窗口路径以前可向前台窗口投递按键与鼠标事件。普通 Mission Control 空间能分开窗口，通用粘贴板仍在同一登录会话共享。这里增加独立的 macOS 会话，保留原版基线和旧实验快照。桌面管理与选择主模型互相独立。

1. 用已核验的只读 macOS 基础磁盘派生私人工作副本。虚拟机单独拥有 WindowServer、鼠标键盘和通用粘贴板。不给虚拟机共享个人目录、主机粘贴板、USB、摄像头、声音、鼠标穿透或全局键盘捕获。禁止在个人桌面兜底。启动先验证设备与画面来源。
2. 工作区面板不激活其他 App。来宾的原始显示层始终处在壁纸下，不接收个人桌面鼠标。只采集新虚拟机自己的指定窗口，验证 PID、编号、尺寸、视频时钟。菜单栏可查看、隐藏、打断。隐藏后丢弃预览，主任务继续，禁止唤起面板。停止使旧任务失效，已经在投递中的一次操作可能完成。应用切换或移出必须先打断。关闭时明确提示是临时桌面。
3. 用户拖入 App 或点选应用时在来宾内打开已安装的对应实例。移出撤销对应用的操作权限。文稿与进程分开，支持显式拖入文稿副本、导出成果。已开的宿主进程、账户与未保存状态不能跨系统搬运。文件不能静默覆盖，模型无权要求传输文件或取得宿主权限。
4. 两个视频主模型沿用独立实验的输入方式。默认本地。远端只在明确选择时打开并标明去向。模型看不到控制面板、宿主画面或管理协议。零录屏，零宿主输入。独立验证包括真实来宾指针与粘贴板、遮挡和隐藏下的新视频、跨任务指令撤销、拖放授权和文件完整性。

相关说明见 [Apple Spaces](https://support.apple.com/guide/mac-help/work-in-multiple-spaces-mh14112/mac)、[通用粘贴板](https://developer.apple.com/documentation/appkit/nspasteboard/general)、[独立窗口过滤](https://developer.apple.com/documentation/screencapturekit/sccontentfilter)。
