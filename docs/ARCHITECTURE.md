# How Live Dictation works

```text
Shortcut / button → client.py → local Unix socket → GTK app
                                               │
Microphone (parec, 24 kHz PCM) → local audio.wav
                                               │ during recording and after F4
                                               ▼
                              Azure file transcription
                                               │ completed text only
                                               ▼
                               Caret target or editable Buffer
                                               │
                                               ▼
                              Local audio + transcript history
```

## The desktop process

`app.py` owns the GTK 3 popup and a user-only Unix socket under `XDG_RUNTIME_DIR`. `client.py` sends commands to that process, so the shortcut does not create duplicate recorders. The popup uses XWayland's always-on-top window state and can be dragged by its title area.

The yellow-hover **×** closes the popup without stopping the background service, so F4 can open it again. If recording is in progress, closing the popup cancels that recording first.

GTK widgets are updated on the GTK thread. Microphone capture runs in a worker thread and writes a local WAV while the audio meter observes the same PCM chunks. F4 stops recording; silence does not stop it. The Cancel button appears only during recording and stops capture without inserting text. The popup stays open and returns to Ready after cancellation; cancelled audio remains in History until its three-day expiry. Short recordings are sent to Azure after F4; longer recordings begin transcription during capture. The worker sends the final transcript back to GTK through `GLib.idle_add`.

## Two destinations

**Caret** pastes the completed transcript into the original focused field by default. At F4, the app snapshots the current text clipboard while Azure transcribes. Under the popup's XWayland backend, GTK offers the completed text on the X11 clipboard, then `xclip` verifies the exact text without changing focus. The app sends `ydotool key ctrl+v` for each paste. A short transcript stays on the clipboard after an attempted paste, because the shortcut exiting does not prove the target has read it; a split paste leaves its final piece there. This avoids restoring an older link before a busy target handles Ctrl+V. If the paste is aborted before the shortcut, the old text is restored only when the clipboard still contains the dictation. A successful paste replaces the previous active clipboard text; a clipboard-history app can recover it. The original AT-SPI/`ydotool type` method remains available through `client.py type`; `client.py paste` switches back. If target focus changes or clipboard verification fails, the transcript is placed in Buffer and the popup stays open for copying. A failed paste never falls back to typing a long transcript.

For recordings shorter than 0:50, the app transcribes the completed WAV as before. At 0:50 it saves and transcribes 0:00–0:40 while recording continues. At 1:30 it does 0:20–1:10, at 2:30 it does 0:50–2:10, then repeats every minute with overlapping audio on each side of the minute boundary. Completed parts are saved under the session's `segments/` folder, and the popup quietly shows how many have been saved. At stop, only the remaining tail is sent. Matching words in the overlapping audio join the text; if a part fails or a spoken join is uncertain, the complete WAV is transcribed instead. If the complete pass is also missing substantial text, the app keeps the saved parts, pastes them for review, and does not press Enter automatically. The full audio remains in History until its three-day expiry.

The **✦ Format** toggle persists between sessions. Saying **format** as the final word also formats that one dictation. After transcription, the app sends the cue-free text to the configured Azure chat deployment with a short instruction to improve clarity and grammar while keeping the speaker's wording and meaning. A formatted dictation never presses Enter automatically, including when the **↵** toggle or a spoken send cue is present. If formatting fails, the original wording is delivered without Enter and the popup stays open with an error. History keeps the raw Azure result in `transcript.txt` and the revised result, when available, in `formatted.txt`.

The **Grammar** toggle (proofread-lines icon) uses the same chat deployment with a lighter instruction: keep the full wording, correct grammar and spelling, add suitable line breaks, capitalize sentence starts, “I,” and people's names, and lowercase product and provider names except at sentence starts. Grammar and Format toggles are mutually exclusive; a final spoken **format** overrides Grammar for that dictation. Grammar follows the normal Enter setting and spoken send cues after a successful correction. If grammar correction fails, the original wording remains available for review and Enter is not pressed. History keeps the corrected result in `grammar.txt`, when available, alongside the raw transcript.

