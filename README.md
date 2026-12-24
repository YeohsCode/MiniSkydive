# MiniSkydive

A real-time, full-duplex macOS desktop agent (Apple Silicon first). Supports **voice and text input, native speech replies (TTS), instant barge-in interruption, optional speculative next-step execution, zero-token focused input highlighting and cursor trails, and a standalone duplex debug trace window with JSONL performance logs**.

<p align="center">
  <strong>English</strong> &nbsp;|&nbsp; <a href="README.zh-CN.md">简体中文</a>
</p>

> This README matches the current code on branch `codex/terra-stream-ablation`. Build and run from source.

---

## Current Architecture & Data Flow

```mermaid
flowchart LR
    U["User Input\nText / 16 kHz Mic / Esc"] --> C["Native macOS Client\nMiniSkydiveApp (SwiftUI)"]
    C -->|"media.pcm16 (16 kHz)"| V["On-device Silero VAD + SenseVoice\n(speech onset / soft pause / ASR)"]
    V --> S{"Backend Entry"}
    C -->|"input.text.append / nack"| S
    S -->|"stdio JSON pipe\n(start_stream.sh)"| SS["stream_session.py"]
    S -->|"WebSocket runtime\n(24 kHz binary + 16 kHz JSON)"| RT["skydive_session.py + runtime.py"]
    RT --> SP["Optional: Speculative Next Step\nspeculative_next_step (default off)"]
    SP -->|"Read-only macOS AX probe\nno modal / app match / safe risk"| E["Action Executor"]
    SP -.->|"mismatch / modal / expiry / stop"| L["LLM Plan & Verify"]
    L --> E
    E -->|"input.highlight / cursor.event\n(zero LLM tokens)"| O["Transparent Overlay\nInput Highlight / Cursor Trail / Ripple"]
    RT -->|"say / assistant.reply"| TTS["Native AVSpeechSynthesizer\nTTS Reply (stops on interrupt)"]
    RT -.->|"debug.trace (default off)"| DBG["Standalone Debug Window + JSONL Log"]
    SS -.->|"debug.trace (default off)"| DBG
```

### Core Flow

1. **Dual Input (Voice & Text) + Native Voice Replies**
   - **Text input**: Type directly into the floating bar (`input.text.append`); submitting new text cancels the active task immediately.
   - **Voice input**: The macOS client captures 16 kHz mono PCM16 audio (with hardware echo cancellation and silent-buffer fallback), runs local `Silero VAD` speech detection, and transcribes on-device with `SenseVoice-Small int8` (`mode = "local"`, no ASR API key required).
   - **Speech replies (TTS)**: Replies are spoken via macOS native `AVSpeechSynthesizer` (auto-selects Chinese/English voice). Toggle from the floating bar speaker button; playback stops immediately when the user speaks, submits new text, or presses `Esc`.

2. **Full-Duplex Streaming & Optional Speculative Next-Step (Off by Default)**
   - Implemented in [runtime.py](src/skydive_agent/agent/runtime.py) and [speculative.py](src/skydive_agent/agent/speculative.py), gated by `speculative_next_step = false`.
   - **Parallel preparation**: While executing the current step, the model may emit one safe `CANDIDATE:` line for the next step. A line-buffered stream filter strips candidate lines in real time so unverified proposals never enter the parser or conversation history.
   - **Verify before dispatch**: Before skipping the next LLM call, a read-only macOS Accessibility probe checks frontmost app, window title, absence of modal dialogs, focus role, and risk rules (blocks irreversible verbs such as `delete`, `remove`, `send`, `publish`, `pay`, `login`, `done`; non-destructive clicks/drags are allowed). If any precondition fails, expires, or is cancelled, control falls back to the LLM.
   - **Warm-up & no wasted re-checks**: The first probe is warmed up concurrently during the initial LLM turn (subsequent warm probes take ~0.09–0.14 s), and stale candidates are re-checked at most once (`speculative_max_wait_probes = 1`).

3. **Mid-Task Interruption (Voice / Text / Keyboard)**
   - **Text**: Submitting a new message calls `stop_current()` to cancel the active task and discard any un-dispatched candidate.
   - **Voice**: On `speech_start`, the main runtime soft-pauses pending actions and stops TTS playback immediately; once transcription finishes, it replaces the previous task (`stream_session.py` also cancels on speech onset and handles stop/cancel commands).
   - **Keyboard**: Single `Esc` stops the current task (or clears screen ink); double `Esc` stops and pauses always-on listening.
   - **Limit**: An individual mouse/keyboard event already dispatched or an in-flight model request cannot be rolled back mid-execution; interruption takes effect between actions / before the next command line.

4. **Zero-Token On-Screen Feedback**
   - **Focused input highlight**: Before typing, the backend sends `input.highlight`. The client reads the real focused UI element bounds via macOS Accessibility APIs and draws a glowing border (2.2 s auto-fade, **0 LLM tokens**).
   - **AI cursor, trail, and click ripple**: Draws an AI pointer, fading movement trail (cyan dashed for moves, indigo solid for drags), and click ripple rings on the click-through overlay.
   - **Reusable demo recorder**: [scripts/record_demo_with_cursor.py](scripts/record_demo_with_cursor.py) renders cursor pointers, drag/move trails, and click ripples onto recorded VM frames when temporary recording is explicitly authorized (normal benchmark runs do not save screen recordings).

