# SPIDEY v1.0 Architecture

```
Microphone / Typed Input / spidey CLI
   ↓
AudioIntelligenceProcessor (AEC + Adaptive Noise Floor + WebRTC VAD + Pre-roll)
   ↓
GeminiLiveSessionManager (gemini-4-live)  ←→  ContextManager (4-layer SQLite FTS5 + TaskManager)
   ↓
CapabilityRegistry (Single Authoritative Runtime State) + IntentRouter + ActionScope
   ↓
MutationQueue (Serialized Mutations, Generation & CancelToken Gating)
   ↓
DesktopActionExecutor (Atspi2 + xwininfo Geometry + Verification)
   ↓
X11 Backend (X11InputController / X11WindowManager / X11ScreenCapture / QtClipboardBroker)
   [Preserved Secondary: Wayland Portal + libei + PipeWire]
   [Optional Supplementary: GNOME Shell Bridge + Chrome MV3 Tab Bridge]
```

- **Authority Boundaries:** The application owns consent, capabilities (`CapabilityRegistry`), task checkpoints (`PersistentTaskManager`), cancellation (`GenerationCoordinator`), and verification. Gemini proposes tool calls and interprets intent; optional bridges never gate native X11 operation.
- **Interruption Separation:** Confirmed voice barge-in flushes speaker playback and pauses task metadata for clean resume without cancelling active desktop automation; Emergency STOP (`Escape` / `spidey stop` / STOP button) immediately latches `coordinator.trigger_stop()` and drains `MutationQueue`.
