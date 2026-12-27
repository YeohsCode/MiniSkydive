# MiniSkydive

A real-time, full-duplex macOS desktop agent (Apple Silicon first). Supports **voice and text input, native speech replies (TTS), instant barge-in interruption, optional speculative next-step execution, zero-token focused input highlighting and cursor trails, and a standalone duplex debug trace window with JSONL performance logs**.

<p align="center">
  <strong>English</strong> &nbsp;|&nbsp; <a href="README.zh-CN.md">简体中文</a>
</p>

> This README matches the current code on branch `codex/terra-stream-ablation`. Build and run from source.

On a configured Apple Silicon Mac, `./start_app.sh` now opens a [native workspace](DESK.md) in the current login session. Drag a running application's icon into the panel to move its actual background window to an extended display. Remove the icon to restore the window. The same files and sign-ins remain in use. Test with a disposable document. The workspace has a software pointer and private text buffer. Applications can still activate themselves. Full input isolation and [end-to-end PowerPoint completion](experiments/stream_decision/NATIVE_PPT.md) are unverified.

Run `./start_app.sh --hidden` for a menu-bar-only start. Add `--keep-warm` to retain local model weights for up to 30 idle seconds with a fresh context per task. This workspace only uses the local 35B model. The original server, MCP and legacy clients have separate input policies.

The [earlier ModelBest and local trials](experiments/stream_decision/RESULTS.md) used disposable [virtual machines](VM_EXPERIMENT.md), now available through `./start_app.sh --vm`. The voice, server and shortcut sections below describe the existing client.

For the macOS single-window experiment, see [setup and data flow](STREAM.md) before running `./start_app.sh --visual-terra --window 123`. This sends the instruction and image history of the selected window to Terra. It starts in read-only mode with the local observer off. Add `--observer efficientstream-mlx` for continuous change detection. The older route without `--visual-terra` can wait for local grounding and is ineligible as an upstream baseline.

The [paired desktop trials](experiments/macarena/observer_eval/RESULTS.md) have yet to establish an end-to-end benefit from the 0.8B observer. No [three-slide trial](experiments/macarena/observer_eval/SLIDES.md) met all criteria. See the [generalization audit](experiments/macarena/observer_eval/GENERALIZATION.md) for limitations of earlier timing results.

---

## Current Architecture & Data Flow

