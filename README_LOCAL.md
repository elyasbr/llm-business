# Salamat Clinic local voice edition

The browser streams the microphone to your server. Silero detects each turn, Faster-Whisper transcribes it, the bilingual Python receptionist uses SQLite for booking, and Piper speaks the reply. The app pre-renders the short Persian and English greeting when the server starts.

## Run on a Linux VPS

Use Python 3.11 or 3.12. On Debian or Ubuntu, the local Dockerfile installs the system library used by the CPU inference stack. If using a native virtual environment, install `libgomp1` and the appropriate Python venv package if your system is missing them.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-local.txt
python local_voice_server.py --prepare-models
python local_voice_server.py --db-path clinic.db
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080) and choose **Start local voice call** in the call simulator. The browser asks for microphone access. Select the new or returning patient scenario before connecting. Say “فارسی” or “English” after the greeting.

For a remote VPS, open a private SSH forward from your laptop, then use the same localhost URL there.

```bash
ssh -N -L 8080:127.0.0.1:8080 user@your-vps
```

The microphone uses a secure browser context. For an HTTPS reverse proxy, forward WebSocket upgrades for `/api/local-voice` and preserve the original Host header. The dashboard displays clinic records and includes demo reset controls. Keep access private or place it behind your authenticated proxy.

## Prepare models on another machine

Model preparation accesses Hugging Face and GitHub. Run the install and preparation commands on a machine that can reach those hosts, then copy the generated `models/` directory to the VPS. For a disconnected Linux server, download Python wheels on a matching OS, architecture and Python version with `pip download -r requirements-local.txt -d wheelhouse`, then install there with `pip install --no-index --find-links wheelhouse -r requirements-local.txt`.

At runtime, all recognition and synthesis use the files in `models/`. Calls do not require an API key. The defaults are multilingual Whisper Small (CPU INT8), Silero ONNX, and the Persian Amir and English LJSpeech Piper voices. Use `--threads 2` on a two-core VPS. If Whisper Small responds too slowly, prepare a separate model directory with `--prepare-models --whisper-size base --models-dir models-base`, then run with `--models-dir models-base`. Compare recognition quality before switching. The demo serves one active voice call at a time.

Piper weights and their model cards are fetched during preparation. Review the selected voices' terms before commercial use. You can supply other Piper voices with `--fa-voice PATH.onnx` and `--en-voice PATH.onnx`. Place the matching `.onnx.json` beside each file.

## Docker

```bash
docker build -f Dockerfile.local -t salamat-local-voice .
mkdir -p models clinic_data
cp -n clinic.db clinic_data/clinic.db
docker run --rm -v "$PWD/models:/models" salamat-local-voice --prepare-models
docker run --rm -p 127.0.0.1:8080:8080 \
  -v "$PWD/models:/models:ro" -v "$PWD/clinic_data:/data" \
  salamat-local-voice
```

Skip Docker's preparation command if you have already copied the model files into `models/`. If your database is already in `clinic_data/clinic.db`, the copy command leaves it in place.

## Try a booking

1. Start the local voice call and say “English” or “فارسی”.
2. Ask for available times with Dr. Mohammadi, then choose one of the times read back to you.
3. Give a test patient's name and 10-digit national ID. The transcript appears in the call panel.
4. Listen to the full summary. Say “Yes, I confirm” or «بله، تأیید می‌کنم» to book, or “No” or «خیر» to decline.
5. Check the tracking code in **Bookings**. You can request cancellation by that code.

During playback, the server requires about 416 ms of sustained speech and a higher volume threshold before it stops speaking. Use `--barge-ms 640` if nearby voices interrupt the receptionist, or `--noise-floor 0.007` to raise the minimum input level. Use a headset while tuning. A confirmation captured during playback must be repeated after the readback. Persian names, dates and digit sequences should be benchmarked on the target microphone and VPS. The current call transport is the browser; a phone line would require a separate SIP integration.

## Technical references

- [Faster-Whisper installation and local inference](https://github.com/SYSTRAN/faster-whisper)
- [Silero VAD](https://github.com/snakers4/silero-vad)
- [Piper Python API](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/API_PYTHON.md)
