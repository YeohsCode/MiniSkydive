> **macOS 本地 0.8B 实验分支** · [安装与启动](STREAM.md) · [实测结果](experiments/RESULTS.md)。本分支请从源码构建。下方安装包和安装步骤属于上游原版。

<div align="center">
  <a href="https://miniskydive.github.io"><img src="assets/banner.png" width="100%" alt="MiniSkydive — 对 OpenAI Skydive 的开源探索" /></a>
  <p><strong>You Speak, I Act</strong> — 开源的 Skydive 风格桌面 Agent</p>
  <p><strong>macOS · Windows · Linux · Android Phone · MCP/Skill</strong></p>
  <p>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg"><img src="https://img.shields.io/badge/macOS-14%2B%20(.dmg)-0ea5e9?style=flat-square&logo=apple&logoColor=white" alt="macOS App (.dmg)" /></a>
    <a href="docs/windows.zh-CN.md"><img src="https://img.shields.io/badge/Windows-10%2F11%20x64%20(.exe)-0078d4?style=flat-square&logo=windows11&logoColor=white" alt="Windows App (.exe)" /></a>
    <a href="docs/linux.zh-CN.md"><img src="https://img.shields.io/badge/Linux-x86__64%20(.run)-f59e0b?style=flat-square&logo=linux&logoColor=white" alt="Linux App (.run)" /></a>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk"><img src="https://img.shields.io/badge/Phone-Android%20(.apk%20%2F%20ADB)-65a30d?style=flat-square&logo=android&logoColor=white" alt="Android Phone" /></a>
    <br />
    <a href="plugin/skydive-computer-use"><img src="https://img.shields.io/badge/Plugin%20%26%20Skill-MCP%20%2F%20SKILL.md-7c3aed?style=flat-square" alt="MCP Plugin & Skill" /></a>
    <a href="#开放模型配置url--model--token"><img src="https://img.shields.io/badge/API-HTTP%20VLM%20%C2%B7%20OpenAI%20Realtime%20%C2%B7%20Gemini%20Live-334155?style=flat-square" alt="HTTP VLM & Realtime API" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-475569?style=flat-square" alt="Apache-2.0 License" /></a>
    <a href="#交流群"><img src="https://img.shields.io/badge/WeChat-%E4%BA%A4%E6%B5%81%E7%BE%A4-07c160?style=flat-square&logo=wechat&logoColor=white" alt="加入 MiniSkydive 微信交流群" /></a>
  </p>

  <p>
    <a href="README.md">English</a> &nbsp;|&nbsp; <strong>简体中文</strong>
  </p>
</div>

<p align="center">
  [<a href="https://miniskydive.github.io">🌐 项目主页</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/d3icdHYXgNI">📽️ 演示视频（中文）</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/8TUHeB0NAtU">📽️ Demo Video (English)</a>]
</p>
<p align="center">
  
https://github.com/user-attachments/assets/1f8a1316-9ca6-4552-9b19-08eb231611d2

</p>

<p align="center">
  <b>🔊 请开启声音，以享受完整体验!</b>
</p>

<br />

<p align="center">
  <img src="assets/framework.zh-CN.svg" alt="MiniSkydive 核心能力" width="100%" />
</p>

<br />

## 方法架构

<p align="center">
  <img src="assets/method.zh-CN.svg" alt="MiniSkydive 方法架构图" width="100%" />
</p>

- **实时流式交互（话未说完先动手）**：持续监听语音与屏幕变化——话没说完即可提前开始动作，屏幕出现新状态自动触发响应，随时开口就能打断。
- **快执行 + 慢思考**：快模式跳过思维链，直接执行桌面操作与实时回复；慢思考模式负责检查任务是否真正完成、回溯历史画面与调用命令行工具，且思考期间后台持续记录屏幕变化，不漏掉动态画面。
- **Computer Memory（跨软件长程记忆）**：**记忆的边界，在于电脑的边界**——打破软件壁垒，电脑上访问过的网页、本地文件、文档、聊天、终端与 IDE 内容都能按时间段随时回溯。

<br />

## 开放模型配置（URL / Model / Token）

全面兼容**任意 OpenAI 格式 HTTP 视觉大模型**、**OpenAI Realtime 双向 WebSocket 接口**与 **Google Gemini Live 原生实时音视频流接口**，并提供可开关的**虚拟 AI 鼠标光标（`↖ AI` 平滑滑行指示器）**：

