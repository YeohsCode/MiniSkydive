> **macOS EfficientStream experiment** · [Setup and usage](STREAM.md) · [Measurements](experiments/RESULTS.md). Build this branch from source. The upstream downloads and setup below describe the original release.

<div align="center">
  <a href="https://miniskydive.github.io"><img src="assets/banner.png" width="100%" alt="MiniSkydive — An Open-Source Exploration of OpenAI's Skydive" /></a>
  <p><strong>You Speak, I Act</strong> — An open-source Skydive style desktop agent</p>
  <p><strong>macOS · Windows · Linux · Android Phone · MCP/Skill</strong></p>
  <p>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg"><img src="https://img.shields.io/badge/macOS-14%2B%20(.dmg)-0ea5e9?style=flat-square&logo=apple&logoColor=white" alt="macOS App (.dmg)" /></a>
    <a href="docs/windows.md"><img src="https://img.shields.io/badge/Windows-10%2F11%20x64%20(.exe)-0078d4?style=flat-square&logo=windows11&logoColor=white" alt="Windows App (.exe)" /></a>
    <a href="docs/linux.md"><img src="https://img.shields.io/badge/Linux-x86__64%20(.run)-f59e0b?style=flat-square&logo=linux&logoColor=white" alt="Linux App (.run)" /></a>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk"><img src="https://img.shields.io/badge/Phone-Android%20(.apk%20%2F%20ADB)-65a30d?style=flat-square&logo=android&logoColor=white" alt="Android Phone" /></a>
    <br />
    <a href="plugin/skydive-computer-use"><img src="https://img.shields.io/badge/Plugin%20%26%20Skill-MCP%20%2F%20SKILL.md-7c3aed?style=flat-square" alt="MCP Plugin & Skill" /></a>
    <a href="#open-api-configuration-url-model--token"><img src="https://img.shields.io/badge/API-HTTP%20VLM%20%C2%B7%20OpenAI%20Realtime%20%C2%B7%20Gemini%20Live-334155?style=flat-square" alt="HTTP VLM & Realtime API" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-475569?style=flat-square" alt="Apache-2.0 License" /></a>
    <a href="#community"><img src="https://img.shields.io/badge/WeChat-Group-07c160?style=flat-square&logo=wechat&logoColor=white" alt="Join the MiniSkydive WeChat group" /></a>
  </p>

  <p>
    <strong>English</strong> &nbsp;|&nbsp; <a href="README.zh-CN.md">简体中文</a>
  </p>
</div>

<p align="center">
  [<a href="https://miniskydive.github.io">🌐 Project Homepage</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/8TUHeB0NAtU">📽️ Demo Video (English)</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/d3icdHYXgNI">📽️ 演示视频（中文）</a>]
</p>
<p align="center">
  
https://github.com/user-attachments/assets/1f8a1316-9ca6-4552-9b19-08eb231611d2

</p>

<p align="center">
  <b>🔊 Sound ON for the full experience!</b>
</p>

<br />

<p align="center">
  <img src="assets/framework.svg" alt="MiniSkydive Core Capabilities" width="100%" />
</p>

<br />

## Method

<p align="center">
  <img src="assets/method.svg" alt="MiniSkydive Method Overview" width="100%" />
</p>

- **Real-Time Streaming (Act Before You Finish)**: Listens to your voice and watches screen changes continuously — starting actions before you finish speaking, reacting automatically when the screen updates, and stopping immediately whenever you interrupt.
- **Fast Action &amp; Deep Planning**: Fast mode executes GUI actions and voice replies immediately without thinking delay; planning mode checks whether the task actually succeeded, recalls past screens, and runs shell tools while new frames keep recording in the background.
- **Computer Memory**: *The boundary of memory is the boundary of your computer* — breaking app silos so anything accessible on your Mac (browsers, local files, docs, chats, terminals, and IDEs) can be remembered and recalled by time range.

<br />

## Open API Configuration (URL, Model &amp; Token)

