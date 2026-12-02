# Set up Live Dictation

Live Dictation is built and tested on Ubuntu with GNOME, GTK 3, and XWayland. The microphone is read through PulseAudio's `parec` command (also provided by PipeWire's PulseAudio compatibility layer). You need an Azure OpenAI resource with a `gpt-transcribe` file transcription deployment. Short recordings upload their completed audio when you stop; longer recordings send overlapping parts while you speak and the final part when you stop. Pauses do not end the recording. Credentials, recordings, and transcripts stay outside the Git clone.

## 1. Install the app

On Ubuntu, install the GTK introspection bindings and audio tools:

```bash
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0 pulseaudio-utils xdg-utils libglib2.0-bin ffmpeg xclip
git clone https://github.com/coodeex/live-dictation.git
cd live-dictation
```

No PyPI packages are required. `ffmpeg` compresses recordings that exceed the file endpoint's upload limit; the original WAV remains in local History for three days. On other distributions, install equivalent GTK 3, AT-SPI, PulseAudio client, and FFmpeg packages.

The optional **♫** toggle controls playing media through the desktop MPRIS interface. It needs a player that exposes MPRIS; no separate media-control command is required.

## 2. Configure Azure privately

Copy the safe example to your user config directory, **outside the repository**:

```bash
mkdir -p ~/.config/live-dictation
chmod 700 ~/.config/live-dictation
cp config.example.json ~/.config/live-dictation/config.json
chmod 600 ~/.config/live-dictation/config.json
${EDITOR:-nano} ~/.config/live-dictation/config.json
```

Set `azure_endpoint` to your Azure OpenAI resource URL and `deployment` to your `gpt-transcribe` deployment name. To use the optional **✦ Format** or **Grammar** mode, set `format_deployment` to a chat-completions deployment in the same Azure resource; both modes share it. The example points `api_key_file` at `~/.config/live-dictation/azure.env`. Create that file with user-only permissions and add one line, `AZURE_OPENAI_API_KEY=...`:

Meeting transcripts also use `format_deployment` for an optional cleanup pass that merges speaker bleed and keeps a separate raw transcript. Set `meeting_cleanup_enabled` to `false` to skip it. Meeting mode pins the current default microphone source at the start; set `meeting_microphone_source` to a specific PulseAudio/PipeWire source name if you want to use another microphone.

For optional Gemini API meeting transcription and a manual upload path with speaker labels and timestamps, see [Meeting transcripts with Gemini](MEETINGS_WITH_GEMINI.md). Its key is stored separately from Azure credentials.

```bash
install -m 600 /dev/null ~/.config/live-dictation/azure.env
${EDITOR:-nano} ~/.config/live-dictation/azure.env
```

Do not put the key in `config.example.json` or any file inside the clone. You can instead provide `AZURE_OPENAI_API_KEY` through the environment. Environment variables `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_DEPLOYMENT`, `AZURE_OPENAI_API_VERSION`, `AZURE_OPENAI_FORMAT_DEPLOYMENT`, `AZURE_OPENAI_FORMAT_API_VERSION`, `AZURE_OPENAI_KEY_FILE`, and `LIVE_DICTATION_CONFIG` override their corresponding config values.

Caret mode pastes completed text by default. `paste_shortcut` is `ctrl+v`; set it to `ctrl+shift+v` for a target that uses the terminal-style paste shortcut. The `ydotool_keymap` is only used by the original typing method. Leave it empty for an ordinary US key layout; on a Finnish layout, `"-": "/"` maps a dictated hyphen to the physical key that produces a hyphen during fallback typing.

## 3. Try it in a terminal

```bash
GDK_BACKEND=x11 python3 app.py
```

In another terminal, run `python3 client.py show`, then `python3 client.py toggle` to start and stop. `python3 client.py status` reports whether the microphone is running. The popup starts in the last selected destination; Caret is the default on a fresh install.

## 4. Run it at login

Create `~/.config/systemd/user/live-dictation.service` with the following unit. Replace both `/ABSOLUTE/PATH/TO/live-dictation` placeholders with your clone's absolute path:

```ini
[Unit]
Description=Live Dictation
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=simple
Environment=GDK_BACKEND=x11
ExecStart=/usr/bin/python3 /ABSOLUTE/PATH/TO/live-dictation/app.py
Restart=on-failure
RestartSec=2

[Install]
WantedBy=graphical-session.target
```

Then run:

```bash
systemctl --user daemon-reload
systemctl --user enable --now live-dictation.service
systemctl --user status live-dictation.service
```