| 配置方式 | 使用方法 |
| :--- | :--- |
| **桌面端 App 界面（`macOS` / `Windows` / `Linux`）** | 点击悬浮栏右侧 **`⚙`**（或 macOS **Settings → API &amp; Model**）→ 选择 **HTTP VLM**、**OpenAI Realtime** 或 **Gemini Live**，按需开关 **Virtual AI Cursor**，填写 **URL**、**Model** 与 **API Token** → **Save &amp; Apply**（免重启实时热切） |
| **本地 `.env.local`** | `cp .env.example .env.local` 并配置 `SKYDIVE_API_BASE_URL`、`SKYDIVE_MODEL`、`SKYDIVE_API_TOKEN`（已被 Git 忽略） |
| **项目 [`config.toml`](config.toml)** | 直接编辑 `[llm]` 与 `[agent]` 中的 `dialect`（`deepseek` / `openai_realtime` / `gemini_live`）、`base_url`、`model`、`virtual_cursor` |
| **运行时 HTTP 接口** | 无需重启，通过 `GET` / `POST http://127.0.0.1:8790/v1/config` 动态热切换 |

```bash
# 示例 1：常规 HTTP 视觉推理模型（/v1/chat/completions）+ 虚拟 AI 鼠标
curl -X POST http://127.0.0.1:8790/v1/config \
  -H "Content-Type: application/json" \
  -d '{
    "dialect": "deepseek",
    "url": "https://api.example.com/v1",
    "model": "your-vision-model",
    "token": "sk-your-vision-llm-api-key",
    "virtual_cursor": true,
    "asr": { "mode": "local" }
  }'

# 示例 2：全双工 OpenAI Realtime 接口（或将 dialect 设为 "gemini_live" 切换 Gemini Live）
curl -X POST http://127.0.0.1:8790/v1/config \
  -H "Content-Type: application/json" \
  -d '{
    "dialect": "openai_realtime",
    "url": "wss://api.openai.com/v1/realtime",
    "model": "gpt-4o-realtime-preview",
    "token": "sk-your-openai-api-key",
    "virtual_cursor": true
  }'
```

> **模型与协议说明：**
> - **HTTP 视觉推理大模型（`dialect: "deepseek"`）**：兼容任意支持图像输入（`image_url`）的 OpenAI `/v1/chat/completions` 多模态接口。
> - **全双工 Realtime 流式接口（`openai_realtime` / `gemini_live`）**：原生支持 **OpenAI Realtime API**（`/v1/realtime`）与 **Google Gemini Live API**（`BidiGenerateContent`，如 `gemini-2.0-flash-live-001`，内置 `contextWindowCompression` 与 `sessionResumption` 长会话续接），自动适配 Windows 系统代理（Clash / v2rayN）。
> - **语音识别模型（ASR）**：默认内置本地 `SenseVoice-Small int8` 流式语音模型（零 API Key 开箱即用），也支持随时切换 **Remote API**（使用原生 Realtime 语音流模式时音频直连实时大模型，无需额外 ASR）。

<br />

## 快速开始

<div align="center">
<table>
  <tr>
    <td align="center" width="20%">
      <img src="assets/platforms/macos.svg" width="38" height="38" alt="macOS" /><br />
      <strong>macOS</strong><br />
      <sub>✓ 已发布</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg">Apple 芯片 (.dmg)</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/windows.svg" width="38" height="38" alt="Windows" /><br />
      <strong>Windows</strong><br />
      <sub>✓ 已发布</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe">Windows 10/11 (.exe)</a> · <a href="docs/windows.zh-CN.md">指南</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/linux.svg" width="38" height="38" alt="Linux" /><br />
      <strong>Linux</strong><br />
      <sub>✓ 已发布</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run">Linux x86_64 (.run)</a> · <a href="docs/linux.zh-CN.md">指南</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/android.svg" width="38" height="38" alt="Phone" /><br />
      <strong>Phone</strong><br />
      <sub>✓ 手机安装包与 ADB</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk">Android (.apk)</a> · <a href="docs/phone.zh-CN.md">指南</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/plugin.svg" width="38" height="38" alt="Skill & Plugin" /><br />
      <strong>Skill / Plugin</strong><br />
      <sub>✓ MCP 与通用 Skill</sub><br />
      <a href="plugin/skydive-computer-use">MCP 插件</a> · <a href="plugin/skydive-computer-use/skills/skydive-computer-use/SKILL.md">SKILL.md</a>
    </td>
  </tr>
</table>
</div>

