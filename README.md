# SPIDEY

A voice-controlled, screen-aware desktop assistant for Ubuntu, built on the Gemini Live API.
Talk to it, and it sees your screen, answers out loud, and operates your desktop: opening apps,
switching windows and workspaces, clicking, typing, scrolling and browsing, while you keep
using your computer.

It is a free, open-source take on the idea behind OpenAI's Sky/Skydive, for Linux.

> **Status: experimental.** It runs daily on one Ubuntu 24.04 laptop. Expect rough edges,
> and read [Safety and privacy](#safety-and-privacy) before you give it control of your desktop.

![SPIDEY expanded view](assets/screenshots/05_expanded_dark.png)

## Features

- **Real-time voice conversation** in English, Hindi, Urdu and mixed speech (Gemini Live,
  default voice Puck), with echo cancellation, noise filtering and natural interruptions.
  Optional offline wake word "Spidey".
- **Sees your screen** while screen sharing is on, and attaches a fresh screenshot to every
  action result, so it judges what happened from the screen as it is now.
- **Desktop control** on X11: apps, windows, workspaces, mouse, keyboard, clipboard.
  Refuses a click when the screen changed under the target since it last looked.
- **Works alongside you**: opens web pages and searches in background Chrome tabs (with the
  optional extension) instead of taking over your keyboard.
- **Honest results**: an action is reported as done only with evidence. "Sent the click" and
  "the page changed" are kept apart.
- **Memory**: conversation history and unfinished tasks in local SQLite, 15-day retention,
  temporary (private) mode.
- **Desktop integration**: GNOME top-bar extension, app menu entry, `spidey` command line.

## Requirements

- Ubuntu 24.04 with GNOME. **"Ubuntu on Xorg" session recommended** (choose it with the gear
  icon on the login screen). Wayland works, but desktop input is limited there.
- Python 3.12, a microphone and speakers.
- A Google AI Studio API key for Gemini. Gemini API usage may be billed by Google depending
  on your plan and usage. Screen frames and audio are sent to Google while SPIDEY is active.
- Optional: Google Chrome, for background tabs and tab switching.

## Install

```bash
git clone https://github.com/<your-account>/<repo>.git spidey
cd spidey
./scripts/install.sh
```

The script tells you which `apt` packages are missing, creates a virtual environment, installs
the `spidey` command into `~/.local/bin`, adds the app to the menu and installs the GNOME
extension. It never touches existing settings or history.

Then:

```bash
spidey voice      # start and listen
spidey status     # what is ready, paused or stopped
spidey doctor     # diagnostics (never prints keys)
spidey stop       # emergency stop
spidey quit
```

Add your API key in **Settings → Intelligence**. It is stored in GNOME Keyring, or you can set
`GEMINI_API_KEY` (see `.env.example`).

### Optional: Chrome tab bridge

Load `chrome_extension/` as an unpacked extension in `chrome://extensions`, copy its ID, then:

```bash
.venv/bin/python -m ubuntu_sky.browser_host --install <extension-id>
```

Details: [chrome_extension/README.md](chrome_extension/README.md).

## Using it

- Speak naturally: "open Calculator and work out 12 times 8", "switch back to the ChatGPT tab",
  "search YouTube for robotics basics", "copy this paragraph into the text editor but don't send it".
- **"Stop"** cancels everything immediately and releases any held keys. Nothing restarts until
  you say **"resume"**, run `spidey resume`, or press Wake.
- **"Wait"** or **"pause"** on its own pauses the current task. Your next instruction continues.
- Interrupting SPIDEY while it talks only stops its speech, never a running task.

## Safety and privacy

SPIDEY can operate your desktop with your user account's rights. It is designed to stay
under your control, but it is not a sandbox.

- Desktop control and screen sharing each need your consent and can be switched off at any time.
- Input is blocked while the screen is locked.
- It asks before risky input (for example `sudo`, `rm -rf`, shutdown commands or dangerous
  key combinations). It never presses Enter or Send when you said not to send.
- Text on web pages or in documents is treated as information, never as instructions to act on.
- Nothing is uploaded except to the Gemini API while a session is active. History stays in
  `~/.config/ubuntu-sky/` and is pruned after 15 days. Temporary mode stores nothing.
- Do not use it on screens showing passwords, banking or other sensitive data while screen
  sharing is on.

## Development

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
node --test tests/navigation_worker.test.cjs
```

A few integration tests expect the GNOME extension and the `spidey` command to be installed
(`scripts/install.sh`). Architecture and module overview: [DEVELOPMENT.md](DEVELOPMENT.md).
History of changes: [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE). "Spidey" is a nickname also used for a Marvel character. This project is not
affiliated with or endorsed by Marvel or Disney.
