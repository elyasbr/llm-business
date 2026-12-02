# Salamat Clinic with Gemini speech-to-text and text-to-speech

This edition connects directly to Google's Gemini Developer API over HTTPS. Gemini 3.5 Transcribe handles each recorded utterance and Gemini 3.8 Flash-Lite TTS streams each spoken reply. The Persian/English receptionist checks availability and manages confirmed bookings in SQLite. The browser uses a WebSocket to the VPS for microphone and speaker audio.

## Run on a Linux VPS

Use Python 3.11 or 3.12. The ZIP includes the Silero speech detector. The server must be able to reach `generativelanguage.googleapis.com` from a Gemini-supported region. Google does not list Iran as a supported region. [Supported regions](https://aistudio.google.com/docs/available-regions)

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-gemini.txt
cp -n .env.gemini.example .env
nano .env
python gemini_voice_server.py
```

Put your [Google AI Studio key](https://aistudio.google.com/apikey) in `GEMINI_API_KEY` in `.env`. Set `GEMINI_TTS_MODEL` only to an available compatible model. If running with an existing database, pass `--db-path /path/to/clinic.db`.

From your own computer, open an SSH forward to the VPS and then open [http://127.0.0.1:8080](http://127.0.0.1:8080) in your browser.

```bash
ssh -N -L 8080:127.0.0.1:8080 user@your-vps
```

Under **Call Simulator**, select **Start Gemini voice call**, allow the microphone, and say **فارسی** or **English**. Ask for available appointments with Dr. Mohammadi. The dashboard shows the identified language, the transcript, and the reply. The app handles one browser voice call at a time.

If you already serve the dashboard through a private HTTPS reverse proxy, forward WebSocket upgrades for `/api/local-voice` and preserve the original Host header. The app sends speech for transcription and reply text for synthesis to the configured provider. Use demo patient details during testing.

## Timing and noise

- Gemini generates and streams the bilingual greeting on first use. The server caches it in memory for later calls until restart.
- A 384 ms end-of-turn pause replaces the previous 544 ms pause. Use `--end-silence-ms 576` if short pauses inside names or ID numbers cause early turn endings.
- The server reuses HTTP connections and plays TTS chunks as they arrive. It displays the transcript before the spoken reply finishes. The terminal reports STT duration, time to first TTS audio, and total time from detected end of turn to first audio.
- The interruption gate still requires sustained, louder speech during playback. In a noisy room, try `--barge-ms 640 --noise-floor 0.007`.

## Docker

```bash
docker build -f Dockerfile.gemini -t salamat-gemini-speech .
mkdir -p clinic_data
cp -n clinic.db clinic_data/clinic.db
docker run --rm --env-file .env -p 127.0.0.1:8080:8080 \
  -v "$PWD/clinic_data:/data" salamat-gemini-speech
```

## References

- [Gemini audio transcription](https://ai.google.dev/gemini-api/docs/transcribe)
- [Gemini speech generation](https://ai.google.dev/gemini-api/docs/speech-generation)
- [Silero VAD v6.2.1 and its MIT license](https://github.com/snakers4/silero-vad/tree/v6.2.1)
