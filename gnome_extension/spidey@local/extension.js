import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

import {SpideyDesktopService} from './desktopService.js';

function getControlSocketPath() {
    const rt = GLib.get_user_runtime_dir();
    if (rt && rt.length > 0)
        return `${rt}/spidey/control.sock`;
    return `/tmp/spidey-runtime-${GLib.get_user_name()}/spidey/control.sock`;
}

const LEGACY_IPC_SOCKET_PATH = '/tmp/spidey-ubuntu-assistant-ipc';
// Used only when the `spidey` command is not installed. scripts/install.sh records the
// checkout location in ~/.config/ubuntu-sky/project_dir.
function fallbackRunSh() {
    try {
        const path = `${GLib.get_home_dir()}/.config/ubuntu-sky/project_dir`;
        const [ok, bytes] = GLib.file_get_contents(path);
        if (ok)
            return `${new TextDecoder().decode(bytes).trim()}/run.sh`;
    } catch (_err) {
    }
    return null;
}

const STATE_STYLE_CLASSES = [
    'spidey-state-offline',
    'spidey-state-idle',
    'spidey-state-listening',
    'spidey-state-speaking',
    'spidey-state-executing',
    'spidey-state-muted',
];

function getStateFilePath() {
    const rt = GLib.get_user_runtime_dir();
    if (rt && rt.length > 0)
        return `${rt}/spidey-state.json`;
    return `/tmp/spidey-state-${GLib.getenv('USER') || 'user'}.json`;
}

