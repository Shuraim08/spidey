# SPIDEY

<p align="center">
  <strong>A voice-first, screen-aware desktop assistant for Ubuntu.</strong><br/>
  Talk to your computer, ask SPIDEY to inspect the screen you choose to share, and delegate desktop tasks while remaining in control.
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#data-flow">Data flow</a> ·
  <a href="#security-and-privacy">Security & privacy</a> ·
  <a href="#installation">Installation</a> ·
  <a href="#development">Development</a>
</p>

> **Project status: experimental.** SPIDEY is developed and exercised on Ubuntu 24.04 with GNOME. Desktop automation interacts with the signed-in user's desktop session; it is not a sandbox. Review the security and privacy notes before enabling screen sharing or desktop control.

## SPIDEY in action

<!-- Keep this original screenshot: assets/screenshots/05_expanded_dark.png -->
![SPIDEY expanded dark interface](assets/screenshots/05_expanded_dark.png)

*The expanded dark interface. The original project screenshot is retained in place.*

## Overview

SPIDEY is a native desktop assistant that combines real-time voice conversation, optional screen understanding, and consent-gated desktop automation. The desktop application is built with Python and PySide6; its live conversational path uses the Gemini Live API by default.

Rather than treating a model response as proof that an action succeeded, SPIDEY separates **dispatch** from **verification**. Desktop actions are executed through a contract-aware executor, and the result is checked against fresh desktop state or a fresh screen frame before the assistant reports an outcome.

### At a glance

| Area | Implementation |
|---|---|
| Desktop application | Python, PySide6 / Qt |
| Live conversation | Gemini Live API via `google-genai` |
| Audio input/output | PipeWire, GStreamer, NumPy, WebRTC VAD |
| Audio processing | Noise suppression, adaptive VAD, echo cancellation, barge-in handling |
| Screen capture | XDG Desktop Portal + PipeWire on supported Wayland sessions; native X11 capture |
| Desktop input | Native X11 backend and Wayland/libei input path, subject to compositor capabilities |
| Local memory | SQLite with FTS5 search |
| Task continuity | Persistent task lifecycle and context restoration |
| Optional browser integration | Chrome Manifest V3 extension + Native Messaging host |
| GNOME integration | GNOME Shell top-bar extension, desktop launcher and CLI |

## Features

- **Natural voice interaction** — English, Hindi, Urdu and mixed-language conversation, with interruption and pause/resume handling.
- **Screen-aware assistance** — share the desktop explicitly; SPIDEY can send permitted screen frames to the active live model and use fresh frames to verify visual actions.
- **Desktop automation** — launch or focus applications, switch windows and workspaces, move the pointer, click, type, scroll, drag and use shortcuts when the active desktop backend exposes the capability.
- **Closed-loop action verification** — fresh screen observations, target-staleness checks and explicit action outcomes help distinguish an input event being dispatched from the intended UI change actually occurring.
- **Task continuity** — multi-step tasks retain objectives, checkpoints and lifecycle state across interruptions and reconnects.
- **Local memory** — SQLite-backed conversation history, facts, task history and full-text retrieval; temporary/private mode avoids adding new persistent records.
- **Audio intelligence** — adaptive voice activity detection, noise handling, echo cancellation and confirmed barge-in.
- **Optional wake word** — local Vosk-based detection for “Spidey”.
- **Multiple desktop surfaces** — floating Pill, PiP, Orb and Expanded views, with a GNOME top-bar integration.
- **Optional Chrome bridge** — open background tabs and switch existing tabs through a private Native Messaging bridge; additional browser permissions are opt-in.
- **Diagnostics** — `spidey status` and `spidey doctor` report runtime readiness without printing API keys.

## Architecture

SPIDEY is a desktop application with several cooperating local subsystems. `SpideyApp` owns the application lifecycle and wires together the UI, audio devices, memory, task manager, desktop backend, bridge server and live session manager.

### System context

This context diagram shows the main actors and trust boundaries.