```mermaid
flowchart LR
    U["User Input\nText / 16 kHz Mic / Esc"] --> C["Native macOS Client\nMiniSkydiveApp (SwiftUI)"]
    C -->|"input.audio.commit on release (16 kHz)"| V["Whole utterance ASR (local SenseVoice by default)"]
    V --> S{"Backend Entry"}
    C -->|"input.text.append / nack"| S
    S -->|"stdio JSON pipe\n(start_stream.sh)"| SS["stream_session.py"]
    SS -->|"--visual-terra"| WT["WindowTask + SkyDiveRuntime\nSelected window images and task"]
    WT -->|"Optional continuous change evidence"| WC["Pre-dispatch checks and video review"]
    S -->|"WebSocket runtime\n(24 kHz binary + 16 kHz JSON)"| RT["skydive_session.py + runtime.py"]
    RT --> SP["Optional: Speculative Next Step\nspeculative_next_step (enabled in config.toml)"]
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
   - **Voice input**: The macOS bar and web console start with the microphone off. Hold to buffer audio in memory and release to send one recording for transcription. Escape, disconnect or exceeding 20 seconds discards the recording. After granting permission, press again.
   - **Speech replies (TTS)**: Replies are spoken via macOS native `AVSpeechSynthesizer`. Toggle from the floating bar speaker button; pressing the microphone or submitting text stops playback.

2. **Full-Duplex Streaming & Optional Speculative Next-Step**
   - Implemented in [runtime.py](src/skydive_agent/agent/runtime.py) and [speculative.py](src/skydive_agent/agent/speculative.py). The repository's `config.toml` sets `speculative_next_step = true`; omitting it defaults to off.
   - **Guarded macOS stages**: In a native drive session with pixel coordinates and fresh frames, `guarded_action_stages` takes precedence over single candidates. The model can stream up to four `STAGE` lines to fill or select visible controls in one window. One executor checks the window, initial value, effect and fresh frame for each action. A failed guard discards the tail and requests replanning. App switches, downloads and dialogs still require separate decisions.
   - **Verification**: `VERIFY` requests a main-model review of the ordered stage frames and current screen, not automatic completion. `max_steps_per_task` counts fast decision turns, not clicks or seconds. The `stage` trace records outcomes and cancellation reasons.
   - **Single-candidate fallback**: Restart with `SKYDIVE_GUARDED_ACTION_STAGES=0` and speculation still enabled to allow one safe `CANDIDATE:` line during execution. A line-buffered filter removes candidate lines. The following probe and warm-up rules apply to this mode.
   - **Verify before dispatch**: Before skipping the next LLM call, a read-only macOS Accessibility probe checks frontmost app, window title, absence of modal dialogs, focus role, and risk rules (blocks irreversible verbs such as `delete`, `remove`, `send`, `publish`, `pay`, `login`, `done`; non-destructive clicks/drags are allowed). If any precondition fails, expires, or is cancelled, control falls back to the LLM.
   - **Warm-up & no wasted re-checks**: The first probe is warmed up concurrently during the initial LLM turn (subsequent warm probes take ~0.09–0.14 s), and stale candidates are re-checked at most once (`speculative_max_wait_probes = 1`).

3. **Mid-Task Interruption (Voice / Text / Keyboard)**
   - **Text**: Submitting a new message calls `stop_current()` to cancel the active task and discard any un-dispatched candidate.
   - **Voice**: A new instruction takes effect only after release and transcription. Use `Esc` to stop an action immediately.
   - **Keyboard**: `Esc` cancels a recording, stops the current task or clears screen ink.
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
| [src/skydive_agent/stream_session.py](src/skydive_agent/stream_session.py) | `stdio` JSON pipe | Existing Swift desktop client (`start_stream.sh`) | `input.audio.commit`, 16 kHz PCM16 |
| [src/skydive_agent/api/skydive_session.py](src/skydive_agent/api/skydive_session.py) + [runtime.py](src/skydive_agent/agent/runtime.py) | WebSocket / HTTP | Main runtime with optional `speculative_next_step` switch | `input.audio.commit` and legacy streaming clients |

---

## Key Configuration Switches

Configure in [`config.toml`](config.toml) or via environment variables (optional experimental features default to `false`):

| `config.toml` Key | Environment Variable | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `agent.speculative_next_step` | `SKYDIVE_SPECULATIVE_NEXT_STEP` | `true` (repository config) | Enable speculative scheduling |
| `agent.guarded_action_stages` | `SKYDIVE_GUARDED_ACTION_STAGES` | `true` (repository config, otherwise `false`) | macOS guarded stages; requires speculative scheduling |
| `agent.single_action_review` | `SKYDIVE_SINGLE_ACTION_REVIEW` | `false` | Experimental. In single-step or native STAGE mode with a fresh-frame provider, the planner can request independent visual review directly after one final input. See the [regression protocol](experiments/macarena/observer_eval/revisions/REVIEW.md). |
| `agent.batch_actions_max` | `SKYDIVE_BATCH_ACTIONS_MAX` | `6` (repository config, otherwise `0`) | Requires an injected `batch_guard`. Native STAGE takes priority. The fallback is one input. The built-in macOS executor can expose local facts and `click_ax`. |
| `context.recent_image_limit` | `SKYDIVE_RECENT_IMAGE_LIMIT` | `4` (repository config, otherwise `0`) | Hysteresis image pruning to bound payload size while preserving prefix KV-cache reuse |
| macOS client | `SKYDIVE_CAPTURE_DISPLAY_ID` | unset | Pin capture to a Quartz display ID, otherwise prefer the foreground window's display. Recheck IDs after reconnecting displays. |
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

### Local Offline `Qwen3-VL-4B-Instruct` (Apple Silicon MLX 4-bit)

To run fully offline on Apple Silicon Macs (16 GB+ unified memory) without a cloud API key, use the built-in `vlm-serve` command powered by `mlx-vlm` (OpenAI-compatible `/v1/chat/completions`, `cache://` image deduplication, `VisionFeatureCache`, and per-session `PromptCacheState`):

```bash
# 1. Install Apple Silicon MLX optional dependencies
.venv/bin/pip install -e ".[mlx]"

# 2. Download the 4-bit MLX weights into the gitignored local directory (~2.95 GB)
.venv/bin/python -c 'from huggingface_hub import snapshot_download; snapshot_download("mlx-community/Qwen3-VL-4B-Instruct-4bit", local_dir=".local/models/qwen3-vl-4b-instruct-4bit")'

# 3. Start the local OpenAI-compatible Vision LLM server (default 127.0.0.1:8000)
.venv/bin/python -m skydive_agent.cli vlm-serve --port 8000

# 4. Start the MiniSkydive runtime pointing to the local server
.venv/bin/python -m skydive_agent.cli serve --config config.toml \
  --dialect qwen4 --llm-base-url http://127.0.0.1:8000/v1 \
  --model .local/models/qwen3-vl-4b-instruct-4bit
```

