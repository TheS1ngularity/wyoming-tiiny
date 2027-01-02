# Changelog

## 0.3.1

- Runs on Python 3.15 instead of 3.12.
- The recording for a cloned voice can still be a 24-bit WAV file. A 32-bit floating-point one is refused with a clear
  message in the log. A recording that can't be used never stops the app from starting.

## 0.3.0

- Change the voice by asking: say *"change your voice to a deep, calm voice"* and the assistant speaks with a voice
  made from that description, whichever voice is picked in Home Assistant, until you say *"go back to your normal
  voice"*. It needs a voice-design model on the Tiiny, the new setting **Model for voices you ask for** and a Home
  Assistant script (see the Documentation tab). The voice is kept across restarts.
- If the model can't make a voice from a description, the next answer says so instead, once, in the normal voice.
- A voice model that keeps talking is stopped: one made 77 seconds of audio for a one-line sentence. Each request's
  audio now ends after 5 seconds plus 0.3 seconds per character, far more than normal speech needs.

## 0.2.0

- Speech is sent to the Tiiny a whole answer at a time, so the voice no longer restarts (with a long pause and a new
  melody) in every sentence. The audio is streamed: it starts playing about a second after the answer is sent, while
  the rest is still being made. Very long answers go as a few requests, cut between sentences.
- Long silences in the speech are shortened, so there are no more gaps of over a second between sentences.
- Two new settings: **Send speech** (*answer*, the default, or *sentence* for the old way, one sentence at a time)
  and **Longest silence** (0.5 seconds by default; 0 keeps the silences). **Pause between sentences** now only
  applies with *sentence*.
- If the Tiiny stops part-way through an answer, the assistant reports an error instead of trying again, because
  part of the answer has already played.

## 0.1.1

- Kokoro and VibeVoice now offer all their voices in Home Assistant's voice list. Before, each showed only a
  "Default voice", and VibeVoice played music because it was given no voice.
- OmniVoice is offered only as *Your described voice* (it has no built-in voices), so it needs a **Voice
  description** in the settings.

## 0.1.0

- First release: speech to text and streaming text to speech on a Tiiny, through the Tiiny Control Panel's gateway
  or the Tiiny itself.
- Voices: every built-in speaker, a voice described in words, and a voice cloned from a recording.
- Handles known Tiiny behaviour: retries failed speech, adds the sentence ending some voice models need, drops a
  language hint when the speech-recognition model refuses it, and falls back to the model's own voice for an unknown
  speaker.
- Announces itself to Home Assistant, which then offers to add it.
- Robust when the Tiiny is slow or away: quick model-list timeout, the last voice list is kept, requests to a model
  are queued, an error ends the request cleanly, and a request gives up after two minutes at most (one minute
  waiting its turn, one minute for the Tiiny to answer).
- Safe on an open network port: recordings longer than 60 seconds and unusual audio formats are refused, only the
  first 5,000 characters of an answer are spoken, and a voice can only choose one of the Tiiny's speech models.
- The API key is never shown in the log or in an error. A key pasted with a stray space or line break still works;
  a key with characters a key can't have gets a clear message instead of a crash.
- Sentences split correctly for Chinese/Japanese, times like "7 a.m.", numbered lists and long text without full
  stops. The cloned-voice recording is converted to 24 kHz mono and cut to 20 s.