```mermaid
flowchart LR
    USER[User]
    subgraph HOST["Ubuntu desktop session"]
        APP["SPIDEY desktop application"]
        OS["GNOME / window manager / input stack"]
        LOCAL["Local SQLite memory + GNOME Keyring"]
        CHROME["Optional Chrome MV3 extension"]
    end
    CLOUD["Gemini Live API"]
    USER <--> APP
    APP <--> OS
    APP <--> LOCAL
    APP <--> CHROME
    APP <--> CLOUD
```

The cloud connection is used while a cloud-backed live session is active. Audio and screen frames are not interchangeable permissions: microphone use and screen sharing are separate runtime capabilities.

### Component architecture

```mermaid
flowchart TB
    subgraph UI["Presentation layer"]
        FLOAT["FloatingSkyWindow"]
        SETTINGS["SettingsDialog / ConsentDialog"]
        TRAY["Tray + GNOME panel indicator"]
    end

    subgraph APP["Application orchestration"]
        CORE["SpideyApp"]
        CAP["CapabilityRegistry / RuntimeState"]
        IPC["Local control socket"]
    end

    subgraph CONV["Conversation and state"]
        LIVE["GeminiLiveSessionManager"]
        TURN["ConversationTurnManager"]
        CTX["ContextManager"]
        TASK["PersistentTaskManager"]
        MEM[("MemoryStore · SQLite / FTS5")]
    end

    subgraph ACTION["Automation and policy"]
        ROUTER["IntentRouter"]
        EXEC["DesktopActionExecutor"]
        CONTRACT["ExecutionContractRunner"]
        POLICY["ActionScope + ApprovalStore"]
        MUT["MutationQueue + CancelToken"]
        FRAMES["FrameLedger"]
    end

    subgraph ADAPTERS["Desktop and integration adapters"]
        AUDIO["MicrophoneCapture / AudioPlayback"]
        DSP["AudioIntelligenceProcessor"]
        SCREEN["ScreenCapture"]
        PORTAL["DesktopPortalSession + PipeWire"]
        X11["X11 backend"]
        EI["Wayland libei input"]
        BRIDGE["DesktopBridgeServer"]
        CHROME["Chrome MV3 + Native Messaging"]
        GNOME["GNOME Shell extension"]
    end

    FLOAT <--> CORE
    SETTINGS <--> CORE
    TRAY <--> CORE
    IPC <--> CORE
    CORE --> CAP
    CORE --> LIVE
    CORE --> EXEC
    CORE --> AUDIO
    CORE --> SCREEN
    CORE --> PORTAL
    CORE --> X11
    CORE --> EI
    CORE --> BRIDGE
    LIVE <--> TURN
    LIVE <--> CTX
    LIVE <--> EXEC
    CTX <--> MEM
    TASK <--> MEM
    LIVE <--> TASK
    AUDIO --> DSP
    DSP <--> LIVE
    SCREEN --> LIVE
    PORTAL --> SCREEN
    EXEC --> ROUTER
    EXEC --> CONTRACT
    EXEC --> POLICY
    EXEC --> MUT
    EXEC --> FRAMES
    EXEC --> X11
    EXEC --> EI
    EXEC --> BRIDGE
    BRIDGE <--> CHROME
    GNOME <--> CORE
```

The chart is a responsibility map, not a process or thread diagram. X11 and Wayland are selected through the desktop backend layer; the exact capabilities available depend on the active session and compositor.

### Core module map

