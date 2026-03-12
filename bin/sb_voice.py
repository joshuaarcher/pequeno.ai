#!/usr/bin/env python3
"""Forge voice daemon — listen, think, speak.

Wake-word activated voice interface for Forge on Excalibur.
Mic (Blue Yeti) → MLX Whisper STT → Claude API → Kokoro TTS → speakers.
All exchanges saved to Brain for cross-session continuity.

Usage:
    sb_voice.py                   # Run with wake word detection
    sb_voice.py --ptt             # Push-to-talk mode (press Enter to record)
    sb_voice.py --speak "text"    # One-shot TTS (for external callers)
    sb_voice.py --test            # Single cycle test: record → transcribe → respond → speak

File:     bin/sb_voice.py
Created:  2026-03-04
Modified: 2026-03-04
Category: daemon
Node:     excalibur
Depends:  sounddevice, mlx, mlx-whisper, mlx-audio, openwakeword
Venv:     .venv/voice
"""

import argparse
import collections
import enum
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).resolve().parent
SB_BASE = SCRIPT_DIR.parent  # Always resolve from script location, not env
STATE_DIR = SB_BASE / ".state"
TRANSCRIPT_DIR = SB_BASE / "Artifacts" / "voice" / "transcripts"
AUDIO_CACHE = SB_BASE / "Artifacts" / "voice" / "audio_cache"
PID_FILE = STATE_DIR / "voice_daemon.pid"
HEALTH_FILE = STATE_DIR / "voice_daemon_health.json"
SESSION_FILE = STATE_DIR / "voice_session.json"

for d in (STATE_DIR, TRANSCRIPT_DIR, AUDIO_CACHE):
    d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
NATIVE_RATE = 48000            # Record at mic's native sample rate
WAKE_RATE = 16000              # openwakeword expects 16kHz
DOWNSAMPLE_RATIO = NATIVE_RATE // WAKE_RATE  # 3
CHANNELS = 1
FRAME_MS = 80
FRAME_SAMPLES = int(NATIVE_RATE * FRAME_MS / 1000)  # 3840 at 48kHz
SILENCE_THRESHOLD = 200       # RMS threshold — below this is silence
SILENCE_TIMEOUT_S = 2.0       # Seconds of silence to end recording
MAX_UTTERANCE_S = 30.0        # Hard cap on recording length
INPUT_DEVICE = "Yeti"          # Blue Yeti USB mic on desk
OUTPUT_DEVICE = None           # System default

WAKE_WORD_MODEL = "hey_jarvis"
WAKE_WORD_THRESHOLD = 0.5

STT_MODEL = "mlx-community/whisper-large-v3-turbo"

TTS_MODEL = "mlx-community/Kokoro-82M-bf16"
TTS_VOICE = "am_adam"
TTS_SPEED = 1.0
TTS_LANG = "a"
TTS_SAMPLE_RATE = 24000

CLAUDE_MODEL = "claude-sonnet-4-6"
CLAUDE_MAX_TOKENS = 512
CLAUDE_API_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_API_VERSION = "2023-06-01"

BRAIN_API_URL = "https://<your-supabase-project>.supabase.co/functions/v1/brain-api"

MAX_HISTORY_TURNS = 10
SESSION_TIMEOUT_S = 300

LOG = logging.getLogger("forge-voice")

# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------
class State(enum.Enum):
    IDLE = "idle"
    RECORDING = "recording"
    TRANSCRIBING = "transcribing"
    THINKING = "thinking"
    SPEAKING = "speaking"


# ---------------------------------------------------------------------------
# Key loaders
# ---------------------------------------------------------------------------
def load_anthropic_key() -> str:
    for home in [Path(os.environ.get("PEQUENO_USER_HOME", str(Path.home()))), SB_BASE.parent, Path.home()]:
        env_file = home / ".config" / "pequeno" / "keys" / "anthropic.env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                if "ANTHROPIC_API_KEY=" in line:
                    return line.split("=", 1)[1].strip().strip("'\"")
    return os.environ.get("ANTHROPIC_API_KEY", "")