**方式一 · 直接下载桌面端安装包（macOS `.dmg` / Windows `.exe` / Linux `.run`）**

- **macOS 14+（Apple Silicon）**：下载 [**`MiniSkydive-macOS-arm64.dmg`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg)，将 `MiniSkydive.app` 拖入 **应用程序（Applications）** 打开，在 **Settings → API &amp; Model** 中配置模型即可（语音识别默认内置本地 `SenseVoice-Small int8`）。
- **Windows 10/11 (x64)**：下载 [**`MiniSkydive-Windows-x64-Setup.exe`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe)（或免安装绿色包 [`.zip`](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64.zip)）双击安装启动，点击底部悬浮栏 **`⚙`** 即可一键切换 **HTTP VLM / OpenAI Realtime / Gemini Live**、填入 API Key 并开关**虚拟 AI 鼠标**（详见 [Windows 指南](docs/windows.zh-CN.md)）。
- **Linux (x86_64)**：下载 [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run)（或便携包 [`.tar.gz`](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.tar.gz)），执行 `chmod +x MiniSkydive-Linux-x86_64.run && ./MiniSkydive-Linux-x86_64.run` 即可一键安装（详见 [Linux 指南](docs/linux.zh-CN.md)）。

**方式二 · 从源码编译运行**

**环境要求：** macOS 14+（推荐 Apple Silicon）、Xcode Command Line Tools（`xcode-select --install`）、Python 3.11+（或 `uv`），以及任意**支持视觉输入**的 OpenAI 兼容大模型 API。

```bash
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive

# 1. 一键安装依赖并编译原生 macOS 应用
./install.sh

# 2. 配置 API Base URL、Model 与 Token（也可启动后直接在 App 界面填写）
cp .env.example .env.local

# 3. 启动 MiniSkydive
./start_app.sh
```

> 首次启动请在 **系统设置 → 隐私与安全性** 中授予 `MiniSkydive` 的 **麦克风**、**辅助功能** 和 **屏幕录制** 权限。（通过 `.dmg` 安装请先拖入 **应用程序**；如首次打开遇到 macOS 未公证安全提示，前往 **系统设置 → 隐私与安全性** 底部点击 **「仍要打开」**，或终端执行 `xattr -cr /Applications/MiniSkydive.app` 即可。）

<br />

## 快捷键与常用命令

| 快捷键 | 功能 | 命令 | 说明 |
| :--- | :--- | :--- | :--- |
| `Esc` | 清除屏幕标注并退出绘画模式，或中止当前任务 | `./start_app.sh` | 启动桌面助手与本地服务 |
| `Esc × 2` | 暂停 7×24 监听 | `./start_app.sh doctor` | 检查接口连通性与系统权限 |
| `⌃Space` | 静音 / 恢复麦克风 | `./start_app.sh stop` | 停止应用与本地服务 |
| `⌥Space` | 显示 / 隐藏控制面板 | `.venv/bin/pytest -v` | 运行测试套件 |
| `⌥D` | 开启 / 退出屏幕绘画模式 | `./app/scripts/bundle.sh` | 重新构建 macOS 应用 |

点击悬浮栏上的画笔图标（或按 `⌥D`），即可开启 Metal 屏幕绘画、切换画笔与荧光笔、更改颜色、清除墨迹，或按需开启将回复同步到底部字幕条。显式 `caption` 指令始终通过底部字幕条呈现（macOS 26 使用液态玻璃效果，macOS 14–15 使用模糊背景），默认保留原有悬浮栏回复卡片交互。

试试说「在屏幕上圈出这个按钮」来标注屏幕，或者说「在 Freeform 里画一个圆」来操作画板。说「清除画笔」即可清除屏幕标注。

<br />

## 交流群

微信扫描群二维码即可加入 MiniSkydive 交流群（2026 年 12 月 25 日前有效）。如果无法进群，请添加「MiniSkydive群助手」为好友，小助手会拉你进群。

<p>
  <a href="assets/wechat-group.jpg"><img src="assets/wechat-group.jpg" width="320" alt="MiniSkydive 交流群微信二维码" /></a>
  <a href="assets/wechat-assistant.png"><img src="assets/wechat-assistant.png" width="320" alt="MiniSkydive 群助手微信二维码" /></a>
</p>

<br />

## 致谢

衷心感谢 **SkyDive** 在 macOS 桌面操控、原生悬浮交互设计与桌面智能体架构方面提供的优秀工作与启发。

## 开源协议

本项目基于 [Apache-2.0 License](LICENSE) 开源。