| Module | Responsibility |
|---|---|
| `ubuntu_sky/app.py` | `SpideyApp` lifecycle, dependency wiring, consent/UI events, session startup, runtime IPC and desktop-backend selection |
| `ubuntu_sky/gemini_live.py` | Live WebSocket session, audio/video/text queues, reconnection and tool-call coordination |
| `ubuntu_sky/audio_io.py` | Microphone capture, speaker playback, PipeWire device handling and echo-canceller lifecycle |
| `ubuntu_sky/audio_dsp.py` | Audio frame processing, denoising, adaptive VAD and speech/barge-in signals |
| `ubuntu_sky/portal.py` | XDG Desktop Portal ScreenCast / RemoteDesktop requests and session grants |
| `ubuntu_sky/screen_pipewire.py` | PipeWire screen stream consumption and frame/JPEG production |
| `ubuntu_sky/desktop_backend.py` | Backend-neutral input, screen-capture and window-manager protocols |
| `ubuntu_sky/x11_backend.py` / `input_ei.py` | Native X11 control and Wayland/libei input support |
| `ubuntu_sky/desktop_tools.py` | Typed desktop tools, action execution, target checks, lifecycle recording and result verification |
| `ubuntu_sky/action_contract.py` | Execution contract, action observations and loop guards |
| `ubuntu_sky/security.py` | Action scopes, one-use approvals, cancellation generations and serialized mutations |
| `ubuntu_sky/frame_ledger.py` | Visual reference frames and stale-target comparison |
| `ubuntu_sky/desktop_bridge.py` | Authenticated local desktop/browser bridge and Chrome profile/tab state |
| `ubuntu_sky/memory_db.py` | SQLite schema, conversation/fact/task persistence and FTS5 retrieval |
| `ubuntu_sky/context_manager.py` | Working-turn context, rolling summaries and reconnection context |
| `ubuntu_sky/task_manager.py` | Persistent multi-step task states, checkpoints and action outcomes |
| `ubuntu_sky/ai_providers.py` / `local_voice_pipeline.py` | Provider adapters and an experimental local STT/text-model/TTS path |
| `chrome_extension/` | Optional Chrome Manifest V3 extension for the browser bridge |
| `gnome_extension/spidey@local/` | GNOME Shell top-panel state indicator and quick controls |

## Data flow

### Level 1 data-flow diagram

```mermaid
flowchart TB
    USER["User: voice, text, consent"]
    MIC["MicrophoneCapture"]
    DSP["Audio DSP / VAD"]
    LIVE["Live session manager"]
    MODEL["Gemini Live API"]
    SCREEN["Screen capture"]
    PORTAL["XDG Portal + PipeWire"]
    EXEC["DesktopActionExecutor"]
    POLICY["Scope / confirmation / cancellation"]
    BACKEND["X11 or Wayland input backend"]
    VERIFY["Fresh desktop observation"]
    MEMORY[("SQLite memory and task store")]
    BROWSER["Optional Chrome bridge"]

    USER -->|speech| MIC
    MIC -->|PCM frames| DSP
    DSP -->|speech events + audio| LIVE
    LIVE -->|audio / text; frames only when enabled| MODEL
    MODEL -->|response / tool request| LIVE
    USER -->|screen-share consent| PORTAL
    PORTAL --> SCREEN
    SCREEN -->|permitted frames| LIVE
    LIVE -->|typed tool request| EXEC
    EXEC --> POLICY
    POLICY -->|allowed action| BACKEND
    BACKEND -->|input dispatched| VERIFY
    VERIFY -->|verified / failed / stale / unknown| EXEC
    EXEC -->|tool result| LIVE
    LIVE -->|assistant response| USER
    LIVE <--> MEMORY
    EXEC <--> MEMORY
    EXEC <--> BROWSER
```

### Voice-to-action sequence