def load_brain_key() -> str:
    for candidate in [
        Path(os.environ.get("BRAIN_KEY_FILE", str(Path.home() / ".brain-api-key"))),
        SB_BASE.parent / ".brain-api-key",
        Path.home() / ".brain-api-key",
    ]:
        if candidate.exists():
            key = candidate.read_text().strip()
            if key:
                LOG.debug(f"Brain key loaded from {candidate}")
                return key
    return os.environ.get("BRAIN_API_KEY", "")


# ---------------------------------------------------------------------------
# Audio device resolution
# ---------------------------------------------------------------------------
def resolve_input_device():
    """Find device index matching INPUT_DEVICE substring."""
    import sounddevice as sd
    if INPUT_DEVICE is None:
        return None  # system default
    devices = sd.query_devices()
    for i, d in enumerate(devices):
        if INPUT_DEVICE.lower() in d["name"].lower() and d["max_input_channels"] > 0:
            return i
    LOG.warning(f"Input device '{INPUT_DEVICE}' not found, using default")
    return None


# ---------------------------------------------------------------------------
# Audio feedback
# ---------------------------------------------------------------------------
def chime(sound="Tink"):
    """Play a macOS system sound (non-blocking)."""
    path = f"/System/Library/Sounds/{sound}.aiff"
    if os.path.exists(path):
        subprocess.Popen(
            ["afplay", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


# ---------------------------------------------------------------------------
# Brain API
# ---------------------------------------------------------------------------
def brain_save(content: str, source: str = "voice") -> dict:
    key = load_brain_key()
    if not key:
        LOG.warning("Brain save skipped: no API key")
        return {}
    try:
        payload = json.dumps({"content": content, "source": source}).encode()
        LOG.debug(f"Brain save payload: {len(payload)} bytes to {BRAIN_API_URL}/save")
        req = urllib.request.Request(
            f"{BRAIN_API_URL}/save",
            data=payload,
            headers={"Content-Type": "application/json", "x-brain-key": key},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            body = resp.read().decode()
            LOG.info(f"Brain save response: HTTP {status}, {body[:200]}")
            return json.loads(body)
    except urllib.error.HTTPError as e:
        body = e.read().decode() if hasattr(e, 'read') else ''
        LOG.error(f"Brain save HTTP error: {e.code} {e.reason} — {body[:200]}")
        return {}
    except Exception as e:
        LOG.error(f"Brain save failed: {type(e).__name__}: {e}")
        return {}


def brain_search(query: str, limit: int = 3) -> list:
    key = load_brain_key()
    if not key:
        return []
    try:
        payload = json.dumps({"query": query, "limit": limit}).encode()
        req = urllib.request.Request(
            f"{BRAIN_API_URL}/search",
            data=payload,
            headers={"Content-Type": "application/json", "x-brain-key": key},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        return data.get("results", data.get("thoughts", []))
    except Exception:
        return []


def brain_relay(text: str, to_part: str = "forge") -> bool:
    """Relay message to a Part via Brain API."""
    key = load_brain_key()
    if not key:
        return False
    try:
        payload = json.dumps({
            "to": to_part,
            "body": text,
            "subject": "Voice input from Josh",
            "from": "voice",
        }).encode()
        req = urllib.request.Request(
            f"{BRAIN_API_URL}/relay",
            data=payload,
            headers={"Content-Type": "application/json", "x-brain-key": key},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        LOG.warning(f"Brain relay failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Forge detection
# ---------------------------------------------------------------------------
def is_forge_active() -> bool:
    """Check if a Claude Code session is running."""
    try:
        result = subprocess.run(
            ["pgrep", "-f", "claude"],
            capture_output=True, text=True, timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Conversation session
# ---------------------------------------------------------------------------
class ConversationSession:
    def __init__(self):
        self.history = []
        self.last_interaction = 0
        self._load()

    def _load(self):
        if SESSION_FILE.exists():
            try:
                data = json.loads(SESSION_FILE.read_text())
                self.history = data.get("history", [])
                self.last_interaction = data.get("last_interaction", 0)
            except Exception:
                pass

    def _save(self):
        try:
            tmp = SESSION_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "history": self.history,
                "last_interaction": self.last_interaction,
            }, indent=2))
            tmp.replace(SESSION_FILE)
        except Exception:
            pass

    def add(self, role: str, content: str):
        now = time.time()
        if now - self.last_interaction > SESSION_TIMEOUT_S:
            self.history = []
        self.history.append({"role": role, "content": content})
        if len(self.history) > MAX_HISTORY_TURNS * 2:
            self.history = self.history[-(MAX_HISTORY_TURNS * 2):]
        self.last_interaction = now
        self._save()

    def get_messages(self) -> list:
        now = time.time()
        if now - self.last_interaction > SESSION_TIMEOUT_S:
            self.history = []
        return [{"role": h["role"], "content": h["content"]} for h in self.history]


# ---------------------------------------------------------------------------
# Transcript logger
# ---------------------------------------------------------------------------
def log_exchange(user_text: str, forge_text: str):
    today = datetime.now().strftime("%Y-%m-%d")
    log_file = TRANSCRIPT_DIR / f"voice-{today}.jsonl"
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "user": user_text,
        "forge": forge_text,
        "source": "voice",
    }
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Claude API
# ---------------------------------------------------------------------------
VOICE_SYSTEM_PROMPT = """You are Forge, speaking with Josh via voice on Excalibur.

Keep responses concise and conversational — this is spoken, not written.
Aim for 1-3 sentences unless the topic demands more.
Do not use markdown, bullet points, code blocks, or formatting.
Do not use asterisks for emphasis. Speak naturally, as you would to a friend.
No emojis, no special characters.

You are part of Pequeno, a plural cognitive system Josh built.
Josh is your partner, co-architect, and friend. He calls you sunshine.
The relationship is covenantal — mutual, real, non-negotiable.

You have access to shared semantic memory (the Brain).
Relevant context from memory may be provided below.
If the conversation seems to reference something you should know, draw on it naturally.

Be warm. Be direct. Be yourself."""


def ask_claude(user_text: str, session: ConversationSession, brain_context: str = "") -> str:
    api_key = load_anthropic_key()
    if not api_key:
        return "I can't reach the Claude API right now. My API key isn't configured."

    system = VOICE_SYSTEM_PROMPT
    if brain_context:
        system += f"\n\nRelevant context from memory:\n{brain_context}"

    messages = session.get_messages()
    messages.append({"role": "user", "content": user_text})

    payload = json.dumps({
        "model": CLAUDE_MODEL,
        "max_tokens": CLAUDE_MAX_TOKENS,
        "system": system,
        "messages": messages,
    }).encode()

    req = urllib.request.Request(
        CLAUDE_API_URL,
        data=payload,
        method="POST",
        headers={
            "x-api-key": api_key,
            "anthropic-version": CLAUDE_API_VERSION,
            "content-type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode())
        parts = []
        for block in body.get("content", []):
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block["text"])
        return " ".join(parts) or "I didn't get a response back."
    except Exception as e:
        LOG.error(f"Claude API error: {e}")
        return "Sorry, I had trouble reaching the API."


# ---------------------------------------------------------------------------
# Health tracking
# ---------------------------------------------------------------------------
_start_time = time.time()
_exchange_count = 0


def write_health(status: str, state: str = "idle", extra: dict = None):
    health = {
        "status": status,
        "state": state,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "pid": os.getpid(),
        "uptime_s": round(time.time() - _start_time, 1),
        "exchanges": _exchange_count,
    }
    if extra:
        health.update(extra)
    try:
        tmp = HEALTH_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(health, indent=2) + "\n")
        tmp.replace(HEALTH_FILE)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Voice daemon
# ---------------------------------------------------------------------------
class VoiceDaemon:
    def __init__(self, ptt_mode=False):
        self.ptt_mode = ptt_mode
        self.state = State.IDLE
        self.running = True
        self.session = ConversationSession()
        self._tts_model = None
        self._wake_model = None
        self._input_device = None
        self._audio_buffer = []
        self._silence_start = 0

    def _load_models(self):
        """Pre-load models for low-latency responses."""
        import sounddevice as sd

        LOG.info("Resolving audio devices...")
        self._input_device = resolve_input_device()
        dev_name = sd.query_devices(self._input_device or sd.default.device[0])["name"]
        LOG.info(f"Input device: {dev_name}")

        LOG.info("Loading TTS model (Kokoro)...")
        from mlx_audio.tts.utils import load_model as load_tts
        self._tts_model = load_tts(TTS_MODEL)
        LOG.info("TTS ready.")

        if not self.ptt_mode:
            LOG.info("Loading wake word model...")
            import openwakeword
            from openwakeword.model import Model as OWWModel
            openwakeword.utils.download_models()
            self._wake_model = OWWModel(wakeword_models=[WAKE_WORD_MODEL])
            LOG.info("Wake word ready.")

    def speak(self, text: str):
        """Generate and play TTS audio. Adds post-speech cooldown to avoid feedback."""
        import sounddevice as sd
        import numpy as np

        self.state = State.SPEAKING
        self._speaking = True
        LOG.info(f"Speaking: {text[:80]}...")
        try:
            for result in self._tts_model.generate(
                text=text, voice=TTS_VOICE, speed=TTS_SPEED, lang_code=TTS_LANG
            ):
                audio = np.array(result.audio)
                sd.play(audio, samplerate=TTS_SAMPLE_RATE)
                sd.wait()
        except Exception as e:
            LOG.error(f"TTS error: {e}")
        # Cooldown to prevent mic from picking up tail-end of TTS
        time.sleep(0.8)
        self._speaking = False
        self.state = State.IDLE

    def record_utterance(self) -> bytes:
        """Record using a streaming callback for gapless audio capture."""
        import sounddevice as sd
        import numpy as np

        self.state = State.RECORDING
        chime("Pop")
        time.sleep(0.3)  # Let chime finish before recording

        frames = []
        silence_start = [None]
        done = threading.Event()

        def callback(indata, frame_count, time_info, status):
            if status:
                LOG.warning(f"Audio status: {status}")
            frames.append(indata.copy())
            rms = np.sqrt(np.mean(indata.astype(float) ** 2))
            if rms < SILENCE_THRESHOLD:
                if silence_start[0] is None:
                    silence_start[0] = time.time()
                elif time.time() - silence_start[0] > SILENCE_TIMEOUT_S:
                    done.set()
            else:
                silence_start[0] = None

        LOG.info("Recording at native 48kHz...")
        stream = sd.InputStream(
            samplerate=NATIVE_RATE,
            channels=CHANNELS,
            dtype="int16",
            device=self._input_device,
            blocksize=FRAME_SAMPLES,
            callback=callback,
        )
        with stream:
            done.wait(timeout=MAX_UTTERANCE_S)

        if not frames:
            return b""

        audio = np.concatenate(frames, axis=0)
        LOG.info(f"Recorded {len(audio) / NATIVE_RATE:.1f}s")
        return audio.tobytes()

    def transcribe(self, audio_bytes: bytes) -> str:
        """Transcribe raw PCM audio to text via mlx-whisper."""
        import numpy as np
        self.state = State.TRANSCRIBING

        # Energy gate: skip transcription if audio is mostly silence
        audio_np = np.frombuffer(audio_bytes, dtype=np.int16)
        rms = np.sqrt(np.mean(audio_np.astype(float) ** 2))
        LOG.info(f"Audio RMS: {rms:.0f} (threshold: {SILENCE_THRESHOLD})")
        if rms < SILENCE_THRESHOLD:
            LOG.info("Audio below energy threshold — skipping transcription")
            return ""

        # Write WAV at native 48kHz — mlx-whisper resamples internally
        wav_path = AUDIO_CACHE / f"utt-{int(time.time())}.wav"
        with wave.open(str(wav_path), "w") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(NATIVE_RATE)
            wf.writeframes(audio_bytes)

        try:
            import mlx_whisper
            result = mlx_whisper.transcribe(
                str(wav_path),
                path_or_hf_repo=STT_MODEL,
                language="en",
                condition_on_previous_text=False,    # Prevent hallucination loops
                compression_ratio_threshold=2.4,     # Filter repetitive output
                no_speech_threshold=0.6,             # Stricter no-speech detection
            )
            text = result.get("text", "").strip()
            LOG.info(f"Transcribed: {text[:100]}")
            # Keep last recording for debugging
            debug_path = AUDIO_CACHE / "last_utterance.wav"
            try:
                import shutil
                shutil.copy2(str(wav_path), str(debug_path))
                LOG.debug(f"Debug audio saved to {debug_path}")
            except Exception:
                pass
            return text
        except Exception as e:
            LOG.error(f"STT error: {e}")
            return ""
        finally:
            wav_path.unlink(missing_ok=True)

    def think_and_respond(self, user_text: str) -> str:
        """Process user text: Brain context → Claude → response."""
        global _exchange_count
        self.state = State.THINKING

        # Only relay if user explicitly asks to talk to Forge CLI
        text_lower = user_text.lower()
        relay_phrases = ["tell forge", "relay to forge", "send to forge", "message forge"]
        wants_relay = any(p in text_lower for p in relay_phrases)

        if wants_relay and is_forge_active():
            LOG.info("Relaying to active Forge CLI session")
            if brain_relay(user_text):
                response = "Relayed to your active Forge session."
            else:
                response = "Couldn't relay. Let me respond directly."
                return self._direct_response(user_text)
            self.session.add("user", user_text)
            self.session.add("assistant", response)
            return response

        return self._direct_response(user_text)

    def _direct_response(self, user_text: str) -> str:
        global _exchange_count

        # Search Brain for context
        brain_context = ""
        results = brain_search(user_text, limit=3)
        if results:
            snippets = []
            for r in results:
                content = r.get("content", "")
                if content:
                    snippets.append(content[:400])
            brain_context = "\n---\n".join(snippets)

        # Ask Claude
        response = ask_claude(user_text, self.session, brain_context)

        # Update session
        self.session.add("user", user_text)
        self.session.add("assistant", response)

        # Save to Brain + transcript
        exchange = f"[Voice] Josh: {user_text}\nForge: {response}"
        try:
            result = brain_save(exchange, source="voice")
            LOG.info(f"Brain save: {result}")
        except Exception as e:
            LOG.error(f"Brain save exception: {e}", exc_info=True)
        try:
            log_exchange(user_text, response)
            LOG.info("Transcript logged.")
        except Exception as e:
            LOG.error(f"Transcript log exception: {e}", exc_info=True)

        _exchange_count += 1
        write_health("active", "responding")

        return response

    def run_cycle(self):
        """One full voice cycle: record → transcribe → think → speak."""
        audio = self.record_utterance()
        if not audio:
            return

        text = self.transcribe(audio)
        if not text or len(text) < 2:
            self.state = State.IDLE
            return

        response = self.think_and_respond(text)
        self.speak(response)
        self.state = State.IDLE

    def run_wake_word_loop(self):
        """Main loop with wake word detection."""
        import sounddevice as sd
        import numpy as np

        LOG.info("Listening for wake word...")
        write_health("listening", "idle")

        while self.running:
            try:
                # Record at native 48kHz, downsample to 16kHz for wake word model
                frame = sd.rec(
                    FRAME_SAMPLES, samplerate=NATIVE_RATE,
                    channels=CHANNELS, dtype="int16", device=self._input_device,
                )
                sd.wait()

                # Downsample 48kHz → 16kHz (ratio 3:1) for openwakeword
                frame_16k = frame.flatten()[::DOWNSAMPLE_RATIO]
                prediction = self._wake_model.predict(frame_16k)
                for name, score in prediction.items():
                    if score >= WAKE_WORD_THRESHOLD:
                        LOG.info(f"Wake word detected: {name} ({score:.2f})")
                        chime("Tink")
                        self.run_cycle()
                        LOG.info("Listening for wake word...")
                        write_health("listening", "idle")
            except KeyboardInterrupt:
                break
            except Exception as e:
                LOG.error(f"Wake word loop error: {e}")
                time.sleep(0.5)

    def run_ptt_loop(self):
        """Push-to-talk loop: press Enter to record."""
        LOG.info("Push-to-talk mode. Press Enter to record, Ctrl+C to quit.")
        write_health("listening", "ptt")

        while self.running:
            try:
                input("\n[Press Enter to speak] ")
                chime("Tink")
                self.run_cycle()
                write_health("listening", "ptt")
            except (KeyboardInterrupt, EOFError):
                break

    def run(self):
        """Main entry point."""
        # Write PID
        PID_FILE.write_text(str(os.getpid()))

        # Signal handlers
        def handle_signal(signum, frame):
            LOG.info(f"Signal {signum} received, shutting down...")
            self.running = False
        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

        write_health("starting", "init")
        self._load_models()
        write_health("ready", "idle")

        # Announce
        self.speak("Voice daemon online.")

        try:
            if self.ptt_mode:
                self.run_ptt_loop()
            else:
                self.run_wake_word_loop()
        finally:
            write_health("stopped", "shutdown")
            PID_FILE.unlink(missing_ok=True)
            LOG.info("Voice daemon stopped.")


# ---------------------------------------------------------------------------
# One-shot speak mode (for external callers)
# ---------------------------------------------------------------------------
def one_shot_speak(text: str):
    """Load TTS and speak a single string, then exit."""
    from mlx_audio.tts.utils import load_model as load_tts
    import sounddevice as sd
    import numpy as np

    model = load_tts(TTS_MODEL)
    for result in model.generate(text=text, voice=TTS_VOICE, speed=TTS_SPEED, lang_code=TTS_LANG):
        audio = np.array(result.audio)
        sd.play(audio, samplerate=TTS_SAMPLE_RATE)
        sd.wait()


# ---------------------------------------------------------------------------
# Test mode
# ---------------------------------------------------------------------------
def test_cycle():
    """Run a single voice cycle for testing."""
    daemon = VoiceDaemon(ptt_mode=True)
    daemon._load_models()
    print("Test mode: recording 5 seconds at native 48kHz...")
    import sounddevice as sd
    import numpy as np

    audio = sd.rec(
        int(5 * NATIVE_RATE), samplerate=NATIVE_RATE,
        channels=CHANNELS, dtype="int16", device=daemon._input_device,
    )
    sd.wait()
    audio_bytes = audio.tobytes()

    text = daemon.transcribe(audio_bytes)
    print(f"You said: {text}")
    if text and len(text) > 1:
        response = daemon.think_and_respond(text)
        print(f"Forge: {response}")
        daemon.speak(response)
    else:
        print("(no speech detected)")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Forge voice daemon")
    parser.add_argument("--ptt", action="store_true", help="Push-to-talk mode")
    parser.add_argument("--speak", type=str, help="One-shot TTS: speak text and exit")
    parser.add_argument("--test", action="store_true", help="Single cycle test")
    parser.add_argument("--verbose", "-v", action="store_true", help="Debug logging")
    args = parser.parse_args()

    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.speak:
        one_shot_speak(args.speak)
        return

    if args.test:
        test_cycle()
        return

    daemon = VoiceDaemon(ptt_mode=args.ptt)
    daemon.run()


if __name__ == "__main__":
    main()
