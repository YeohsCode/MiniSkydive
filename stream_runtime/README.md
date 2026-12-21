# Local stream dependencies

This directory contains the MIT-licensed subset of [Helljumper](https://github.com/YeohsCode/helljumper) used by the macOS fork, based on the working tree at `1ce7646d75def811d1124df7f22a7203c0736a7f` with the local stream and interruption changes of 2026-12-21. See [LICENSE](helljumper/LICENSE). The source is included so a sibling checkout is unnecessary.

The MiniSkydive version omits independent image queries, other model loaders, AX control lookup, OCR and the duplicate microphone launcher. The Mac app owns its own audio input. Only EfficientStream, Silero and SenseVoice are in the pinned [manifest](helljumper/models/manifest.json). Checkpoints remain external and subject to their own terms.

The macOS app, session client, startup scripts and Metal spline expressions have been modified from MiniSkydive upstream commit `19013b5915ab38c379f2b08d48a160fa17e654bd`. The upstream [Apache 2.0 license](../LICENSE) is preserved.