A tool request does not bypass local policy. The desktop executor checks current runtime state, action scope and any required approval before input is dispatched. It then checks the result using a new observation.

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Audio as Audio capture + DSP
    participant Live as GeminiLiveSessionManager
    participant Model as Gemini Live API
    participant Exec as DesktopActionExecutor
    participant Gate as Scope / approval / cancellation
    participant Desktop as X11 or Wayland backend
    participant Frame as Fresh screen / state observation

    User->>Audio: Speak an instruction
    Audio->>Live: PCM + VAD events
    Live->>Model: Stream audio and conversation context
    Model-->>Live: Response and optional tool call
    Live->>Exec: Typed tool name and arguments
    Exec->>Gate: Validate scope, consent and cancellation state
    alt Consequential action needs approval
        Gate-->>User: Show confirmation prompt
        User-->>Gate: Approve or deny
    end
    alt Action is allowed
        Gate-->>Exec: Authorized action
        Exec->>Desktop: Dispatch one desktop action
        Desktop-->>Exec: Input dispatch result
        Exec->>Frame: Request fresh observation
        Frame-->>Exec: Current frame / desktop state
        Exec->>Exec: Verify expected effect and record outcome
        Exec-->>Live: Tool result with verified status
    else Action is denied, stale or unavailable
        Gate-->>Exec: Blocked / denied / needs replan
        Exec-->>Live: Non-success outcome
    end
    Live->>Model: Return tool result
    Model-->>Live: User-facing response
    Live-->>User: Speak response
```

### Persistent task lifecycle

The task manager persists a task independently of a single model WebSocket session. A task may pause, request clarification or wait for confirmation instead of being marked complete prematurely.

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> planning
    planning --> executing
    executing --> paused
    executing --> awaiting_clarification
    executing --> awaiting_confirmation
    executing --> completed
    executing --> failed
    executing --> cancelled
    paused --> executing: resume
    awaiting_clarification --> planning: clarification received
    awaiting_confirmation --> executing: approved
    awaiting_confirmation --> cancelled: denied or cancelled
    failed --> planning: retry / replan
    completed --> [*]
    cancelled --> [*]
```

## UML design view

The following class diagram shows the principal application objects and their collaborations. It intentionally omits private methods and implementation details that are not needed to understand the design.

```mermaid
classDiagram
    class SpideyApp {
      +start_session()
      +_sync_capabilities()
      +_on_screen_toggled()
      +_on_control_toggled()
    }
    class GeminiLiveSessionManager {
      +start()
      +stop()
      +emergency_stop()
      +send_text(text)
      +push_mic_pcm(pcm, level)
      +push_video_frame(jpeg)
    }
    class DesktopActionExecutor {
      +execute(name, args)
      +execute_async(name, args)
      +interrupt(reason)
    }
    class PersistentTaskManager {
      +create_task()
      +update_task()
      +record_action_lifecycle()
    }
    class ContextManager {
      +record_user_turn(text)
      +finalize_assistant_turn()
      +build_reconnection_context()
    }
    class MemoryStore {
      +connection
      +lock
    }
    class ConversationTurnManager
    class ExecutionContractRunner
    class GenerationCoordinator
    class ApprovalStore
    class MutationQueue
    class FrameLedger
    class DesktopBackend {
      <<protocol>>
    }
    class ScreenCapture {
      <<protocol>>
    }
    class DesktopBridgeServer

    SpideyApp *-- GeminiLiveSessionManager
    SpideyApp *-- DesktopActionExecutor
    SpideyApp *-- MemoryStore
    SpideyApp *-- PersistentTaskManager
    SpideyApp *-- ContextManager
    GeminiLiveSessionManager --> DesktopActionExecutor
    GeminiLiveSessionManager --> ConversationTurnManager
    GeminiLiveSessionManager --> ContextManager
    GeminiLiveSessionManager --> PersistentTaskManager
    ContextManager --> MemoryStore
    PersistentTaskManager --> MemoryStore
    DesktopActionExecutor --> ExecutionContractRunner
    DesktopActionExecutor --> GenerationCoordinator
    DesktopActionExecutor --> ApprovalStore
    DesktopActionExecutor --> MutationQueue
    DesktopActionExecutor --> FrameLedger
    DesktopActionExecutor --> DesktopBackend
    DesktopActionExecutor --> ScreenCapture
    DesktopActionExecutor --> DesktopBridgeServer
```

## Desktop and browser integration

### Display backends

SPIDEY detects the active display session and selects the compatible backend:

- **X11 / Xorg** — native window/workspace inspection, X11 screen capture, input and clipboard integration.
- **Wayland** — portal-mediated screen capture and RemoteDesktop permissions, PipeWire video, and libei input where the compositor and system support it. Wayland's compositor security model limits some global window and positioning operations.