const SpideyPanelIndicator = GObject.registerClass(
class SpideyPanelIndicator extends PanelMenu.Button {
    _init(ext) {
        super._init(0.0, 'SPIDEY', false);
        this._ext = ext;
        this._iconsDir = ext.dir.get_child('icons');
        this._statePath = getStateFilePath();
        this._state = {running: false, state: 'offline', mic_muted: false, pid: null};
        this._monitor = null;
        this._livenessTimerId = 0;
        this._updatingSwitch = false;

        this.accessible_name = 'SPIDEY';

        const box = new St.BoxLayout({
            style_class: 'panel-status-menu-box spidey-panel-box',
        });

        this._icon = new St.Icon({
            style_class: 'system-status-icon spidey-panel-icon',
            icon_size: 16,
        });
        this._arrow = new St.Icon({
            icon_name: 'pan-down-symbolic',
            style_class: 'spidey-panel-arrow',
        });

        box.add_child(this._icon);
        box.add_child(this._arrow);
        this.add_child(box);

        this._buildMenu();
        this._applyVisualState();
        this._startStateMonitor();
    }

    _buildMenu() {
        this._statusItem = new PopupMenu.PopupMenuItem('SPIDEY · Offline', {
            reactive: false,
            can_focus: false,
        });
        this._statusItem.label.add_style_class_name('spidey-menu-status');
        this.menu.addMenuItem(this._statusItem);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._openItem = new PopupMenu.PopupMenuItem('Open SPIDEY');
        this._openItem.connect('activate', () => this._dispatchAction('open'));
        this.menu.addMenuItem(this._openItem);

        this._voiceItem = new PopupMenu.PopupMenuItem('Start voice conversation');
        this._voiceItem.connect('activate', () => this._dispatchAction('start_voice'));
        this.menu.addMenuItem(this._voiceItem);

        this._muteItem = new PopupMenu.PopupSwitchMenuItem('Mute microphone', false);
        this._muteItem.connect('toggled', (_item, state) => {
            if (this._updatingSwitch)
                return;
            if (!this._state.running || state !== Boolean(this._state.mic_muted))
                this._dispatchAction('toggle_mute');
        });
        this.menu.addMenuItem(this._muteItem);

        this._stopItem = new PopupMenu.PopupMenuItem('Stop current task');
        this._stopItem.connect('activate', () => this._dispatchAction('stop_task'));
        this.menu.addMenuItem(this._stopItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._historyItem = new PopupMenu.PopupMenuItem('Conversation history');
        this._historyItem.connect('activate', () => this._dispatchAction('history'));
        this.menu.addMenuItem(this._historyItem);

        this._settingsItem = new PopupMenu.PopupMenuItem('Settings');
        this._settingsItem.connect('activate', () => this._dispatchAction('settings'));
        this.menu.addMenuItem(this._settingsItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._quitItem = new PopupMenu.PopupMenuItem('Quit SPIDEY');
        this._quitItem.connect('activate', () => this._dispatchAction('quit'));
        this.menu.addMenuItem(this._quitItem);
    }

    vfunc_event(event) {
        if (event.type() === Clutter.EventType.BUTTON_PRESS && event.get_button() === 1) {
            const [ex] = event.get_coords();
            const [arrowX] = this._arrow.get_transformed_position();
            if (ex < arrowX - 2) {
                this._dispatchAction('open');
                return Clutter.EVENT_STOP;
            }
        }
        return super.vfunc_event(event);
    }

    _iconFileForState(stateName, muted) {
        if (muted && stateName !== 'offline' && stateName !== 'disconnected')
            return this._iconsDir.get_child('spidey-muted-symbolic.svg');

        const map = {
            offline: 'spidey-offline-symbolic.svg',
            disconnected: 'spidey-offline-symbolic.svg',
            listening: 'spidey-listening-symbolic.svg',
            speaking: 'spidey-speaking-symbolic.svg',
            executing: 'spidey-executing-symbolic.svg',
            thinking: 'spidey-executing-symbolic.svg',
            permission: 'spidey-executing-symbolic.svg',
            error: 'spidey-speaking-symbolic.svg',
        };
        const fname = map[stateName] || 'spidey-idle-symbolic.svg';
        return this._iconsDir.get_child(fname);
    }

    _applyVisualState() {
        const running = Boolean(this._state.running);
        const stateName = running ? (this._state.state || 'idle') : 'offline';
        const muted = Boolean(this._state.mic_muted);

        const iconFile = this._iconFileForState(stateName, muted);
        this._icon.gicon = new Gio.FileIcon({file: iconFile});

        for (const cls of STATE_STYLE_CLASSES)
            this._icon.remove_style_class_name(cls);

        if (!running || stateName === 'disconnected')
            this._icon.add_style_class_name('spidey-state-offline');
        else if (muted)
            this._icon.add_style_class_name('spidey-state-muted');
        else if (stateName === 'listening')
            this._icon.add_style_class_name('spidey-state-listening');
        else if (stateName === 'speaking' || stateName === 'error')
            this._icon.add_style_class_name('spidey-state-speaking');
        else if (stateName === 'executing' || stateName === 'thinking' || stateName === 'permission')
            this._icon.add_style_class_name('spidey-state-executing');
        else
            this._icon.add_style_class_name('spidey-state-idle');

        const labelMap = {
            offline: 'Offline',
            dormant: 'Dormant',
            idle: 'Ready',
            listening: 'Listening',
            speaking: 'Speaking',
            executing: 'Executing task',
            thinking: 'Thinking',
            permission: 'Confirmation needed',
            error: 'Error',
            disconnected: 'Disconnected',
        };
        const pretty = labelMap[stateName] || stateName;
        this._statusItem.label.text = muted && running
            ? `SPIDEY · ${pretty} (Muted)`
            : `SPIDEY · ${pretty}`;

        this._updatingSwitch = true;
        this._muteItem.setToggleState(muted);
        this._updatingSwitch = false;

        this._stopItem.setSensitive(running);
        this._quitItem.setSensitive(running);
    }

    _startStateMonitor() {
        this._readStateAsync();

        const file = Gio.File.new_for_path(this._statePath);
        try {
            this._monitor = file.monitor_file(Gio.FileMonitorFlags.NONE, null);
            this._monitor.connect('changed', (_mon, _f, _other, evType) => {
                if (
                    evType === Gio.FileMonitorEvent.CHANGED ||
                    evType === Gio.FileMonitorEvent.CREATED ||
                    evType === Gio.FileMonitorEvent.DELETED ||
                    evType === Gio.FileMonitorEvent.ATTRIBUTE_CHANGED
                ) {
                    this._readStateAsync();
                }
            });
        } catch (err) {
            console.warn(`[spidey@local] state monitor error: ${err?.message ?? err}`);
        }

        this._livenessTimerId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 3, () => {
            if (this._state.running && this._state.pid) {
                if (!GLib.file_test(`/proc/${this._state.pid}`, GLib.FileTest.EXISTS)) {
                    this._state = {running: false, state: 'offline', mic_muted: false, pid: null};
                    this._applyVisualState();
                }
            }
            return GLib.SOURCE_CONTINUE;
        });
    }

    _readStateAsync() {
        const file = Gio.File.new_for_path(this._statePath);
        if (!file.query_exists(null)) {
            this._state = {running: false, state: 'offline', mic_muted: false, pid: null};
            this._applyVisualState();
            return;
        }
        file.load_contents_async(null, (_src, res) => {
            try {
                const [ok, bytes] = file.load_contents_finish(res);
                if (!ok)
                    return;
                const txt = new TextDecoder().decode(bytes);
                const parsed = JSON.parse(txt);
                const pid = parsed.pid;
                const alive = Boolean(parsed.running) && pid && GLib.file_test(`/proc/${pid}`, GLib.FileTest.EXISTS);
                this._state = alive
                    ? parsed
                    : {running: false, state: 'offline', mic_muted: false, pid: null};
                this._applyVisualState();
            } catch (_e) {
                // Ignore transient partial read during atomic replace
            }
        });
    }

    _dispatchAction(action) {
        const ctrlPath = GLib.file_test(getControlSocketPath(), GLib.FileTest.EXISTS)
            ? getControlSocketPath()
            : (GLib.file_test(LEGACY_IPC_SOCKET_PATH, GLib.FileTest.EXISTS) ? LEGACY_IPC_SOCKET_PATH : null);

        if (!ctrlPath) {
            this._spawnFallback(action);
            return;
        }

        const client = new Gio.SocketClient();
        const addr = Gio.UnixSocketAddress.new(ctrlPath);
        client.connect_async(addr, null, (_src, res) => {
            try {
                const conn = client.connect_finish(res);
                const out = conn.get_output_stream();
                out.write_all(new TextEncoder().encode(action), null);
                out.flush(null);
                conn.close_async(GLib.PRIORITY_DEFAULT, null, null);
                GLib.timeout_add(GLib.PRIORITY_DEFAULT, 120, () => {
                    this._readStateAsync();
                    return GLib.SOURCE_REMOVE;
                });
            } catch (_err) {
                this._spawnFallback(action);
            }
        });
    }

    _spawnFallback(action) {
        if (action === 'stop_task' || action === 'quit')
            return;

        const flagMap = {
            open: '',
            start_voice: '--voice',
            toggle_mute: '--mute',
            history: '--history',
            settings: '--settings',
        };
        const flag = flagMap[action] ?? '';
        const cliBin = GLib.find_program_in_path('spidey') || `${GLib.get_home_dir()}/.local/bin/spidey`;

        let cmd;
        if (GLib.file_test(cliBin, GLib.FileTest.IS_EXECUTABLE)) {
            const subMap = {
                open: 'open',
                start_voice: 'voice',
                toggle_mute: 'mute',
                history: 'history',
                settings: 'settings',
            };
            cmd = `${GLib.shell_quote(cliBin)} ${subMap[action] || 'open'}`;
        } else {
            const runSh = fallbackRunSh();
            if (!runSh) {
                console.warn('[spidey@local] spidey command not found; run scripts/install.sh');
                return;
            }
            cmd = flag
                ? `${GLib.shell_quote(runSh)} ${flag}`
                : GLib.shell_quote(runSh);
        }

        try {
            GLib.spawn_command_line_async(cmd);
        } catch (err) {
            console.warn(`[spidey@local] failed to spawn SPIDEY: ${err?.message ?? err}`);
        }
    }

    destroy() {
        if (this._livenessTimerId) {
            GLib.source_remove(this._livenessTimerId);
            this._livenessTimerId = 0;
        }
        if (this._monitor) {
            this._monitor.cancel();
            this._monitor = null;
        }
        super.destroy();
    }
});

export default class SpideyTopPanelExtension extends Extension {
    enable() {
        this._desktopService = new SpideyDesktopService();
        this._indicator = new SpideyPanelIndicator(this);
        // Place immediately alongside Quick Settings (Wi-Fi, volume, battery) in top-right panel
        let pos = 0;
        const qs = Main.panel.statusArea?.quickSettings;
        if (qs && qs.container && Main.panel._rightBox) {
            const idx = Main.panel._rightBox.get_children().indexOf(qs.container);
            if (idx >= 0)
                pos = idx;
        }
        Main.panel.addToStatusArea(this.uuid, this._indicator, pos, 'right');
    }

    disable() {
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
        if (this._desktopService) {
            this._desktopService.destroy();
            this._desktopService = null;
        }
    }
}