Before displaying or delivering text, a literal `+` between two ASCII letters is changed to a space (for example, `speech+to+text` becomes `speech to text`). The raw Azure transcript remains unchanged in `transcript.txt` for diagnosis. This text cleanup is separate from the `ydotool` keymap, which corrects characters produced by a non-US keyboard layout during fallback typing.

The hardcoded `WORD_CORRECTIONS` map in `app.py` also replaces whole-word recognition mistakes before delivery and in the History viewer. It currently maps `Klarvo` to `Clarvo`, regardless of case. Add another misspelling and preferred spelling there when a repeated error is confirmed. Raw transcripts on disk stay untouched.

The small **↵** button is off by default and cycles **On → Skip once → Off → On**. On is bright green and presses Enter after successful Caret insertion when the original target still has focus. Skip once is a dimmer green: it leaves the current dictation as a draft, then returns to On after delivery. A cancelled or failed dictation does not consume Skip once. Off stays off across dictations and app restarts; On also persists, while Skip once is intentionally temporary. The target application decides whether Enter sends the message or inserts a line break. Buffer mode never presses Enter.

In Caret mode, ending a dictation with **YOLO** or **boom** also presses Enter after successful insertion, even if **↵** is Off. Skip once overrides spoken send cues so that its one message remains a draft. Case and trailing punctuation do not matter. The cue is removed from the text delivered to the target (or Buffer if delivery falls back), while the exact Azure transcript stays in History. Buffer mode does not press Enter.

When **↵** is On or Skip once, a final **hold** is removed from the text and Enter is not pressed. With **↵** Off, “hold” stays ordinary dictated text. A dictation containing only “hold” leaves the current draft untouched.

The **♫** toggle is also off by default and persists between sessions. When recording starts, it pauses MPRIS players that are currently playing and remembers which player instances it paused. It resumes only those same instances after microphone capture stops, including when the recording is cancelled or capture fails. Turning the toggle on during recording pauses music then; turning it off resumes music it paused.

**Buffer** appends the completed transcript to the GTK text editor. You can edit the result, copy it from the icon in the editor, or clear it after confirmation. The destination selected when transcription finishes receives the text. The popup shows recording time beside the waveform. After F4, it shows transcription time and then delivery time as a third number. Caret mode keeps the popup open through delivery and shows all three final times for three seconds before closing; Buffer mode leaves them visible for review and copying.

The **History** button expands the popup into a transcript browser. It shows ten sessions per page, newest first, with each session's start time, recording duration, transcription duration, delivery duration, and the first 100 characters of the transcript. Each card can expand to show the full text or copy it; **Back** returns to dictation. Older sessions show the previously recorded processing duration instead of the new split timings. History is available while dictation is idle.

An optional GNOME Shell [focus helper](../extension/) remembers and restores the original app window for Caret mode. The shell extension does not bind the recording shortcut; your desktop's custom keyboard shortcut launches `client.py toggle`.

## What stays on disk

Runtime data lives in `~/.local/share/live-dictation/`, outside the Git clone:

| Path | Purpose |
| :-- | :-- |
| `settings.json` | Last selected destination and persistent Enter setting; Skip once is not saved |
| `buffer-draft.txt` | Editable buffer between restarts |
| `timings.jsonl` | Append-only recording, transcription, optional Format or Grammar, Azure request, delivery, paste, AT-SPI, and typing fallback durations, plus delivery method and result |
| `history/<timestamp-id>/audio.wav` | Recorded microphone audio, retained for three days |
| `history/<timestamp-id>/speaker.wav` | Meeting mode's separate computer-output audio, retained for three days |
| `history/<timestamp-id>/transcript.partial.txt` | Meeting sections transcribed during recording |
| `history/<timestamp-id>/*.recovered.wav` | Playable tracks rebuilt from checkpoints after an interrupted meeting |
| `history/<timestamp-id>/transcript.txt` | Exact finalized transcript |
| `history/<timestamp-id>/segments/*.wav` and `*.txt` | Segment audio (three days) and recognized text (retained) |
| `history/<timestamp-id>/segments-unjoined.txt` | Conservative recovery text when a join needs review |
| `history/<timestamp-id>/formatted.txt` | Revised text when Format succeeded |
| `history/<timestamp-id>/grammar.txt` | Corrected text when Grammar succeeded |
| `history/<timestamp-id>/events.jsonl` | Session and final transcription events |
| `history/<timestamp-id>/metadata.json` | Session time, endpoint, model, and result |