Bring **any OpenAI-compatible HTTP Vision LLM**, **OpenAI Realtime WebSocket API**, or **Google Gemini Live WebSocket API**, plus toggleable **Virtual AI Cursor** (`↖ AI` pointer glide indicator). Configure your **Protocol Mode**, **URL**, **Model**, and **API Token** in whichever way fits your workflow:

| Method | How to Configure |
| :--- | :--- |
| **Desktop App UI (`macOS` / `Windows` / `Linux`)** | Click **`⚙`** on the Floating Bar (or **Settings → API &amp; Model** on macOS) → select **HTTP VLM**, **OpenAI Realtime**, or **Gemini Live**, toggle **Virtual AI Cursor**, enter **URL**, **Model**, and **API Token** → **Save &amp; Apply** (hot-switches live without restart) |
| **Local `.env.local`** | `cp .env.example .env.local` and set `SKYDIVE_API_BASE_URL`, `SKYDIVE_MODEL`, `SKYDIVE_API_TOKEN` *(git-ignored)* |
| **Project [`config.toml`](config.toml)** | Edit `dialect` (`deepseek` / `openai_realtime` / `gemini_live`), `base_url`, `model`, and `virtual_cursor` under `[llm]` and `[agent]` |
| **Runtime HTTP API** | Live-switch without restarting via `GET` / `POST http://127.0.0.1:8790/v1/config` |

```bash
# Example 1: HTTP Vision LLM (/v1/chat/completions) + Virtual AI Cursor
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

# Example 2: Full-duplex OpenAI Realtime API (or dialect="gemini_live" for Gemini Live)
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

> **Model &amp; Protocol Support:**
> - **HTTP Vision Reasoning LLM (`dialect: "deepseek"`)**: Supports any OpenAI-compatible `/v1/chat/completions` vision model (`image_url`).
> - **Realtime Full-Duplex Streaming (`openai_realtime` / `gemini_live`)**: Native bidirectional WebSocket streaming for **OpenAI Realtime API** (`/v1/realtime`) and **Google Gemini Live API** (`BidiGenerateContent`, e.g. `gemini-2.0-flash-live-001`, with automatic `contextWindowCompression` and `sessionResumption`), compatible out of the box with Windows System Proxy (Clash / v2rayN).
> - **Speech Recognition (ASR)**: Ships with **built-in on-device streaming ASR (`SenseVoice-Small int8`)** enabled by default (~20 ms partial latency, zero ASR API key required), or switch to **Remote API** anytime (and bypassed automatically when using native Realtime voice streaming).

<br />

## Quick Start

<div align="center">
<table>
  <tr>
    <td align="center" width="20%">
      <img src="assets/platforms/macos.svg" width="38" height="38" alt="macOS" /><br />
      <strong>macOS</strong><br />
      <sub>✓ Available</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg">Apple Silicon (.dmg)</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/windows.svg" width="38" height="38" alt="Windows" /><br />
      <strong>Windows</strong><br />
      <sub>✓ Available</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe">Windows 10/11 (.exe)</a> · <a href="docs/windows.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/linux.svg" width="38" height="38" alt="Linux" /><br />
      <strong>Linux</strong><br />
      <sub>✓ Available</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run">Linux x86_64 (.run)</a> · <a href="docs/linux.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/android.svg" width="38" height="38" alt="Phone" /><br />
      <strong>Phone</strong><br />
      <sub>✓ Android App &amp; ADB</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk">Android (.apk)</a> · <a href="docs/phone.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/plugin.svg" width="38" height="38" alt="Skill & Plugin" /><br />
      <strong>Skill / Plugin</strong><br />
      <sub>✓ MCP &amp; Universal Skill</sub><br />
      <a href="plugin/skydive-computer-use">MCP Server</a> · <a href="plugin/skydive-computer-use/skills/skydive-computer-use/SKILL.md">SKILL.md</a>
    </td>
  </tr>
</table>
</div>

**Option 1 · Native App Installers (macOS `.dmg`, Windows `.exe`, Linux `.run`)**

- **macOS 14+ (Apple Silicon)**: Download [**`MiniSkydive-macOS-arm64.dmg`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg), drag `MiniSkydive.app` into **Applications**, launch it, and configure your model in **Settings → API &amp; Model** (local `SenseVoice-Small int8` ASR runs out of the box).
- **Windows 10/11 (x64)**: Download [**`MiniSkydive-Windows-x64-Setup.exe`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe) (or portable [`.zip`](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64.zip)), double-click to install &amp; launch, then click **`⚙`** on the Floating Bar to pick **HTTP VLM / OpenAI Realtime / Gemini Live**, enter your API Key, and toggle **Virtual AI Cursor** (see [Windows Guide](docs/windows.md)).
- **Linux (x86_64)**: Download [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run) (or portable [`.tar.gz`](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.tar.gz)) and run `chmod +x MiniSkydive-Linux-x86_64.run && ./MiniSkydive-Linux-x86_64.run` (see [Linux Guide](docs/linux.md)).

**Option 2 · Build &amp; Run from Source**

**Requirements:** macOS 14+ (Apple Silicon recommended), Xcode Command Line Tools (`xcode-select --install`), Python 3.11+ (or `uv`), and any OpenAI-compatible **vision-capable** LLM API.

```bash
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive

