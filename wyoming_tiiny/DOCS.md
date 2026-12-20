# Wyoming Tiiny

Lets Home Assistant's voice assistants listen and speak with the models on your **Tiiny AI** device, through the
Wyoming protocol. Together with a conversation agent on the Tiiny, the whole voice pipeline runs on it: what you say,
what the assistant thinks and how it answers.

- **Speech to text** with any speech-recognition model the Tiiny has loaded (Qwen3-ASR, Whisper, Parakeet, ...).
- **Text to speech** with any voice model (Qwen3-TTS, Kokoro, Supertonic, MOSS-TTS, ...): their built-in speakers,
  a voice you **describe in words**, or **your own voice cloned** from a short recording.
- **Natural speech**: the whole answer goes to the Tiiny at once, so the voice flows from one sentence to the next,
  and its audio plays while the rest is still being made. Long silences are shortened.

## Before you start

1. On the Tiiny, download and load one speech-recognition model and one text-to-speech model next to your chat model.
   In the Tiiny Control Panel, add them to the models loaded after unlock, so they're ready after a restart.
2. **With the Tiiny Control Panel (recommended):** under Integrations, add an app named "Wyoming Tiiny", allow
   **Speech recognition and text to speech**, and copy its key. Keep "Tiiny address" at `http://172.30.32.1:8766`.
   The panel unlocks the Tiiny after a restart and can load the models when they're asked for.
   **Without the panel:** use `http://<the Tiiny's IP address>` and the key TiinyOS shows. The Tiiny never loads a
   model by itself, so keep the speech models loaded.

## Set up

1. Paste the key into **API key** on the Configuration tab and start the app. The log lists the speech models found.
2. Home Assistant offers the new Wyoming service under **Settings > Devices & services > Discovered**. Add it.
3. **Settings > Voice assistants**, open your assistant, and set **Speech-to-text** to *tiiny-stt* and
   **Text-to-speech** to *tiiny-tts*. Pick a **Voice** from the list.
4. Try it from the assistant's "Try" button or a Voice PE.

If a newly loaded model's voices don't show up in the list, reload the Wyoming integration (its menu > Reload).

## Your own voice

- **Described voice** (voice-design models, e.g. Qwen3-TTS VoiceDesign): write the voice into **Voice description**,
  e.g. *a warm Irish man in his forties, relaxed and friendly*. The voice list then has *Your described voice*.
- **Cloned voice** (cloning models, e.g. Qwen3-TTS Base): record 5-20 s of clear speech as a WAV file, put it in
  this app's folder (`/addon_configs/<this app>/`, e.g. with the Studio Code Server or Samba app), give its file name
  in **Recording to clone** and type exactly what is said in **Transcript of the recording**. Restart the app. The
  voice list then has *Your cloned voice*.
- **Speaking style** (*cheerful*, *deadpan*, ...) is added to the described and the cloned voice.

Only clone voices you have the right to use.

## How the answer is spoken

- **Send speech** *answer* (the default): when the assistant has finished writing its answer, the whole answer goes
  to the Tiiny in one request, and the audio starts playing about a second later, while the rest is still being
  made. The Tiiny's voices restart their melody (and pause) at the start of every request, so one request per
  answer sounds much more natural than one per sentence. An answer longer than 1,500 characters goes as a few
  requests, cut between sentences.
- **Send speech** *sentence*: each sentence goes as soon as the assistant has written it, as before version 0.2.0.
  A long answer starts playing sooner, but the voice restarts in every sentence. **Pause between sentences** only
  applies here; with *answer* the voice makes its own pauses.
- **Longest silence** (0.5 s by default): the Tiiny's voices leave pauses of over a second, for example between
  sentences. Any silence longer than this, at the start, in the middle or at the end, is shortened to it. Set 0 to
  keep them.

## Good to know

- The Tiiny answers one request at a time per model, and models share its processor. If other apps use the Tiiny
  heavily while you talk, the assistant answers more slowly.
- If the Tiiny is off, restarting or locked, the voice assistant can't listen. Keep a second assistant with another
  speech-to-text engine if you want a fallback.
- Speech to text starts when you stop talking (the Tiiny doesn't transcribe while you speak). For short commands
  that's fine.
- Requests to one model are queued, because the Tiiny handles one at a time. If the Tiiny hangs, a request gives up
  after two minutes at most: up to one minute waiting its turn, then up to one minute for the Tiiny to answer. A
  spoken answer is usually one such request (with *sentence*, each sentence is one).
- If the Tiiny fails before any audio has played, the request is tried again. If it fails part-way through an
  answer, what was said stays said and the assistant reports an error.
- A recording longer than 60 seconds is refused, and only the first 5,000 characters of an answer are spoken.
- Set **Log level** to *debug* to see each request, what was heard and how long it took. At *info* the log doesn't
  contain what you said.