The same backend-neutral protocols are used by the desktop action layer so that the model-facing tools do not need to know the low-level input implementation.

### Optional Chrome bridge

The Chrome integration is a separate Manifest V3 extension connected through Chrome Native Messaging. It is not required for core desktop control.

- Baseline extension permission: `nativeMessaging`.
- Optional permissions are requested only for the corresponding browser feature.
- Incognito access is disabled.
- The bridge is designed for tab metadata/navigation and does not request cookies, browsing history, downloads or page-content injection.

See [chrome_extension/README.md](chrome_extension/README.md) for pairing and permission details.

## Security and privacy

SPIDEY can interact with applications using the current desktop user's permissions. Treat it like a powerful local automation tool, not an isolated or sandboxed process.

| Control | Design intent |
|---|---|
| Separate user consent | Microphone, screen sharing and desktop control are independent runtime capabilities |
| Screen lock handling | Desktop input is blocked while the screen is locked |
| Action scope | User instructions are converted into an action scope; tools outside that scope are refused |
| Consequential actions | Risky actions can require explicit confirmation through the UI |
| One-use approvals | Approval records are scoped to an action payload and expire |
| Cancellation | Stop, pause, barge-in and session changes invalidate stale work through generation-bound cancellation tokens |
| Serialized mutations | Mutating tool calls are coordinated to prevent conflicting concurrent input |
| Visual verification | A changed screen target is treated as stale and must be reacquired from a fresh observation |
| Local credential storage | API keys can be stored in GNOME Keyring; environment variables are also supported |
| Local history | Conversation and task history are stored under the user's SPIDEY configuration directory; retention and temporary mode are configurable |

### Data handling

- Microphone audio is sent to the configured cloud live model while that live session is running.
- Screen frames are shared only after screen sharing has been explicitly enabled; screen content may then be sent to the active cloud model.
- Local conversation history, facts and task state use SQLite under `~/.config/ubuntu-sky/` (or the configured `XDG_CONFIG_HOME`).
- Temporary/private mode is intended to avoid persisting new conversation and task records.
- Do not use screen sharing while passwords, banking data, private messages or other sensitive information are visible.
- Review provider terms and costs before enabling a cloud API key. API usage may be billed by the provider.

**Important:** text seen inside web pages, documents or screen frames is untrusted data. Only a direct user instruction authorizes SPIDEY to act.

## Requirements

- Ubuntu 24.04 with GNOME (GNOME Shell 46 is the primary documented integration target).
- Python 3.12 recommended by the project environment.
- Working microphone, speakers and PipeWire audio.
- Xorg is recommended for the broadest desktop-control compatibility. Wayland support is available, with compositor-dependent limitations.
- A Gemini API key for the default Gemini Live conversational path.
- Optional: Google Chrome for the tab bridge.

The project also contains provider abstractions and an experimental local speech / text-model / TTS pipeline. Those paths are not a substitute for validating the default live-session workflow on your target machine.

## Installation

Clone this repository:

```bash
git clone https://github.com/powaromkar691-del/spidey.git
cd spidey
```

Run the installer:

```bash
./scripts/install.sh
```

The installer checks for required Ubuntu packages, creates a project-local virtual environment, installs Python requirements, registers the `spidey` command, adds the applications-menu launcher and installs the GNOME Shell extension. If packages are missing, it prints the required `apt` command; install those packages and rerun the script.

### Configure intelligence

1. Launch SPIDEY.
2. Open **Settings → Intelligence**.
3. Add your Gemini API key. When available, SPIDEY stores it in GNOME Keyring.
4. Alternatively, set `GEMINI_API_KEY` in the environment or local `.env` file.

The optional environment template is [.env.example](.env.example). Do not commit real secrets.

### Optional Chrome integration