# 1. Install dependencies & build the native macOS app
./install.sh

# 2. Configure your API Base URL, Model & Token (or enter them directly in the App UI)
cp .env.example .env.local

# 3. Launch MiniSkydive
./start_app.sh
```

> On first launch, grant `MiniSkydive` **Microphone**, **Accessibility**, and **Screen Recording** permissions in *System Settings → Privacy &amp; Security*. (For ad-hoc signed `.dmg` builds, drag `MiniSkydive.app` to **Applications** first; if macOS Gatekeeper blocks first launch, click **Open Anyway** in *System Settings → Privacy &amp; Security* or run `xattr -cr /Applications/MiniSkydive.app`.)

<br />

## Shortcuts &amp; Commands

| Shortcut | Action | Command | Purpose |
| :--- | :--- | :--- | :--- |
| `Esc` | Clear screen ink and exit Draw mode, or stop the current task | `./start_app.sh` | Launch agent &amp; menu bar app |
| `Esc × 2` | Pause 7×24 listening | `./start_app.sh doctor` | Check endpoints &amp; permissions |
| `⌃Space` | Mute / unmute mic | `./start_app.sh stop` | Stop app &amp; local runtime |
| `⌥Space` | Toggle control panel | `.venv/bin/pytest -v` | Run test suite |
| `⌥D` | Toggle drawing on screen | `./app/scripts/bundle.sh` | Rebuild the macOS app |

Click the paintbrush on the floating bar (or press `⌥D`) to draw on screen with a Metal pen or marker, change colors, clear ink, or optionally route replies to the bottom caption bar. Explicit `caption` overlays always display in the bottom bar (Liquid Glass on macOS 26, blurred backdrop on macOS 14–15), while standard voice/reply cards keep the default floating bar UX.

Try “Circle this button on screen” for a temporary overlay, or “Draw a circle in Freeform” to draw inside the app. Say “clear ink” to remove the overlay.

<br />

## Community

Scan the group QR code with WeChat to join the MiniSkydive Discussion Group (valid until December 25, 2026). If that doesn't work, add **MiniSkydive群助手** (group assistant) as a friend, and it will invite you in.

<p>
  <a href="assets/wechat-group.jpg"><img src="assets/wechat-group.jpg" width="320" alt="WeChat QR code for the MiniSkydive Discussion Group" /></a>
  <a href="assets/wechat-assistant.png"><img src="assets/wechat-assistant.png" width="320" alt="WeChat QR code for the MiniSkydive group assistant" /></a>
</p>

<br />

## Acknowledgments

We gratefully acknowledge **SkyDive** for its pioneering work and inspiration in macOS computer-use interaction, native overlay design, and desktop agent architecture.

## License

This project is released under the [Apache-2.0 License](LICENSE).