After a dictation finishes, an idle callback starts audio cleanup on a background thread. It removes WAV and MP3 files older than three days from session folders and their `segments/` subfolders, at most once per hour while the app runs. Active recording files, transcripts, segment text, metadata, events, timing logs, and session folders are retained. The app does not need a cron job. The data directory and files are created with user-only permissions. The API key is read from the process environment or a private file named in `~/.config/live-dictation/config.json`; its value is not written to history.

For recordings shorter than 0:50, audio is sent to your configured Azure OpenAI resource after recording stops. For longer recordings, completed parts are sent while you continue speaking, and the last part is sent when you stop. The file endpoint accepts up to 25 MB per request. For a long full-audio fallback, the app creates a temporary compressed MP3 for upload. The finalized wording is preserved in `transcript.txt`.

## Meeting mode

The Meeting toggle changes the recording path, leaving ordinary Caret and Buffer dictation alone. Meeting mode selects Buffer, disables automatic Enter and AI rewriting, and never pastes into another application. It does not pause media playback.

At the start, the app resolves the PulseAudio/PipeWire monitor for the default output sink and the current microphone source. It rejects a monitor as the microphone, then pins two `parec` streams explicitly at 24 kHz mono: the microphone in `audio.wav` and the output monitor in `speaker.wav`. While recording, it checks their actual capture routes every three seconds and moves a stream back if the sound server reroutes it. The selected sources and any route repairs are recorded in private metadata and events. Both audio tracks follow the same three-day retention rule. Text and timing metadata remain in History.

During recording, each track is collected into larger speech sections. A section is saved at a quiet gap after about 60 seconds, forced at 90 seconds of continuous speech, or saved sooner after 15 seconds of silence. Each section is saved as a valid WAV before it is sent to the configured Azure transcription deployment. This reduces the number of files and API calls in long meetings; audio-minute pricing still depends on the amount of audio sent. Requests are paced across both tracks, and a rate limit is retried after Azure's requested delay. Returned text is synced to disk immediately in `segments/` and incorporated into `transcript.partial.txt`. The final unfinished section is sent when recording stops. The raw transcript sorts sections by approximate start time, using `You` for microphone audio and `Others` for computer output, with `[mm:ss]` markers. If retries fail, the raw transcript marks that section for review and its audio remains in History.

When a chat deployment is configured, the app also merges short windows of both saved ASR drafts into a readable `meeting-clean.txt`, which is shown in Buffer and History. It removes repeated speech caused by laptop speaker echo and keeps `transcript.txt` unchanged. Successful windows are cached under `clean-parts/`, so an interrupted cleanup can resume. If the two WAV tracks contain exactly the same digital audio, their speaker labels cannot be trusted; those ranges are marked `Unattributed` in the clean transcript. Set `meeting_cleanup_enabled` to `false` to skip this pass. This optional pass makes additional chat API requests, but does not retranscribe the meeting audio.

In parallel, each source is saved as separate, complete 10-second WAV checkpoints in `segments/`. The files are synced to disk and cover the unfinished tail that has not become a speech turn yet. A clean stop closes the full `audio.wav` and `speaker.wav` files, then removes the duplicate checkpoints in the background. After an interrupted meeting, startup reconstructs playable `audio.recovered.wav` and `speaker.recovered.wav` from the checkpoints and lists the saved partial transcript in History with an interruption note. It makes **no Azure request during recovery**, so a request that was in flight when the computer stopped is not billed again automatically. The last incomplete checkpoint interval may still be missing after a sudden power loss.

Sending each completed section during capture does not add an overlapping upload during a normal meeting. An intentionally cancelled meeting may already have used Azure for sections completed before cancellation.

`Others` denotes an audio source, not an identified individual. Multiple remote participants, simultaneous speech, microphone echo from speakers, and output-device changes during a meeting can limit the accuracy of the order or source labels. The active output device is selected at recording start. The optional `meeting_microphone_source` config value pins a specific PulseAudio/PipeWire microphone source; when left empty, the current default source is pinned at the start of each meeting.