5. **Duplex Debug Trace Window & JSONL Logs (Off by Default)**
   - Toggling the debug switch opens a non-activating floating panel ([DebugTraceWindowView.swift](app/Sources/MiniSkydiveApp/DebugTraceWindowView.swift)) showing the **current execution item**, **current prediction item**, **model TTFT**, and live counts (executed, predicted hits/ready, cancelled).
   - Every trace item is appended to JSONL for post-hoc performance analysis:
     - macOS client: `~/Library/Logs/MiniSkydive/duplex_trace_<YYYYMMDD>.jsonl` (with a **Reveal in Finder** button)
     - Main runtime: `<session_dir>/duplex_trace.jsonl`
     - Stream entry: `runs/duplex_trace_<timestamp>.jsonl`

---

## Backend Entry Points

| Entry | Transport | Purpose | Audio Format |
| :--- | :--- | :--- | :--- |
| [src/skydive_agent/stream_session.py](src/skydive_agent/stream_session.py) | `stdio` JSON pipe | Existing Swift desktop client (`start_stream.sh`) | 16 kHz PCM16 base64 (`media.pcm16`) |
| [src/skydive_agent/api/skydive_session.py](src/skydive_agent/api/skydive_session.py) + [runtime.py](src/skydive_agent/agent/runtime.py) | WebSocket / HTTP | Main runtime with optional `speculative_next_step` switch | 24 kHz binary and 16 kHz `media.pcm16` JSON |

---

## Key Configuration Switches

Configure in [`config.toml`](config.toml) or via environment variables (optional experimental features default to `false`):

| `config.toml` Key | Environment Variable | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `agent.speculative_next_step` | `SKYDIVE_SPECULATIVE_NEXT_STEP` | `false` | Prepare one safe next step while executing |
| `agent.speculative_max_wait_probes` | — | `1` | Max probe retries before cancelling a stale candidate |
| `agent.debug_trace_window` | `SKYDIVE_DEBUG_TRACE_WINDOW` / `MINISKYDIVE_DEBUG_TRACE` | `false` | Open debug trace window & write JSONL logs |
| `asr.mode` | `SKYDIVE_ASR_MODE` | `"local"` | Built-in `SenseVoice-Small int8` (or `http` / `ws`) |
| `vad.backend` | — | `"silero"` | Local Silero ONNX voice activity detection |

---

## Quick Start (Build from Source on macOS)

**Requirements**: macOS 14+ (Apple Silicon recommended), Xcode Command Line Tools, Python 3.11+, and an OpenAI-compatible vision LLM endpoint.

```bash
# 1. Install Python dependencies
./install.sh

# 2. Set SKYDIVE_API_BASE_URL, SKYDIVE_MODEL and SKYDIVE_API_TOKEN (API key) in .env.local
cp -n .env.example .env.local

# 3. After configuring the API key, start the main runtime
.venv/bin/python -m skydive_agent.cli serve --config config.toml
```

Submit tasks in the [local console](http://127.0.0.1:8790/console). Never commit `.env.local`. On this branch, `start_app.sh` delegates to `start_stream.sh` for a separate [local streaming experiment](STREAM.md), not the API-key workflow above.

Grant **Microphone**, **Accessibility**, and **Screen Recording** permissions in *System Settings → Privacy & Security*.

### Tests

```bash
# Speculative scheduler & debug trace unit tests
PYTHONPATH=src .venv/bin/python tests/test_speculative.py

# Streaming & session regression tests (requires pytest)
.venv/bin/pytest -v tests/test_streaming_dispatch.py tests/test_post_action_fresh_frame.py tests/test_skydive_session.py
```

### Shortcuts

| Shortcut | Action |
| :--- | :--- |
| `⌃Space` | Toggle microphone listening |
| `⌥Space` | Show / hide floating control bar |
| `⌥D` | Toggle screen drawing mode |
| `Esc` | Stop current task (or clear screen ink) |
| `Esc × 2` | Stop task and pause listening |

---

## Benchmark Summary

Across rounds 8–12 (GPT-6.1 Terra low effort, same-task session continuity, **25 unseen official macOS tasks / 50 runs**):

- **20 mutually full-score tasks**: baseline **30.46 s** → streaming speculative **27.00 s** (**-11.4%**).
- **10 mutually full-score tasks where fast dispatch triggered**: baseline **35.99 s** → streaming speculative **30.79 s** (**-14.4%**).
- **Safety ledger**: **35** candidates registered → **27** dispatched & verified (27/27, including 3 non-destructive clicks, 0 misclicks/misdrags), **6** cancelled on real modals, **1** expired, **1** superseded.

Detailed reports: [docs/route12-web-drag-results.md](docs/route12-web-drag-results.md) · [experiments/macarena/streaming/SUMMARY.md](experiments/macarena/streaming/SUMMARY.md) · [STREAM.md](STREAM.md)

---

## Acknowledgments & License

Inspired by **SkyDive**'s macOS computer-use interaction and overlay design. Released under the [Apache-2.0 License](LICENSE).