The service follows the graphical session, so a new login starts it even when
the user systemd manager stays running across logouts. If you previously
enabled a version attached to `default.target`, run
`systemctl --user disable live-dictation.service` before the commands above to
replace its old enablement link.

In **GNOME Settings → Keyboard → Custom Shortcuts**, add a shortcut for `python3 /ABSOLUTE/PATH/TO/live-dictation/client.py toggle`. Choose F4 or another free key. The shortcut talks to the already-running user service; it does not start a second app process.

## 5. Optional Caret-mode focus helper

The GNOME Shell extension in [`extension/`](../extension/) remembers the app that had focus before dictation and can restore it when you select Caret. To install it on GNOME 42:

```bash
install -d ~/.local/share/gnome-shell/extensions/live-dictation@coodeex
cp extension/extension.js extension/metadata.json ~/.local/share/gnome-shell/extensions/live-dictation@coodeex/
```

Log out and back in, then run `gnome-extensions enable live-dictation@coodeex`. Other GNOME versions may require adapting the extension metadata or API. Without the extension, the app uses AT-SPI focus restoration where possible.

Caret mode sends a paste shortcut through `sudo -n ydotool key ctrl+v` after offering the transcript on the X11 clipboard. The **↵** button cycles On, Skip once, and Off; when Enter is sent, it uses `sudo -n ydotool key enter`. The original AT-SPI/`ydotool type` method remains available with `python3 client.py type`; switch back to paste with `python3 client.py paste`. The choice persists across restarts. These paths need `ydotool` and narrowly scoped, passwordless local permission for those commands. Buffer mode does not need them. Configure input injection according to your distribution's security model.

When F4 stops recording, the app saves the current text clipboard in memory. Before sending the paste shortcut, it checks with `xclip` that the X11 clipboard contains the new transcript. If that check fails, it keeps the transcript in Buffer without typing it and restores the previous text only if the clipboard still contains the dictation. After an attempted single paste, the transcript remains on the clipboard until you copy something else. This lets a busy target read the right text without an arbitrary restoration timer; the previous clipboard text can be recovered from a clipboard-history app. Other clipboard formats may be lost. A shortcut accepted by the input tool cannot prove that the target app pasted. If the shortcut times out after starting, the app reports an uncertain result and keeps the transcript in History instead of typing a possible duplicate.

Caret messages above 3,700 characters are pasted as separate pieces of at most
1,800 characters, with a short pause between pastes. This keeps each paste well
below the size that triggered an attachment in the observed chat editor.
Automatic Enter runs only after the last piece. For split messages, the final piece remains on the
clipboard; the complete message remains in History. If focus or the clipboard
changes between pieces, delivery stops rather than risk pasting into another app.

## Useful commands

| Action | Command |
| :-- | :-- |
| Show popup | `python3 client.py show` |
| Toggle recording | `python3 client.py toggle` |
| Inspect state | `python3 client.py status` |
| Select Buffer | `python3 client.py buffer` |
| Select Caret | `python3 client.py cursor` |
| Use fast Caret paste | `python3 client.py paste` |
| Restore original Caret typing | `python3 client.py type` |
| Inspect logs | `journalctl --user -u live-dictation.service -n 50 --no-pager` |

The `cursor` command is the internal name for the UI's **Caret** destination. See [How it works](ARCHITECTURE.md) for the recording, transcription, and history paths.

## Troubleshooting Caret paste

If dictation reaches History but nothing appears at the caret, first restart
the laptop and try a short recording again. A restart restored Caret paste
after a case where the clipboard held the correct text and manual Ctrl+V
worked, but the injected shortcut did not. If the problem persists after
restarting, check the service log and keyboard injection path before changing
the app.

## Develop alongside the daily app

Keep the checkout used by the systemd service as production. Create a separate
worktree for changes:

```bash
git worktree add --detach ../live-dictation-dev main
cd ../live-dictation-dev
./scripts/dev-app
```

In another terminal, use `./scripts/dev-client show`, `buffer`, `toggle`, or
`status`. The dev instance has its own socket, history, draft, and settings;
the F4 shortcut still controls production. Its header says **DEV** and uses a
charcoal-and-gray palette so the two windows are easy to tell apart. It shares
the private Azure configuration but
does not use the production GNOME focus helper. Test Caret mode in a scratch
editor rather than an active document.

After testing and committing changes in the dev worktree, run
`python3 scripts/release.py --tested`. The release command pushes the dev
commit to GitHub `main`, waits until production is idle and its popup has been
closed for three continuous seconds, then fast-forwards the production checkout
and restarts its user service. `--dry-run` checks prerequisites without changing
GitHub or production.
