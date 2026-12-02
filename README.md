# Live Dictation

> **Speak naturally. Press stop. Let the words land.**

Live Dictation is a small, always-on-top voice panel for GNOME on Linux. It records your speech locally, then transcribes it when you stop. The finished text goes into the app you are using or an editable buffer.

![Live Dictation popup above an editor](assets/live-dictation.png)

## One shortcut. Three ways to capture.

| **Caret** | **Buffer** |
| :-- | :-- |
| The finished transcript appears at the active text cursor when you stop recording. | The finished transcript goes into an editable panel you can review and copy. |

Switch on **Meeting** when you want both sides of a call. It keeps the result in Buffer and labels turns from your microphone and computer output.

Switch destinations during a recording. The translucent GTK panel stays above your windows, shows a live audio meter, and keeps transcripts and recent audio in local history.

The panel opens at the top right of your primary monitor. Drag it elsewhere while it is open; switching between Caret and Buffer keeps that position.

**[Get started →](docs/SETUP.md)** · **[See how it works →](docs/ARCHITECTURE.md)**

## A few thoughtful controls

- **A little polish on your desktop.** A draggable, always-on-top GTK panel with translucent forest-green glass and a live audio meter that shows when the microphone hears you.
- **Speak at your own pace.** Recording continues through pauses. On longer takes, earlier parts are saved while you keep speaking, with a quiet progress cue in the panel. Stop whenever you like; the remaining speech is finished and delivered as one result.
- **Write where you want.** Paste into the active caret, or collect text in an editable buffer to review and copy. Switch destinations while recording.
- **Keep the music, or pause it.** Toggle automatic media pause for dictation; the app resumes only the players it paused.
- **Choose your edit.** Grammar fixes spelling and punctuation while keeping your wording. Format makes rambling speech clearer and more concise. Both use AI; Format leaves sending to you.
- **Choose when to press Enter.** Keep automatic Enter on, tap once for a single unsent draft, or tap twice to turn it off until you turn it back on. **“Hold”** keeps a draft when automatic Enter is on; **“boom”** sends when it is off.
- **Find it again.** Browse and copy past transcripts in the popup. Text and timing history stay on your machine; audio older than three days is cleared after dictation.
- **Capture a meeting.** Switch on **Meeting** to record your microphone and computer output separately. Longer speech sections are saved while you talk; a second pass merges speaker bleed into a cleaner transcript for Buffer and History while preserving the raw text. Local audio checkpoints protect an interrupted meeting.

For a full meeting transcript with named speakers and timestamps, use the [Gemini meeting workflow](docs/MEETINGS_WITH_GEMINI.md). It prepares short audio files and copyable prompts for manual upload, or transcribes them in the background when you add a Gemini API key.