> **Apple Silicon M4 benchmark** (`mlx-community/Qwen3-VL-4B-Instruct-4bit`): **0.48 s** load time, **2.88 GB** resident / **3.77–4.87 GB** peak unified memory; **1.04 s** cold image TTFT and **144.8 ms** cached-prefix TTFT on `896×560`; **139.0 ms** cached-prefix TTFT on real `1280×720` macOS desktop frames.

These figures measure time to first token. End-to-end time includes further turns, actions and verification. Image trimming, a changed prefix or the cache limit can affect reuse. Starting the server alone supplies no live video to `/v1/stream/frame`. See the [long-context measurements](experiments/MLX_CACHE.md) and [controlled upstream desktop comparison](experiments/macarena/observer_eval/README.md).

Submit server tasks in the [local console](http://127.0.0.1:8790/console). Never commit `.env.local`. The `start_app.sh` launcher opens the [private desktop](DESK.md) by default. Supply `--window` for the [read-only window experiment](STREAM.md).

Grant **Accessibility** and **Screen Recording** to the controlling process in *System Settings → Privacy & Security*. Microphone access is only needed for voice input.

The [presentation audit](experiments/macarena/observer_eval/SLIDES.md) separates text entry, file creation, the last saved change, task termination and slide review. No verified end-to-end run met the 30-second target. The isolated Impress regression is reported separately.

For the [attended presentation benchmark](experiments/tasks/yarlung_tarim_water_vapor_3slides.json), prepare a clean desktop and run `SKYDIVE_RUN_VISIBLE_PPT=1 .venv/bin/pytest -s tests/test_visible_presentation.py` with the main runtime running. Typing `RUN` authorizes real desktop control. Review the saved slides before stopping the timer. All quality criteria must pass in strictly less than 30 seconds.

Start a fresh client and runtime with `SKYDIVE_DESKTOP_TRIAL=1`, `SKYDIVE_CAPTURE_DISPLAY_ID=<actual display ID>` and `SKYDIVE_TRIAL_START_APP='Google Chrome'`. Place a blank Chrome window and the PowerPoint start screen on that display. Set `SKYDIVE_PPT_TASK` to `qiongzhou`, `taiwan` or `tsushima` to use the shared [bridge construction rubric](experiments/tasks/qiongzhou_bridge_3slides.json). Only the original instruction is submitted, not the scoring criteria.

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
| Hold microphone | Record while held, release to send, `Esc` to cancel |
| `⌥Space` | Show / hide floating control bar |
| `⌥D` | Toggle screen drawing mode |
| `Esc` | Stop current task (or clear screen ink) |

---

## Benchmark Summary

In the [upstream comparison](experiments/macarena/observer_eval/RESULTS.md), the only treatment was continuous observation. Both arms passed 11/12 and 8/12 in the two crossover rounds. The seven tasks completed by both arms in both rounds averaged 74.79 s on upstream and 74.51 s with observation, or 76.54 s including observer startup. An end-to-end benefit remains unverified.

Historical rounds 8–12 used Terra low and same-task session continuity in both arms, with the local observer disabled. Of 25 paired tasks, 21 received full credit on the control and 20 with speculative scheduling. The 20 joint successes averaged 30.46 s and 27.00 s, with 12 faster under speculation. In a [post-hoc analysis](experiments/macarena/observer_eval/GENERALIZATION.md), excluding applications used in prompt examples reduced the observed saving from 11.4% to 6.3%.

Of 35 candidates, 27 returned an action and 26 matched dispatched inputs with successful receipts. Five were cancelled on dialogs, one expired, one was superseded and one lacked a terminal record. A receipt alone cannot establish that an action had the intended effect.

Detailed reports: [docs/route12-web-drag-results.md](docs/route12-web-drag-results.md) · [experiments/macarena/streaming/SUMMARY.md](experiments/macarena/streaming/SUMMARY.md) · [STREAM.md](STREAM.md)

---

## Acknowledgments & License

Inspired by **SkyDive**'s macOS computer-use interaction and overlay design. Released under the [Apache-2.0 License](LICENSE).
