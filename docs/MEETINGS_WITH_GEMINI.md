# Meeting transcripts with Gemini

Meeting mode records the microphone and computer output in separate local WAV files. It also saves shorter speech sections as recovery checkpoints. After a completed meeting, Live Dictation prepares numbered stereo MP3 files in `~/.local/share/live-dictation/history/SESSION/gemini/`. The left channel is the microphone; the right channel is computer output. Each file is at most 20 minutes and overlaps the next by 30 seconds. This stays below Gemini's 30-minute limit for timestamped speaker diarization and the requested 40-minute file ceiling.

The existing Azure transcript remains in `transcript.txt`; the optional Azure cleanup remains in `meeting-clean.txt`. Gemini creates `meeting-gemini.txt` without replacing either. Once complete, History prefers the Gemini transcript.

## Automatic Gemini API path

Add a Gemini API key from [Google AI Studio](https://aistudio.google.com/api-keys) to a **private file outside the clone**:

```bash
install -d -m 700 ~/.config/live-dictation
install -m 600 /dev/null ~/.config/live-dictation/gemini.env
${EDITOR:-nano} ~/.config/live-dictation/gemini.env
```

Put `GEMINI_API_KEY=your-key` in that file. `GEMINI_API_KEY` in the service environment also works. The desktop app then sends each prepared part to the Gemini transcription API in the background after you stop a meeting, saves each response locally, and assembles a timestamped transcript. Files uploaded through the API are deleted from Google's File API after each part. Its 20-minute part size also gives the transcription API a margin under the 30-minute diarization limit. This path uses the `gemini-3.5-transcribe` model and adds Gemini API charges to any Azure meeting transcription already enabled.

To process an existing meeting, or resume after a transient API error:

```bash
python3 scripts/gemini-meeting transcribe latest
```

The command skips parts whose complete text was already saved. Check `python3 scripts/gemini-meeting status latest` for progress. `--force` requests every part again and incurs new API usage. If Gemini stops before the end of a part, the command flags possible truncation rather than presenting an apparently complete result.

## Manual Gemini path

This path works without an API key and matches the upload-and-prompt workflow:

```bash
python3 scripts/gemini-meeting prepare latest
```

Open the printed `gemini/` directory. Upload `part-01.mp3` to Gemini, paste `part-01-prompt.txt`, and save its complete response as `part-01.txt` in the same directory. Repeat for each numbered part. The prompt asks for every word in Finnish or English as spoken, speaker separation, approximate `[MM:SS]` timestamps relative to that file, and one copy of speech that echoes from the laptop speakers into the microphone. Do not combine multiple files into one response.

Then run:

```bash
python3 scripts/gemini-meeting merge latest
```

The result is `meeting-gemini.txt` with timestamps measured from the start of the whole meeting. The 30-second overlaps are represented once. Inspect `gemini/speaker-review.txt` for the speaker IDs found in each part. Speaker numbers can change between uploads; no automatic system should assume that “Speaker 1” in one file is the same person in the next. To name them, edit the private `gemini/speaker-map.json`, for example:

```json
{
  "part-01": {"Speaker 1": "Juha", "Speaker 2": "Guest"},
  "part-02": {"Speaker 1": "Guest", "Speaker 2": "Juha"}
}
```

Run `merge` again after editing the map. Unmapped speakers keep a part-specific label so different people are never silently combined.

The audio files, text, and speaker map live only in local History and are ignored by Git. Original WAV and exported MP3 files older than three days are removed by the app's regular background audio cleanup; the transcripts stay. Prepare and upload an older meeting before that audio expires.

Google's [transcription guide](https://aistudio.google.com/docs/transcribe) documents multilingual recognition, speaker labels, word timestamps, and the 30-minute limit for diarization with timestamps. Speaker separation, echo removal, and exact word timing can still be imperfect, especially with overlapping voices. Review the merged text against the audio before relying on quotations.
