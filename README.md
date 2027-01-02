# Wyoming Tiiny

[![Test](https://github.com/TheS1ngularity/wyoming-tiiny/actions/workflows/test.yml/badge.svg)](https://github.com/TheS1ngularity/wyoming-tiiny/actions/workflows/test.yml)

Run Home Assistant's voice assistant **speech to text** and **text to speech** on a [Tiiny AI](https://tiiny.ai)
Pocket Lab, through the [Wyoming protocol](https://github.com/rhasspy/wyoming). Add a conversation agent on the Tiiny
too, and the whole voice pipeline runs on the Tiiny, with nothing sent to the cloud.

- Uses any speech-recognition model loaded on the Tiiny (Qwen3-ASR, Whisper, Parakeet, ...) and any voice model
  (Qwen3-TTS, Kokoro, Supertonic, MOSS-TTS, ...).
- Every built-in speaker appears in Home Assistant's voice list. You can also add a voice **described in words**, or
  **your own voice cloned** from a short recording.
- **Change the voice by asking**: "change your voice to a deep, calm voice" switches to a voice made from that
  description (with a voice-design model and a small Home Assistant script), until you ask for the normal voice.
- Sends the whole answer to the Tiiny in one request, so the voice flows from sentence to sentence, and streams the
  audio back, so a Voice PE starts talking about a second later, while the rest is still being made.
- Deals with known Tiiny behaviour:
  - queues requests per model;
  - retries failed speech requests;
  - restarts the voice's melody in every request (hence one request per answer);
  - shortens the long silences its voices leave between sentences;
  - adds the sentence ending some voice models need;
  - drops the language hint for models that refuse it;
  - falls back to the model's own voice for an unknown speaker;
  - stops a voice that keeps talking far longer than the text needs.

Community project, not affiliated with Tiiny AI.

## How it fits together

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/architecture-dark.png">
  <img src="docs/diagrams/architecture-light.png" width="100%"
       alt="Voice satellites send audio to Home Assistant. On the same Home Assistant box, Home Assistant talks over the Wyoming protocol (TCP 10300) to the Wyoming Tiiny app. The app sends speech requests to the Tiiny Control Panel gateway on port 8766, which unlocks the Tiiny and loads models, or optionally straight to the Tiiny on port 80. The gateway forwards them to the speech-recognition and voice models on the Tiiny AI Pocket Lab. Home Assistant's conversation agent reaches the chat model through the same gateway, without passing through Wyoming Tiiny.">
</picture>

<details>
<summary>What happens during one voice command</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/voice-command-dark.png">
  <img src="docs/diagrams/voice-command-light.png" width="100%"
       alt="One voice command, step by step: the Voice PE streams microphone audio to Home Assistant. Home Assistant sends it to Wyoming Tiiny, which posts one WAV to /v1/audio/transcriptions and returns the transcript. Home Assistant's conversation agent asks the chat model through the gateway and the answer streams back. Home Assistant passes the answer to Wyoming Tiiny as it is written and ends with synthesize-stop. Wyoming Tiiny then posts the whole answer to /v1/audio/speech in one streamed request, passes the audio on as the WAV arrives in pieces, with silences over 0.5 s shortened, and the Voice PE plays it while the rest is still being made. It ends with synthesize-stopped. Answers over 1,500 characters go as a few requests, and the Send speech setting can keep one request per sentence.">
</picture>

</details>

**Why a gateway?** The Tiiny serves its models over an OpenAI-style API. Wyoming Tiiny can call the Tiiny directly,
but it works best through the gateway of the
[Tiiny Control Panel for Home Assistant](https://github.com/TheS1ngularity/TiinyControlPanel-HA), a second app that
runs on the Home Assistant box next to this one. The gateway gives each app its own key and permissions, unlocks the
Tiiny after a restart, and loads a model when a request needs it. The Tiiny itself never loads a model on its own.

## Before you start

You need:

- A Tiiny AI Pocket Lab on your network.
- One **speech-recognition** model and one **voice (text-to-speech)** model, downloaded from the Tiiny Model Store.
  They must fit next to your chat model.
- Home Assistant OS or Supervised, to install it as an app. Any other setup can run the Docker image (see below).
- Recommended: the Tiiny Control Panel app, version with the gateway (port 8766).

## Install as a Home Assistant app

### 1. Prepare the Tiiny

1. Load your speech-recognition and voice models on the Tiiny.
2. With the Tiiny Control Panel:
   1. Add both models to **the models loaded after unlock**, so voice works right after the Tiiny restarts.
   2. Under **Integrations**, add an app named `Wyoming Tiiny` and allow **Speech recognition and text to speech**.
   3. Copy the key it shows. It is shown only once.

   Without the panel, note the Tiiny's IP address and the API key TiinyOS shows.

### 2. Install the app

1. Click this button, or in Home Assistant go to **Settings > Apps > App store > ⋮ > Repositories** and add
   `https://github.com/TheS1ngularity/wyoming-tiiny`:

   [![Add repository](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FTheS1ngularity%2Fwyoming-tiiny)

2. Find **Wyoming Tiiny** in the store and click **Install**.

### 3. Configure and start it

1. Open the app's **Configuration** tab and paste the key into **API key**.
2. Leave **Tiiny address** at `http://172.30.32.1:8766` if you use the Control Panel. Otherwise enter
   `http://<the Tiiny's IP address>`.
3. If your assistant doesn't speak English, add its language code (e.g. `de`) to **Languages offered**.
4. **Save**, then start the app on the **Info** tab.
5. Open the **Log** tab. You should see lines like these:

   ```
   Speech models: Qwen3-ASR-1.7B (asr), Qwen3-TTS-12Hz-1.7B-CustomVoice (tts)
   Using for speech to text: Qwen/Qwen3-ASR-1.7B
   Announced to Home Assistant at tcp://<app host name>:10300
   ```

### 4. Add it to Home Assistant

1. Go to **Settings > Devices & services**. Under **Discovered**, *Wyoming Protocol* offers **Wyoming Tiiny**. Click
   **Add** and confirm.
2. If nothing is discovered after a minute, restart the app once.

### 5. Use it in a voice assistant

1. **Settings > Voice assistants**, then open your assistant. You can also make a new one to test with.
2. Set **Speech-to-text** to *tiiny-stt*.
3. Set **Text-to-speech** to *tiiny-tts* and pick a **Voice**. Each voice is named after its speaker and model, e.g.
   *Vivian (Qwen3-TTS-12Hz-1.7B-CustomVoice)*.
4. Click **Try voice**, then use the assistant's **⋮ > Debug** to see what was heard and how long each step took.
5. For a Voice PE: open its device page and set **Assistant** to this assistant.

Tip: switch speech to text first and keep your current text to speech for a few days. Switch text to speech once
you're happy with it.

## Your own voice

All of these are set on the app's **Configuration** tab. After changing them, restart the app and reload the
Wyoming integration, so the new voice appears in the list.

| You want | Model needed | What to set | Voice to pick |
|---|---|---|---|
| A built-in speaker | e.g. Qwen3-TTS CustomVoice, Supertonic, MOSS-TTS | nothing | *the speaker's name* |
| A voice described in words | e.g. Qwen3-TTS VoiceDesign | **Voice description**, e.g. *a warm Irish man in his forties, relaxed and friendly* | *Your described voice* |
| Your own voice | e.g. Qwen3-TTS Base | **Recording to clone** and **Transcript of the recording** | *Your cloned voice* |
| A speaking style | described or cloned voice | **Speaking style**, e.g. *cheerful, a little sarcastic* | (applies to those voices) |

To clone a voice:

1. Record 5-20 s of clear speech with no music or background noise, and save it as a 16-bit or 24-bit PCM WAV file
   (32-bit floating point doesn't work).
2. Copy it into the app's own folder, `/addon_configs/<id>_wyoming_tiiny/`. The Studio Code Server or Samba app can
   reach that folder.
3. Enter the file name (e.g. `my_voice.wav`) and exactly what is said in it.

Only clone voices you have permission to use.

## Run with Docker

For Home Assistant installs without apps, or to run it on another machine.

```bash
git clone https://github.com/TheS1ngularity/wyoming-tiiny
docker build -t wyoming-tiiny wyoming-tiiny/wyoming_tiiny
docker run -d --name wyoming-tiiny --restart unless-stopped -p 10300:10300 \
  -e TIINY_URL=http://192.168.1.50 \
  -e TIINY_API_KEY=your-key \
  wyoming-tiiny
```

Or with Docker Compose:

```yaml
services:
  wyoming-tiiny:
    build: ./wyoming-tiiny/wyoming_tiiny
    restart: unless-stopped
    ports:
      - "10300:10300"
    environment:
      TIINY_URL: http://192.168.1.50   # or the Control Panel gateway, http://<HA address>:8766
      TIINY_API_KEY: your-key
      LANGUAGES: en
    volumes:
      - ./voices:/config:ro            # for a cloned voice: CLONE_AUDIO=my_voice.wav
```

Then in Home Assistant go to **Settings > Devices & services > Add integration > Wyoming Protocol**. Enter this
machine's address and port `10300`, and carry on from step 5 above.

The Wyoming protocol has no authentication: anyone who can reach port 10300 can use your Tiiny's voices, including a
cloned one. Only publish the port on a network you trust.

### Settings

The Home Assistant app sets these on its Configuration tab. Docker uses environment variables; every variable also
works as a flag (`python -m wyoming_tiiny --tiiny-url ... --stt-model ...`). Give the key as `TIINY_API_KEY`, not as
a flag: a flag shows up in the machine's process list.

| Variable | Default | What it does |
|---|---|---|
| `TIINY_URL` | `http://172.30.32.1:8766` | Control Panel gateway, or the Tiiny itself (`http://<ip>`) |
| `TIINY_API_KEY` | | App key from the panel (audio allowed), or the TiinyOS key |
| `STT_MODEL` / `TTS_MODEL` | `auto` | Model id or short name; `auto` uses a loaded one |
| `STT_LANGUAGE` | | Force a language; empty uses the assistant's |
| `DEFAULT_VOICE` | | Speaker (`vivian`) or voice id (`model#speaker`), used when the assistant names none |
| `VOICE_DESCRIPTION` | | Adds a voice described in words (voice-design models) |
| `DESCRIBED_VOICE_MODEL` | | Voice-design model for voices asked for out loud; empty turns that off (see the app's DOCS.md) |
| `CLONE_AUDIO` / `CLONE_TEXT` | | WAV recording (5-20 s, 16-bit or 24-bit PCM) and its transcript, for cloning models |
| `VOICE_STYLE` | | Speaking style for described and cloned voices |
| `TTS_LANGUAGE` | | Language sent to the voice model; empty lets it decide |
| `LANGUAGES` | `en` | Languages offered to Home Assistant, space-separated |
| `SPEAK_BY` | `answer` | `answer`: the whole answer in one streamed request; `sentence`: one request per sentence, as before 0.2.0 |
| `MAX_SILENCE` | `0.5` | Silences in the speech longer than this many seconds are shortened to it; `0` keeps them |
| `SENTENCE_PAUSE` | `0.15` | Seconds of silence after each sentence (only with `SPEAK_BY=sentence`) |
| `LOG_LEVEL` | `info` | `debug` logs every request, what was heard and the timing |
| `WYOMING_URI` | `tcp://0.0.0.0:10300` | Where the Wyoming server listens |

## Troubleshooting

| What you see | Likely cause | What to do |
|---|---|---|
| Log: *refused the API key* | Wrong key, or the app key was deleted | Make a new key in the panel and paste it in |
| Log: *403* when speaking or listening | The panel key lacks the audio permission | Edit the app in the panel's Integrations and allow speech |
| Log: *has no speech-recognition / text-to-speech model* | Nothing of that kind is downloaded | Download one in the Tiiny Model Store and load it |
| Log: *... is not loaded* | Talking to the Tiiny directly, model not loaded | Load it on the Tiiny, or use the panel gateway |
| Not discovered by Home Assistant | Discovery missed | Restart the app; or add Wyoming Protocol by hand with host `<app host name>` (shown in the log) and port 10300 |
| Voice not in the list | List read before the model was loaded | Reload the Wyoming integration |
| First answer after a while is slow | The model was unloaded and is loading again | Add the speech models to the panel's models loaded after unlock |
| Answers slow while other apps use the Tiiny | The Tiiny serves one request at a time per model, and models share its processor | Expected; keep heavy jobs away from voice time |
| Nothing works after the Tiiny restarts | The Tiiny locks itself after every restart | Use the panel's auto-unlock |

Set **Log level** to *debug* and use the assistant's **Debug** view to see each step's timing.

## Development

```bash
pip install -r wyoming_tiiny/app/requirements.txt pytest
pytest
```

The tests run a real Wyoming server and client against a fake Tiiny (`tests/fake_tiiny.py`). The fake reproduces
the device's measured speech behaviour: random 500s, truncated audio, refused language hints, unknown speakers, one
request at a time, streamed WAVs sent in pieces and long silences. It can also break a stream off part-way.

Layout:

```
wyoming_tiiny/          Home Assistant app (config.yaml, Dockerfile, DOCS.md, translations)
  app/wyoming_tiiny/    the Python package
    handler.py          Wyoming events: Describe, speech to text, text to speech
    client.py           HTTP to the Tiiny: models, transcription, streamed speech, retries, queue
    voices.py           which voices each model offers
    text.py             cleaning, sentence splitting, cutting very long answers
    audio.py            shortening long silences in the speech
    settings.py         options.json / environment / flags
tests/                  end-to-end tests with a fake Tiiny
docs/diagrams/          the two pictures above (HTML sources and PNGs, light and dark)
```

## Thanks

The community measured and documented the device behaviour handled here, above all in
[tiiny-api-notes](https://github.com/thezolon/tiiny-api-notes) and
[tiiny-studio](https://github.com/thezolon/tiiny-studio) (`docs/DEVICE-API.md`).

## License

MIT