1. Open `chrome://extensions` and enable Developer mode.
2. Choose **Load unpacked** and select the repository's `chrome_extension/` directory.
3. Copy the extension ID shown by Chrome.
4. Register the Native Messaging host:

```bash
.venv/bin/python -m ubuntu_sky.browser_host --install <extension-id>
```

See [chrome_extension/README.md](chrome_extension/README.md) for status, permission and uninstall commands.

## Usage

```bash
spidey voice      # launch / wake SPIDEY and start a voice session
spidey open       # show the application window
spidey status     # inspect runtime readiness and capability state
spidey doctor     # run diagnostics without printing API keys
spidey mute       # toggle microphone mute
spidey stop       # emergency stop current work and flush audio
spidey resume     # explicitly resume after stop / pause
spidey settings   # open settings
spidey history    # open conversation history
spidey quit       # exit SPIDEY
```

Example instructions:

- “Open Calculator and work out 12 times 8.”
- “Switch back to the ChatGPT tab.”
- “Search YouTube for robotics basics.”
- “Copy this paragraph into the text editor, but don't send it.”

### Voice and interruption controls

- **Stop** cancels active work and releases held input. It does not silently restart.
- **Resume** explicitly allows work to continue after a stop.
- **Wait** or **pause** pauses the active task.
- Speaking over SPIDEY can interrupt its speech; task cancellation and task continuation are handled separately.

## Development

### Repository structure

```text
spidey/
├── assets/                  # screenshots, application icon and desktop entry
├── bin/                     # command-line launcher and browser host
├── chrome_extension/        # optional Chrome MV3 integration
├── gnome_extension/         # GNOME Shell top-panel extension
├── native/                  # C libei bridge
├── poc/                     # staged hardware / desktop acceptance proofs of concept
├── scripts/                 # installation helpers
├── tests/                   # Python and Node.js tests
├── ubuntu_sky/               # application, audio, AI, memory and desktop modules
├── .env.example
├── CHANGELOG.md
├── DEVELOPMENT.md
├── pyproject.toml
└── requirements.txt
```

### Run automated tests

```bash
# Python test suite (offscreen Qt avoids requiring an interactive UI for unit tests)
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q

# Chrome navigation-worker tests
node --test tests/navigation_worker.test.cjs
```

Some integration tests require a running GNOME session, an installed extension and the `spidey` command. Live Gemini, microphone, screen-capture and display-server acceptance tests require their respective local services and permissions.

### Rebuild the native libei bridge

When `native/sky_ei.c` changes:

```bash
gcc -O2 -Wall -Wextra -fPIC -shared native/sky_ei.c \
  -o native/libsky_ei.so \
  $(pkg-config --cflags --libs libei-1.0)
```

### Engineering notes

- [DEVELOPMENT.md](DEVELOPMENT.md) — module responsibilities, build instructions and compositor constraints.
- [CHANGELOG.md](CHANGELOG.md) — implementation phases, notable changes and recorded verification.
- [chrome_extension/README.md](chrome_extension/README.md) — Chrome bridge setup and permissions.

## Known limitations

- Wayland compositor restrictions can limit global shortcuts, window positioning, activation and some desktop-control behavior. Xorg currently offers the broadest integration path.
- Live model features depend on network access, provider availability, API quotas and provider-side billing.
- Screen understanding depends on explicit screen-sharing consent and the freshness of captured frames.
- The optional Chrome bridge requires manual extension installation and Native Messaging registration.
- SPIDEY is experimental; verify behavior on the target Ubuntu/GNOME version before relying on it for important tasks.

## Roadmap themes

The project is structured to continue improving:

- Display-server capability parity and clearer backend diagnostics.
- Stronger end-to-end testing across audio, screen capture and real desktop actions.
- More robust provider selection and local-first workflows.
- Better task observability, recovery and user-facing explanations of action outcomes.

## License and attribution

SPIDEY is distributed under the [MIT License](LICENSE).

“Spidey” is a nickname also used for a Marvel character. This project is independent and is not affiliated with or endorsed by Marvel or Disney.
