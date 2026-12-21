# Paired macOS experiment

See [the frozen protocol](PLAN.md), [task definitions](tasks.json) and [report](RESULTS.md). This directory is external to the upstream checkout. Both arms run the Python runtime from the clean, detached upstream tree. The Swift UI, speech, and wake-on-speech behavior are out of scope. Do not invoke the fork's start_app.sh for these runs.

## Environment

Apple Silicon macOS with a 2560 × 1440 main display, screen recording and Accessibility permission, system Chrome, Calculator, TextEdit, a signed-in ChatGPT bundled Codex CLI with GPT-6.1 Terra vision access, and the TravelHub compatibility build on 127.0.0.1 port 19653. The harness masks all other windows. Only use disposable content. The selected window must remain visible and focused. The upstream executor posts real global Quartz events. Avoid changing focus during a batch. The external guard checks focus before each command and limits clicks, keystrokes and text. It cannot retract an event already posted.

From the fork root, create a clean upstream worktree and an isolated Python environment. Reuse validated model directories via HELLJUMPER_MODELS or provide the fork's .local/models layout. Silero and SenseVoice use .local/models. Run with a private memory volume mounted at /Volumes/SkyPairRAM. The unmodified upstream history implementation requires a writable directory. The runner removes each temporary directory at exit. Detach the dedicated RAM volume when the experiment finishes.

```bash
git worktree add --detach ../MiniSkydive-upstream 19013b5915ab38c379f2b08d48a160fa17e654bd
uv venv --python 3.12 .local/pairenv
uv pip install --python .local/pairenv/bin/python -r experiments/paired/requirements.lock
shasum -a 256 -c experiments/paired/protocol.sha256
mkdir -p runs/paired-new
set -e
run_group() {
  local group="$1"
  experiments/paired/run.sh reset-calculator >"runs/paired-new/$group-reset.jsonl"
  for task in digits select keyword faq; do
    experiments/paired/run.sh "$group" "$task" >"runs/paired-new/$group-$task.jsonl"
  done
}
run_group A
# After reviewing all A records, invoke run_group B in this shell.
```

Validate every A record before proceeding to B. An incomplete run, model transport error or intercepted input is never automatically a pass. The shared local adapter forwards the original MiniSkydive system prompt and ordered text and JPEG parts. The stdio API uses one ephemeral, read-only thread per model call and an explicit role tag per message. It uses low reasoning effort in both phases and does not emulate temperature or token limits. The fast-action endpoint streams actual Terra text deltas. The slow endpoint forwards the completed model text to the original reflection parser. Shell execution, external links and fallback are disabled.

The end timer stops when submit_text returns. The final review uses a separate, fresh Terra thread reading the before and after views from the same live window stream. The reader receives a neutral inspection question, without the requested answer, agent actions, prior reasoning or arm name. Its output and the dispatch log are reviewed against the frozen criteria. This is a second reading from the same model family. It does not provide independent human ground truth.

Run `python3 experiments/paired/check.py` to audit the archived measurements. This performs no live inference.
