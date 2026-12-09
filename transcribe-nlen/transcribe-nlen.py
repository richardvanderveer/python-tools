"""
TranscribeApp - Volledig werkende pipeline
==========================================
Bestand  : transcribe-nlen.py
Map      : C:/Users/richa/OneDrive/Bureaublad/Python/scripts/baseline/Claude/Transcribreer/
Icoon    : transcribe-nlen.ico  (zelfde map als dit script)

Versie   : 2.2.0 (NL/EN, 3 modellen)
Engine   : faster-whisper 1.2.1 + pyannote.audio 4.x
Start    : python transcribe-nlen.py
Tests    : python transcribe-nlen.py --test
"""
from __future__ import annotations

# ── Watermerk ─────────────────────────────────────────────────
__author__    = "Richard van der Veer" 
__version__   = "2.3.4" 
__build__     = "2026-09-03"
__copyright__ = "© 2026 Richard van der Veer — github.com/richardvanderveer"
__watermark__ = "RVDV-TRANSCRIBE-2026-PYTHON-TOOLS"

import argparse
import configparser
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from pathlib import Path
from typing import Callable, Optional

# Verberg CMD venster op Windows
if sys.platform == "win32":
    import ctypes
    ctypes.windll.user32.ShowWindow(
        ctypes.windll.kernel32.GetConsoleWindow(), 0)

warnings.filterwarnings("ignore", message="torchcodec is not installed correctly")
warnings.filterwarnings("ignore", message="std():")

# Korte timeout voor de 'is dit model nog actueel'-check van huggingface_hub
# (gebruikt door faster-whisper en pyannote.audio): als een laptop geen
# internetverbinding heeft, valt de library vanzelf terug op het lokaal
# gecachte model in plaats van lang te blijven hangen op een trage/afwezige
# verbinding (standaard timeout is 10s, hier verkort naar 5s).
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "5")

# ── Logging: console + logbestand ────────────────────────────────────────────
def _setup_logging() -> Path:
    """Schrijft log naar APPDATA/TranscribeApp/transcribe.log (max 1 MB, 2 backups)."""
    import logging.handlers
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    root.addHandler(ch)
    log_dir = (
        Path(os.environ.get("APPDATA", Path.home())) / "TranscribeApp"
        if sys.platform == "win32"
        else Path.home() / ".config" / "TranscribeApp"
    )
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "transcribe.log"
    fh = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # Ruis van derde-partij libraries (netwerkverkeer bij modeldownloads e.d.)
    # onderdrukken — onze eigen DEBUG-diagnostiek (bv. "raw track"-regels en
    # diarisatie-hyperparameters) blijft wel gewoon gelogd.
    for noisy in ("httpx", "httpcore", "urllib3", "fsspec", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return log_path

_LOG_PATH = _setup_logging()
log = logging.getLogger("Transcribe")
log.info("=== Transcribe opgestart | logbestand: %s ===", _LOG_PATH)

APP_TITLE      = f"Transcribe v{__version__}"
GITHUB_VERSION     = "https://raw.githubusercontent.com/richardvanderveer/python-tools/main/transcribe-nlen/010_version_transcribe-nlen.txt"
GITHUB_REPO        = "https://github.com/richardvanderveer/python-tools/releases"
GITHUB_PROJECT_URL = "https://github.com/richardvanderveer/python-tools/tree/main/transcribe-nlen"


# ---------------------------------------------------------------------------
# Icoon
# ---------------------------------------------------------------------------
def _resolve_icon() -> Optional[str]:
    candidates = [
        Path(getattr(sys, "_MEIPASS", "")) / "transcribe-nlen.ico",
        Path(__file__).resolve().parent / "transcribe-nlen.ico",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


# ---------------------------------------------------------------------------
# Auto-patch pyannote — in-memory (werkt ook in frozen PyInstaller exe)
# ---------------------------------------------------------------------------
def _patch_pyannote() -> None:
    """
    Vervangt torchcodec AudioDecoder in pyannote.audio.core.io door een
    soundfile-gebaseerde fallback. Werkt via sys.modules (in-memory),
    zodat de patch ook in frozen PyInstaller exe werkt (geen schrijfrechten
    naar _MEIPASS nodig).
    """
    try:
        import soundfile as _sf
        import torch as _torch
        import numpy as _np

        class _AudioStreamMetadata:
            def __init__(self, path):
                info = _sf.info(path)
                self.duration_seconds_from_header = info.duration
                self.sample_rate  = info.samplerate
                self.num_frames   = info.frames
                self.num_channels = info.channels
                self.duration     = info.duration

        class _AudioSamples:
            def __init__(self, data, sample_rate):
                self.data        = data
                self.sample_rate = sample_rate
                self.pts_seconds = 0.0

        class _AudioDecoder:
            def __init__(self, path):
                self._path  = path
                self.metadata = _AudioStreamMetadata(path)

            def get_all_samples(self):
                data, sr = _sf.read(self._path, dtype="float32", always_2d=True)
                return _AudioSamples(_torch.from_numpy(data.T), sr)

            def get_samples_played_in_range(self, start, end):
                sr = self.metadata.sample_rate
                total_frames = self.metadata.num_frames
                # Afronden i.p.v. afkappen (int() gooit tot 1 sample per
                # crop weg) en altijd minstens 1 sample teruggeven: bij
                # zeer korte segmenten (korte testclips, snelle sprekers-
                # wissels) kon int(start*sr) == int(end*sr) een LEEG
                # fragment opleveren. Pyannote's embedding-model rekent
                # dan std/mean over een lege array -> NaN -> die spreker
                # wordt bij het clusteren ten onrechte "gelijk" aan een
                # andere behandeld (mogelijke oorzaak van foutief
                # samengevoegde sprekers — wordt hieronder gelogd zodat
                # dit met een echte testrun te verifiëren is).
                start_frame = int(round(start * sr))
                stop_frame  = int(round(end * sr))
                if stop_frame <= start_frame:
                    stop_frame = start_frame + 1
                start_frame = max(0, min(start_frame, total_frames))
                stop_frame  = max(start_frame + 1, min(stop_frame, total_frames))
                if start_frame >= total_frames:
                    data = _np.zeros((1, self.metadata.num_channels), dtype="float32")
                    log.debug(
                        "audio-fallback crop BUITEN BEREIK: start=%.4fs end=%.4fs "
                        "(frame %d >= totaal %d) -> stilte teruggegeven",
                        start, end, start_frame, total_frames,
                    )
                else:
                    data, _ = _sf.read(
                        self._path,
                        start=start_frame,
                        stop=stop_frame,
                        dtype="float32",
                        always_2d=True,
                    )
                    if data.shape[0] == 0:
                        data = _np.zeros((1, self.metadata.num_channels), dtype="float32")
                        log.debug(
                            "audio-fallback crop LEEG: start=%.4fs end=%.4fs "
                            "frames[%d:%d] -> stilte teruggegeven",
                            start, end, start_frame, stop_frame,
                        )
                return _AudioSamples(_torch.from_numpy(data.T), sr)

            def __iter__(self):
                yield self.get_all_samples()

        # LET OP: NIET meer "return" bij een geslaagde bare import van
        # torchcodec.decoders.AudioDecoder. Een geslaagde Python-import
        # bewijst alleen dat het pakket importeerbaar is — de echte
        # native library (libtorchcodec_coreN.dll) wordt pas LAZY geladen
        # zodra AudioDecoder(...) daadwerkelijk aangeroepen wordt (diep in
        # pyannote's inference-pad). Op sommige Windows-machines (missende
        # FFmpeg shared libs / PyTorch-versie mismatch) faalt die native
        # load alsnog met "Could not load libtorchcodec", terwijl de bare
        # import hierboven allang geslaagd was. Vroeger werd dat hier ten
        # onrechte als "torchcodec beschikbaar" bestempeld en sloeg de
        # patch zichzelf over — waardoor diarisatie alsnog crashte en
        # stilzwijgend terugviel op "Spreker ?". De soundfile-fallback
        # hieronder is onafhankelijk van torchcodec en wordt daarom nu
        # ALTIJD toegepast, ongeacht of torchcodec importeerbaar lijkt.

        # Patch via sys.modules zodat pyannote.audio.core.io de fallback ziet
        import pyannote.audio.core.io as _io_mod
        _io_mod.AudioDecoder        = _AudioDecoder
        _io_mod.AudioStreamMetadata = _AudioStreamMetadata
        # KRITIEK: io.py checkt vooraf een module-level boolean
        # (TORCHCODEC_AVAILABLE, gezet bij import van pyannote.audio.core.io)
        # en gooit al een RuntimeError vóórdat AudioDecoder() ooit aangeroepen
        # wordt als deze False is. Zonder deze regel heeft het patchen van
        # AudioDecoder/AudioStreamMetadata hierboven dus geen enkel effect —
        # de fallback-klassen worden nooit bereikt.
        _io_mod.TORCHCODEC_AVAILABLE = True
        # Patch ook de torchcodec module zelf zodat lazy imports werken
        import types, sys
        _fake_tc = types.ModuleType("torchcodec")
        _fake_dec = types.ModuleType("torchcodec.decoders")
        _fake_dec.AudioDecoder        = _AudioDecoder
        _fake_dec.AudioStreamMetadata = _AudioStreamMetadata
        # Forceer overschrijven (niet setdefault): als torchcodec al eerder
        # succesvol geïmporteerd is door pyannote.audio.core.io zelf (de
        # bare "import torchcodec" bovenin dat bestand slaagt namelijk
        # los van of de native library werkt), staat de ECHTE module al
        # in sys.modules. setdefault zou dan niets doen en een eventuele
        # latere "from torchcodec.decoders import AudioDecoder" ergens
        # anders in de pyannote-codebase zou alsnog de kapotte, echte
        # decoder teruggeven.
        sys.modules["torchcodec"]          = _fake_tc
        sys.modules["torchcodec.decoders"] = _fake_dec
        log.info("pyannote in-memory patch toegepast (soundfile fallback)")
    except Exception as exc:
        log.warning("pyannote patch mislukt (niet kritiek): %s", exc)


# ---------------------------------------------------------------------------
# Update-check
# ---------------------------------------------------------------------------
def _check_update(callback: Callable[[str], None]) -> None:
    def _run():
        try:
            import urllib.request
            with urllib.request.urlopen(GITHUB_VERSION, timeout=5) as resp:
                remote = resp.read().decode().strip()
            local_parts  = [int(x) for x in __version__.split(".")]
            remote_parts = [int(x) for x in remote.split(".")]
            if remote_parts > local_parts:
                log.info("Update beschikbaar: v%s -> v%s", __version__, remote)
                callback(remote)
            else:
                log.debug("App is up-to-date (v%s)", __version__)
        except Exception as exc:
            log.debug("Update-check mislukt: %s", exc)
    threading.Thread(target=_run, daemon=True).start()


# ===========================================================================
# LAAG 1 — CONFIG
# ===========================================================================
class ConfigManager:
    APP_NAME = "TranscribeApp"
    DEFAULTS = {
        "language":      "nl",
        "model":         "large",
        "output_mode":   "3",
        "hf_token":      "",
        "max_speakers":  "auto",
        "diarize_model": "Nauwkeurig (aanbevolen)",
        "cpu_percent":   "75",
        "vad_mode":      "uit",
    }

    def __init__(self) -> None:
        self._config = configparser.ConfigParser()
        self._path = self._resolve_path()
        self._load()

    def _resolve_path(self) -> Path:
        base = Path(os.environ.get("APPDATA", Path.home())) if sys.platform == "win32" \
               else Path.home() / ".config"
        folder = base / self.APP_NAME
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "config.ini"

    def _load(self) -> None:
        self._config["app"] = self.DEFAULTS.copy()
        if self._path.exists():
            self._config.read(self._path, encoding="utf-8")

    def get(self, key: str) -> str:
        return self._config.get("app", key, fallback=self.DEFAULTS.get(key, ""))

    def set(self, key: str, value: str) -> None:
        self._config["app"][key] = value
        with open(self._path, "w", encoding="utf-8") as f:
            self._config.write(f)

    def path(self) -> Path:
        return self._path


# ===========================================================================
# LAAG 2 — AUDIO PREPROCESSOR
# ===========================================================================
class Preprocessor:
    SUPPORTED_EXTENSIONS = {
        ".mp3", ".mp4", ".wav", ".m4a", ".ogg", ".flac",
        ".webm", ".mkv", ".avi", ".mov",
    }
    _CF = 0x08000000 if sys.platform == "win32" else 0

    @staticmethod
    def _find_binary(name: str) -> Optional[str]:
        import shutil
        script_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
        local = script_dir / (name + (".exe" if sys.platform == "win32" else ""))
        if local.exists():
            return str(local)
        return shutil.which(name)

    @classmethod
    def check_ffmpeg(cls) -> dict[str, str]:
        result: dict[str, str] = {}
        for binary in ("ffmpeg", "ffprobe"):
            path = cls._find_binary(binary)
            if path is None:
                raise RuntimeError(f"{binary} niet gevonden.")
            out = subprocess.check_output(
                [path, "-version"], stderr=subprocess.STDOUT,
                creationflags=cls._CF, timeout=10,
            )
            result[binary] = out.decode(errors="replace").splitlines()[0]
        return result

    @classmethod
    def get_duration(cls, input_path: str) -> float:
        probe = cls._find_binary("ffprobe")
        if probe is None:
            return 0.0
        try:
            out = subprocess.check_output(
                [probe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", input_path],
                stderr=subprocess.DEVNULL, creationflags=cls._CF, timeout=30,
            )
            return float(out.strip())
        except Exception:
            return 0.0

    @classmethod
    def to_wav(cls, input_path: str, output_wav: str) -> str:
        ffmpeg = cls._find_binary("ffmpeg")
        if ffmpeg is None:
            raise RuntimeError("ffmpeg niet gevonden.")
        cmd = [ffmpeg, "-y", "-i", input_path,
               "-ar", "16000", "-ac", "1", "-f", "wav", output_wav]
        log.info("ffmpeg: %s -> WAV 16kHz mono", Path(input_path).name)
        result = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            creationflags=cls._CF, timeout=300,
        )
        if result.returncode != 0:
            err = result.stderr.decode(errors="replace")[-500:]
            raise RuntimeError(f"ffmpeg conversie mislukt:\n{err}")
        return output_wav


# ===========================================================================
# SYSTEEMBRONNEN — CPU/RAM-detectie voor de "CPU-toewijzing"-instelling
# ===========================================================================
_CPU_METER_PRIMED = False


def _detect_cpu_count() -> int:
    """Totaal aantal logische CPU-kernen op dit systeem."""
    return os.cpu_count() or 4


def _free_cpu_fraction() -> float:
    """Fractie (0.0-1.0) van de CPU die op dit moment vrij is.

    psutil.cpu_percent() moet eerst 'geprimed' worden: de allereerste
    aanroep levert geen bruikbare waarde op. Dat gebeurt hier eenmalig
    (blokkerend, 0.3s); alle volgende aanroepen zijn instant
    (niet-blokkerend) en meten het CPU-gebruik sinds de vorige aanroep.
    Geen psutil beschikbaar -> aanname "100% vrij" (het gekozen percentage
    slaat dan gewoon op het totaal aantal kernen).
    """
    global _CPU_METER_PRIMED
    try:
        import psutil
        if not _CPU_METER_PRIMED:
            psutil.cpu_percent(interval=0.3)
            _CPU_METER_PRIMED = True
            return 1.0
        used = psutil.cpu_percent(interval=None)
        return max(0.0, min(1.0, 1.0 - used / 100.0))
    except Exception:
        return 1.0


def _free_ram_info() -> tuple[float, float, float]:
    """(gebruikt_pct, vrij_GB, totaal_GB) op dit moment. Geen psutil -> nullen."""
    try:
        import psutil
        vm = psutil.virtual_memory()
        return vm.percent, vm.available / (1024 ** 3), vm.total / (1024 ** 3)
    except Exception:
        return 0.0, 0.0, 0.0


def _resolve_cpu_threads(percent: int, free_fraction: float, total_cores: int) -> int:
    """Rekent een percentage van de vrije CPU-capaciteit om naar een
    concreet aantal threads voor faster-whisper/pyannote."""
    budget = free_fraction * total_cores
    threads = round(budget * percent / 100.0)
    return max(1, min(threads, total_cores))


def _parse_cpu_percent(label: str) -> int:
    """Haalt het percentage uit een GUI-label als '75% van vrije CPU'."""
    try:
        return int(label.split("%")[0].strip())
    except (ValueError, IndexError):
        return 75


def _friendly_model_error(exc: Exception) -> str:
    """Herkent een netwerkgerelateerde fout bij het laden van een model
    (typisch: allereerste gebruik zonder internet, model nog niet lokaal
    gecached) en geeft dan een duidelijke uitleg i.p.v. de ruwe foutmelding."""
    text = str(exc).lower()
    network_hints = (
        "connection", "timed out", "timeout", "network", "resolve",
        "offline", "getaddrinfo", "max retries", "name or service",
        "newconnectionerror", "temporary failure",
    )
    if any(hint in text for hint in network_hints):
        return (
            "Geen internetverbinding en het model is nog niet eerder "
            "gedownload.\n\nBij het allereerste gebruik van deze app is "
            "eenmalig internet nodig om de taalmodellen op te halen "
            "(enkele honderden MB tot een paar GB, afhankelijk van het "
            "gekozen model). Daarna werkt alles volledig offline.\n\n"
            "Controleer de internetverbinding en probeer het opnieuw."
            f"\n\n(Technische melding: {exc})"
        )
    return str(exc)


# ===========================================================================
# LAAG 3 — OUTPUT FORMATTER
# ===========================================================================
class OutputFormatter:
    MODES = {
        "1": "Platte tekst",
        "2": "Tijdgestempeld",
        "3": "Spreker-labels",
        "4": "Ondertiteling (.srt)",
    }

    @staticmethod
    def format(segments: list[dict], mode: str, language: str = "nl") -> str:
        if mode == "1":
            return OutputFormatter._plain(segments)
        elif mode == "2":
            return OutputFormatter._timestamped(segments)
        elif mode == "3":
            return OutputFormatter._speaker(segments, language)
        elif mode == "4":
            return OutputFormatter._srt(segments)
        raise ValueError(f"Onbekende modus: {mode}")

    @staticmethod
    def _ts(sec: float) -> str:
        h, rem = divmod(int(sec), 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    @staticmethod
    def _plain(segments: list[dict]) -> str:
        return "\n".join(s.get("text", "").strip() for s in segments)

    @staticmethod
    def _timestamped(segments: list[dict]) -> str:
        return "\n".join(
            f"[{OutputFormatter._ts(s.get('start', 0.0))}] {s.get('text', '').strip()}"
            for s in segments
        )

    @staticmethod
    def _speaker(segments: list[dict], language: str) -> str:
        lines = []
        for s in segments:
            speaker = s.get("speaker", "Spreker ?")
            ts = OutputFormatter._ts(s.get("start", 0.0))
            lines.append(f"{speaker} [{ts}]: {s.get('text', '').strip()}")
        return "\n".join(lines)

    @staticmethod
    def _srt(segments: list[dict]) -> str:
        def srt_ts(sec: float) -> str:
            h, rem = divmod(int(sec), 3600)
            m, s = divmod(rem, 60)
            ms = int((sec - int(sec)) * 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
        lines = []
        for i, s in enumerate(segments, 1):
            lines += [str(i),
                      f"{srt_ts(s.get('start', 0.0))} --> {srt_ts(s.get('end', 0.0))}",
                      s.get("text", "").strip(), ""]
        return "\n".join(lines)

    @staticmethod
    def word_count(text: str) -> int:
        return len(text.split())


# ===========================================================================
# LAAG 4 — WORKERS
# ===========================================================================
ProgressCallback = Callable[[float, str], None]
ResultCallback   = Callable[[str, list[dict], Optional[str]], None]

DIARIZE_MODELS = {
    "Nauwkeurig (aanbevolen)":    "pyannote/speaker-diarization-3.1",
    "Sneller, minder nauwkeurig": "pyannote/speaker-diarization-community-1",
}

WHISPER_MODELS = ["medium", "large"]
MODEL_LABELS = {
    "medium": "Globaal-snel",
    "large":  "Nauwkeurig-langzaam",
}
MODE_LABELS = {
    "3": "Sprekerlabels",
    "2": "Tijdgestempeld",
}
# Gevoeligheid van de spraakdetectie (VAD) vóór transcriptie. Sommige
# opnames (bv. met ruisonderdrukking/automatische niveauregeling op het
# opnameapparaat) hebben een erg vlak volumeniveau, waardoor de standaard-
# VAD echte spraak als stilte beoordeelt en grote stukken audio overslaat
# (zichtbaar als ontbrekende stukken in het transcript). Deze instelling
# maakt dat aanpasbaar zonder dat de gebruiker een vad_mode hoeft te kennen.
VAD_LABELS = {
    "auto":     "Automatisch (sneller, kan stukken missen)",
    "gevoelig": "Gevoelig (bij zachte/vlakke opnames)",
    "uit":      "Uit (aanbevolen, meest volledig)",
}

SPEAKER_TIPS = """Tips voor een optimaal resultaat

Model
"Globaal-snel" is prima voor een snelle ruwe versie. Kies "Nauwkeurig-langzaam" \
als namen, vaktermen of een kloppende sprekerscheiding belangrijk zijn.

Max sprekers
Zet dit zo dicht mogelijk bij het werkelijke aantal deelnemers. Boven de \
±10 sprekers wordt onderscheid tussen stemmen onbetrouwbaar.

Voor betrouwbare sprekerherkenning
- Laat sprekers niet door elkaar heen praten — overlappende spraak is de \
belangrijkste oorzaak van foute sprekerlabels.
- Een korte stilte tussen twee sprekers (ruwweg een halve seconde) helpt \
de herkenning aanzienlijk.
- Zeer korte opnames (een paar seconden per spreker) leveren onbetrouwbare \
sprekerscheiding op — er is wat aaneengesloten spraak per spreker nodig.

Bekende beperking
Korte bevestigingen zoals "ja", "uhm" of "oké" tussen twee zinnen van een \
andere spreker worden soms gemist of aan de verkeerde spreker toegeschreven. \
Dit ligt aan het onderliggende spraakherkenningsmodel en is niet met \
instellingen op te lossen — gebruik "Bewerk transcript" om dit handmatig \
recht te zetten.

Na de transcriptie
Gebruik "Hernoem sprekers" om Spreker A/B te vervangen door echte namen, \
en "Bewerk transcript" om kleine fouten te corrigeren voordat je opslaat."""


class TranscribeWorker:
    def __init__(self, input_path: str, language: str, model: str,
                 output_mode: str, hf_token: str, max_speakers: Optional[int],
                 diarize_model: str,
                 on_progress: ProgressCallback,
                 on_result: ResultCallback,
                 cpu_threads: int = 0,
                 vad_mode: str = "auto") -> None:
        self.input_path    = input_path
        self.language      = language
        self.model         = model
        self.output_mode   = output_mode
        self.hf_token      = hf_token
        self.max_speakers  = max_speakers
        self.diarize_model = diarize_model
        self.on_progress   = on_progress
        self.on_result     = on_result
        # 0 = laat faster-whisper/ctranslate2 zelf de default kiezen
        # (zie _resolve_cpu_threads voor hoe de GUI dit invult).
        self.cpu_threads   = cpu_threads
        # "auto" | "gevoelig" | "uit" — zie VAD_LABELS hierboven.
        self.vad_mode      = vad_mode
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        try:
            self._pipeline()
        except Exception as exc:
            log.exception("Worker fout")
            self.on_result("", [], str(exc))

    def _pipeline(self) -> None:
        if not os.path.isfile(self.input_path):
            self.on_result("", [], f"Bestand niet gevonden: {self.input_path}")
            return
        ext = Path(self.input_path).suffix.lower()
        if ext not in Preprocessor.SUPPORTED_EXTENSIONS:
            self.on_result("", [], f"Niet-ondersteund formaat: {ext}")
            return

        self.on_progress(0.03, "Audioduur bepalen...")
        duration = Preprocessor.get_duration(self.input_path)
        log.info("Audioduur: %.1f sec", duration)

        if self._stop_event.is_set():
            return

        self.on_progress(0.08, "Audio converteren (ffmpeg)...")
        tmp_wav = tempfile.mktemp(suffix=".wav")
        try:
            Preprocessor.to_wav(self.input_path, tmp_wav)
        except Exception as exc:
            self.on_result("", [], f"Audio-conversie mislukt: {exc}")
            return

        if self._stop_event.is_set():
            _cleanup(tmp_wav)
            return

        # Vertaal "large" naar echte modelnaam (large-v3)
        model_name = "large-v3" if self.model == "large" else self.model

        self.on_progress(0.15, f"Whisper model laden ({self.model})...")
        try:
            from faster_whisper import WhisperModel
            fw_model = WhisperModel(model_name, device="cpu", compute_type="int8",
                                     cpu_threads=self.cpu_threads)
            log.info("WhisperModel geladen: %s (cpu_threads=%d)",
                     model_name, self.cpu_threads)
        except Exception as exc:
            _cleanup(tmp_wav)
            self.on_result("", [], f"Model laden mislukt:\n{_friendly_model_error(exc)}")
            return

        if self._stop_event.is_set():
            _cleanup(tmp_wav)
            return

        self.on_progress(0.20, "Transcriptie bezig...")
        lang = None if self.language == "auto" else self.language
        detected_lang = self.language
        try:
            # Modus 3: vad_filter altijd UIT + word_timestamps AAN
            # (Pyannote doet segmentatie op stemkenmerken per woord.)
            # Voor modus 1/2/4 is de VAD-gevoeligheid instelbaar via
            # self.vad_mode: "uit" schakelt 'm ook daar uit (langzamer,
            # transcribeert ook stiltes, maar mist gegarandeerd geen
            # spraak), "gevoelig" verlaagt de drempel voor opnames met een
            # vlak volumeniveau (zie VAD_LABELS hierboven voor de reden).
            use_vad = (self.output_mode != "3") and (self.vad_mode != "uit")
            if self.vad_mode == "gevoelig":
                vad_params = dict(threshold=0.2, min_silence_duration_ms=300,
                                   speech_pad_ms=400)
            else:
                vad_params = dict(min_silence_duration_ms=500)
            use_word_ts = (self.output_mode in ("2", "3", "4"))
            segments_gen, info = fw_model.transcribe(
                tmp_wav,
                language=lang,
                beam_size=5,
                word_timestamps=use_word_ts,
                vad_filter=use_vad,
                vad_parameters=vad_params if use_vad else {},
                # Voorkomt dat Whisper op onduidelijke/stille stukken in een
                # herhaallus van dezelfde (verzonnen) zin terechtkomt: zonder
                # dit decodeert elk blok van ~30s mede op basis van de tekst
                # van het vorige blok, waardoor een onzin-zin (bv. "Dank u
                # wel." bij stilte/ruis) als context doorwerkt en zichzelf
                # blijft herhalen. Geen gebruikerskeuze nodig: er is geen
                # scenario waarin je deze herhaallus juist zou willen.
                condition_on_previous_text=False,
                # Extra vangnet (alleen met word_timestamps mogelijk): bij
                # een vermoede hallucinatie tijdens een stil/onduidelijk stuk
                # van >2s wordt dat stuk overgeslagen i.p.v. opgevuld met
                # verzonnen tekst.
                hallucination_silence_threshold=2.0 if use_word_ts else None,
            )
            detected_lang = info.language
            log.info("Taal gedetecteerd: %s (%.0f%%)",
                     info.language, info.language_probability * 100)

            segments: list[dict] = []
            for seg in segments_gen:
                if self._stop_event.is_set():
                    break
                seg_dict = {
                    "start": seg.start,
                    "end":   seg.end,
                    "text":  seg.text,
                }
                if self.output_mode == "3" and seg.words:
                    seg_dict["words"] = [(w.start, w.end, w.word) for w in seg.words]
                segments.append(seg_dict)
                if duration > 0:
                    fraction = 0.20 + (seg.end / duration) * 0.55
                    self.on_progress(
                        min(fraction, 0.75),
                        f"[{OutputFormatter._ts(seg.start)}] {seg.text.strip()[:60]}"
                    )

        except Exception as exc:
            _cleanup(tmp_wav)
            self.on_result("", [], f"Transcriptie mislukt: {exc}")
            return

        if self._stop_event.is_set():
            _cleanup(tmp_wav)
            return

        if self.output_mode == "3":
            self.on_progress(0.78, "Sprekerherkenning laden...")
            if not self.hf_token:
                _cleanup(tmp_wav)
                self.on_result("", [], "HuggingFace-token vereist voor sprekerherkenning.\n"
                                       "Vul het in via Instellingen.")
                return
            try:
                segments = self._diarize(segments, tmp_wav)
            except Exception as exc:
                log.error("Diarisatie mislukt: %s", exc, exc_info=True)
                self.on_progress(0.90, f"Diarisatie mislukt: {_friendly_model_error(exc)}")
                for s in segments:
                    s["speaker"] = "Spreker ?"

        self.on_progress(0.95, "Uitvoer opmaken...")
        out_lang = self.language if self.language != "auto" else detected_lang
        transcript = OutputFormatter.format(segments, self.output_mode, out_lang)

        _cleanup(tmp_wav)
        self.on_progress(1.00, "Gereed.")
        self.on_result(transcript, segments, None)

    def _diarize(self, segments: list[dict], wav_path: str) -> list[dict]:
        import warnings as _w
        _w.filterwarnings("ignore", message="torchcodec")
        _w.filterwarnings("ignore", message="std():")
        from pyannote.audio import Pipeline
        import torch

        model_id = DIARIZE_MODELS.get(self.diarize_model,
                                      "pyannote/speaker-diarization-3.1")
        log.info("Diarisatie-model: %s", model_id)
        self.on_progress(0.80, f"Diarisatie laden ({self.diarize_model})...")

        pipeline = Pipeline.from_pretrained(model_id, token=self.hf_token)
        if self.cpu_threads > 0:
            torch.set_num_threads(self.cpu_threads)
        pipeline.to(torch.device("cpu"))

        try:
            log.info("Diarisatie hyperparameters (geinstantieerd): %s",
                      pipeline.parameters(instantiated=True))
        except Exception as _e:
            log.info("Kon diarisatie hyperparameters niet ophalen: %s", _e)

        self.on_progress(0.88, "Sprekers herkennen...")
        kwargs: dict = {}
        if self.max_speakers is not None:
            kwargs["min_speakers"] = 1
            kwargs["max_speakers"] = self.max_speakers
            log.info("Sprekers hint: 1 - %d", self.max_speakers)
        else:
            log.info("Sprekers: automatische detectie")

        diarization = pipeline(wav_path, **kwargs)

        # Beide pyannote API versies ondersteunen:
        # speaker-diarization-3.1         → Annotation    → .itertracks(yield_label=True)
        # speaker-diarization-community-1 → DiarizeOutput → .speaker_diarization
        tracks: list[tuple] = []
        if hasattr(diarization, "itertracks"):
            for turn, _, speaker in diarization.itertracks(yield_label=True):
                tracks.append((turn, speaker))
        elif hasattr(diarization, "speaker_diarization"):
            for turn, speaker in diarization.speaker_diarization:
                tracks.append((turn, speaker))
        else:
            log.error("Onbekend diarisatie-type: %s", type(diarization))

        unique = set(sp for _, sp in tracks)
        log.info("Tracks: %d | Unieke sprekers: %d (%s)",
                 len(tracks), len(unique), sorted(unique))
        for _t, _sp in tracks:
            log.debug("  raw track: %.3f-%.3fs (%.3fs) -> %s",
                      _t.start, _t.end, _t.end - _t.start, _sp)

        if not tracks:
            for seg in segments:
                seg["speaker"] = "Spreker ?"
            return segments

        speaker_map: dict[str, str] = {}
        speaker_counter = 0

        def _label(raw_speaker: str) -> str:
            nonlocal speaker_counter
            if raw_speaker not in speaker_map:
                speaker_counter += 1
                speaker_map[raw_speaker] = f"Spreker {chr(64 + speaker_counter)}"
            return speaker_map[raw_speaker]

        def _best_for(t_start: float, t_end: float) -> str:
            """Geeft de best passende spreker voor tijdvak [t_start, t_end]."""
            best_sp, best_ov = None, 0.0
            for turn, sp in tracks:
                ov = min(turn.end, t_end) - max(turn.start, t_start)
                if ov > best_ov:
                    best_ov, best_sp = ov, sp
            if best_sp is None:
                mid = (t_start + t_end) / 2.0
                best_sp = min(tracks,
                              key=lambda x: abs((x[0].start + x[0].end) / 2 - mid))[1]
            return _label(best_sp)

        # ── Woord-niveau matching (Sprekerlabels met word_timestamps) ──
        has_words = any("words" in seg for seg in segments)
        if has_words:
            log.info("Woord-niveau diarisatie")
            word_entries: list[tuple] = []
            for seg in segments:
                words = seg.get("words") or []
                if words:
                    for w_start, w_end, w_text in words:
                        word_entries.append((w_start, w_end, w_text,
                                             _best_for(w_start, w_end)))
                else:
                    word_entries.append((seg["start"], seg["end"], seg["text"],
                                         _best_for(seg["start"], seg["end"])))

            # Groepeer aaneengesloten woorden van dezelfde spreker
            new_segs: list[dict] = []
            if word_entries:
                g_sp    = word_entries[0][3]
                g_start = word_entries[0][0]
                g_end   = word_entries[0][1]
                g_text  = word_entries[0][2]
                for w_start, w_end, w_text, sp in word_entries[1:]:
                    if sp == g_sp:
                        g_end   = w_end
                        g_text += w_text
                    else:
                        new_segs.append({"start": g_start, "end": g_end,
                                          "text": g_text.strip(), "speaker": g_sp})
                        g_sp, g_start, g_end, g_text = sp, w_start, w_end, w_text
                new_segs.append({"start": g_start, "end": g_end,
                                  "text": g_text.strip(), "speaker": g_sp})

            log.info("Woord-diarisatie: %d segmenten | Sprekermap: %s",
                     len(new_segs), speaker_map)
            return new_segs

        # ── Segment-niveau matching (fallback zonder word_timestamps) ──
        log.info("Segment-niveau diarisatie")
        for seg in segments:
            seg["speaker"] = _best_for(seg["start"], seg["end"])
        log.info("Sprekermap: %s", speaker_map)
        return segments


class ExportWorker:
    def __init__(self, text: str, output_path: str,
                 on_done: Callable[[bool, str], None]) -> None:
        self.text        = text
        self.output_path = output_path
        self.on_done     = on_done

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            path = Path(self.output_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write(self.text)
            self.on_done(True, str(path))
        except Exception as exc:
            self.on_done(False, str(exc))


def _cleanup(path: str) -> None:
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def _format_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    m, s = divmod(seconds, 60)
    return f"{m}m {s:02d}s"


# ===========================================================================
# LAAG 5 — GUI
# ===========================================================================
def _build_gui(controller: "AppController"):
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD
        root = TkinterDnD.Tk()
    except ImportError:
        import tkinter as tk
        root = tk.Tk()
        DND_FILES = None

    import tkinter as tk
    from tkinter import filedialog, ttk

    root.title(APP_TITLE)
    root.geometry("860x960")
    root.minsize(740, 880)
    controller.root = root

    _icon = _resolve_icon()
    if _icon:
        try:
            root.iconbitmap(_icon)
        except Exception:
            pass

    root.bind("<Escape>", lambda _e: controller.stop_transcription())

    C_BG     = "#F5F5F5"
    C_PANEL  = "#FFFFFF"
    C_ACCENT = "#2563A8"
    C_BTN    = "#2563A8"
    C_BTN_FG = "#FFFFFF"
    C_BORDER = "#CCCCCC"
    C_TEXT   = "#1A1A1A"
    C_MUTED  = "#666666"
    C_GREEN  = "#1B6B3A"
    C_RED    = "#8B1A1A"
    C_LOCK   = "#E8F0FE"

    root.configure(bg=C_BG)

    # Bovenste balk
    top_bar = tk.Frame(root, bg=C_ACCENT, height=48)
    top_bar.pack(fill=tk.X)
    top_bar.pack_propagate(False)
    tk.Label(top_bar, text=APP_TITLE, bg=C_ACCENT, fg=C_BTN_FG,
             font=("Segoe UI", 14, "bold"), padx=16).pack(side=tk.LEFT, pady=10)
    tk.Label(top_bar, text="lokale AI-transcriptie", bg=C_ACCENT, fg="#B8D4F0",
             font=("Segoe UI", 10)).pack(side=tk.LEFT, pady=10)

    main = tk.Frame(root, bg=C_BG)
    main.pack(fill=tk.BOTH, expand=True, padx=12, pady=10)

    left  = tk.Frame(main, bg=C_BG, width=320)
    right = tk.Frame(main, bg=C_BG)
    left.pack(side=tk.LEFT, fill=tk.BOTH, padx=(0, 8))
    right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    left.pack_propagate(False)

    def card(parent, title):
        f = tk.LabelFrame(parent, text=title, bg=C_PANEL, fg=C_ACCENT,
                          font=("Segoe UI", 9, "bold"),
                          relief=tk.GROOVE, bd=1, padx=10, pady=8)
        f.pack(fill=tk.X, pady=(0, 6))
        return f

    def labeled_combo(parent, label_text, var, values, default):
        row = tk.Frame(parent, bg=C_PANEL)
        row.pack(fill=tk.X, pady=3)
        tk.Label(row, text=label_text, bg=C_PANEL, fg=C_TEXT,
                 font=("Segoe UI", 9), width=14, anchor="w").pack(side=tk.LEFT)
        combo = ttk.Combobox(row, textvariable=var, values=values,
                             state="readonly", width=16)
        combo.set(default)
        combo.pack(side=tk.LEFT)
        return combo

    # ── Invoerbestand ────────────────────────────────────────────────
    card_file = card(left, "Invoerbestand")
    drop_zone = tk.Label(card_file,
                         text="Sleep een bestand hierheen\nof klik om te bladeren",
                         bg="#EBF2FB", fg=C_ACCENT, font=("Segoe UI", 9),
                         relief=tk.GROOVE, bd=1, width=28, height=4, cursor="hand2")
    drop_zone.pack(fill=tk.X, pady=(0, 6))

    controller._file_var = tk.StringVar(value="")
    tk.Label(card_file, textvariable=controller._file_var, bg=C_PANEL, fg=C_MUTED,
             font=("Segoe UI", 8), wraplength=280, anchor="w").pack(fill=tk.X)

    def _on_browse():
        path = filedialog.askopenfilename(
            title="Kies audiobestand",
            filetypes=[("Audio/Video",
                        "*.mp3 *.mp4 *.wav *.m4a *.ogg *.flac *.webm *.mkv *.avi *.mov"),
                       ("Alle bestanden", "*.*")])
        if path:
            controller.set_input_file(path)

    drop_zone.bind("<Button-1>", lambda _e: _on_browse())
    if DND_FILES:
        def _on_drop(event):
            raw = event.data.strip()
            path = raw.strip("{}") if raw.startswith("{") else raw.split()[0]
            controller.set_input_file(path)
        drop_zone.drop_target_register(DND_FILES)
        drop_zone.dnd_bind("<<Drop>>", _on_drop)

    tk.Button(card_file, text="Bladeren...", bg=C_BTN, fg=C_BTN_FG,
              font=("Segoe UI", 9), relief=tk.FLAT,
              activebackground="#1A3A5C", activeforeground=C_BTN_FG,
              command=_on_browse).pack(fill=tk.X, pady=(6, 0))

    # ── Instellingen ─────────────────────────────────────────────────
    card_settings = card(left, "Instellingen")
    controller._lang_var          = tk.StringVar()
    controller._model_var         = tk.StringVar()
    controller._mode_var          = tk.StringVar()
    controller._vad_var           = tk.StringVar()
    controller._max_speakers_var  = tk.StringVar()
    controller._diarize_model_var = tk.StringVar()

    LANG_LABELS = {
        "nl":   "nl — Nederlands",
        "en":   "en — Engels",
        "auto": "auto — Automatisch",
    }
    saved_lang = controller.config.get("language")
    labeled_combo(card_settings, "Taal:", controller._lang_var,
                  ["nl — Nederlands", "en — Engels", "auto — Automatisch"],
                  LANG_LABELS.get(saved_lang, "nl — Nederlands"))

    saved_model = controller.config.get("model")
    labeled_combo(card_settings, "Model:", controller._model_var,
                  list(MODEL_LABELS.values()),
                  MODEL_LABELS.get(saved_model, "Nauwkeurig-langzaam"))

    labeled_combo(card_settings, "Uitvoermodus:", controller._mode_var,
                  list(MODE_LABELS.values()),
                  MODE_LABELS["3"])

    saved_vad = controller.config.get("vad_mode")
    labeled_combo(card_settings, "Spraakdetectie:", controller._vad_var,
                  list(VAD_LABELS.values()),
                  VAD_LABELS.get(saved_vad, VAD_LABELS["auto"]))

    # Diarisatie-model is niet meer instelbaar in de GUI — altijd de
    # nauwkeurige pipeline (gaf in tests geen ander resultaat dan de
    # "snellere" variant, dus die keuze voegde niets toe).
    controller._diarize_model_var.set("Nauwkeurig (aanbevolen)")

    # Max sprekers
    spk_row = tk.Frame(card_settings, bg=C_PANEL)
    spk_row.pack(fill=tk.X, pady=3)
    tk.Label(spk_row, text="Max sprekers:", bg=C_PANEL, fg=C_TEXT,
             font=("Segoe UI", 9), width=14, anchor="w").pack(side=tk.LEFT)
    saved_spk = controller.config.get("max_speakers")
    controller._max_speakers_var.set(saved_spk if saved_spk else "auto")
    tk.Entry(spk_row, textvariable=controller._max_speakers_var,
             font=("Segoe UI", 9), width=6,
             bg=C_PANEL, fg=C_TEXT).pack(side=tk.LEFT)
    tk.Label(spk_row, text="(auto of 1-10)", bg=C_PANEL, fg=C_MUTED,
             font=("Segoe UI", 8)).pack(side=tk.LEFT, padx=(6, 0))

    # HF-token
    tk.Label(card_settings, text="HF-token (Sprekerlabels):", bg=C_PANEL, fg=C_TEXT,
             font=("Segoe UI", 9), anchor="w").pack(fill=tk.X, pady=(6, 0))
    token_frame = tk.Frame(card_settings, bg=C_PANEL)
    token_frame.pack(fill=tk.X)

    controller._token_var    = tk.StringVar(value=controller.config.get("hf_token"))
    controller._token_locked = tk.BooleanVar(value=True)

    hf_entry = tk.Entry(token_frame, textvariable=controller._token_var,
                        show="*", font=("Segoe UI", 9),
                        state="disabled",
                        disabledbackground=C_LOCK,
                        disabledforeground=C_MUTED)
    hf_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)

    def _toggle_token_lock():
        if controller._token_locked.get():
            hf_entry.config(state="normal", bg=C_PANEL)
            lock_btn.config(text="Vergrendel")
            controller._token_locked.set(False)
        else:
            controller.config.set("hf_token", controller._token_var.get())
            hf_entry.config(state="disabled",
                            disabledbackground=C_LOCK,
                            disabledforeground=C_MUTED)
            lock_btn.config(text="Wijzig")
            controller._token_locked.set(True)

    lock_btn = tk.Button(token_frame, text="Wijzig",
                         bg=C_BG, fg=C_ACCENT,
                         font=("Segoe UI", 8), relief=tk.GROOVE, bd=1,
                         command=_toggle_token_lock)
    lock_btn.pack(side=tk.LEFT, padx=(4, 0))

    tk.Label(card_settings,
             text="Klik 'Wijzig' om token te bewerken, 'Vergrendel' om op te slaan",
             bg=C_PANEL, fg=C_MUTED, font=("Segoe UI", 7),
             wraplength=270, justify="left").pack(anchor="w")

    # ── Systeembronnen ───────────────────────────────────────────────
    card_resources = card(left, "Systeembronnen")

    controller._cpu_meter_var = tk.StringVar(value="CPU: meten...")
    controller._ram_meter_var = tk.StringVar(value="RAM: meten...")
    tk.Label(card_resources, textvariable=controller._cpu_meter_var,
             bg=C_PANEL, fg=C_TEXT, font=("Segoe UI", 8),
             anchor="w").pack(fill=tk.X)
    tk.Label(card_resources, textvariable=controller._ram_meter_var,
             bg=C_PANEL, fg=C_TEXT, font=("Segoe UI", 8),
             anchor="w").pack(fill=tk.X, pady=(0, 4))

    controller._cpu_percent_var = tk.StringVar()
    saved_cpu_pct = controller.config.get("cpu_percent")
    cpu_pct_options = ["25% van vrije CPU", "50% van vrije CPU",
                        "75% van vrije CPU", "100% van vrije CPU"]
    cpu_pct_default = next(
        (o for o in cpu_pct_options if o.startswith(f"{saved_cpu_pct}%")),
        "75% van vrije CPU")
    controller._cpu_pct_combo = labeled_combo(
        card_resources, "CPU-toewijzing:", controller._cpu_percent_var,
        cpu_pct_options, cpu_pct_default)

    cpu_pct_info = tk.Label(card_resources, text="", bg=C_PANEL, fg=C_MUTED,
                            font=("Segoe UI", 7), wraplength=270,
                            justify="left", anchor="w")
    cpu_pct_info.pack(fill=tk.X, pady=(2, 0))

    def _update_cpu_pct_info(*_):
        pct = _parse_cpu_percent(controller._cpu_percent_var.get())
        threads = _resolve_cpu_threads(
            pct, controller._last_free_fraction, controller._total_cores)
        cpu_pct_info.config(
            text=f"Bij {pct}%: {threads} van {controller._total_cores} "
                 f"kernen voor transcriptie (vergrendeld zodra deze start).")

    controller._cpu_percent_var.trace_add("write", _update_cpu_pct_info)
    controller._update_cpu_pct_info = _update_cpu_pct_info
    _update_cpu_pct_info()

    # ── Uitvoer ──────────────────────────────────────────────────────
    card_output = card(left, "Uitvoer")
    controller._output_var = tk.StringVar(value="")
    tk.Entry(card_output, textvariable=controller._output_var,
             font=("Segoe UI", 8), state="readonly",
             disabledbackground=C_PANEL,
             disabledforeground=C_MUTED).pack(fill=tk.X, pady=(0, 4))

    def _on_output_browse():
        path = filedialog.asksaveasfilename(
            title="Opslaan als...", defaultextension=".txt",
            filetypes=[("Tekstbestand", "*.txt"), ("Alle", "*.*")])
        if path:
            controller._output_var.set(path)

    tk.Button(card_output, text="Kies locatie...", bg=C_BTN, fg=C_BTN_FG,
              font=("Segoe UI", 9), relief=tk.FLAT,
              activebackground="#1A3A5C", activeforeground=C_BTN_FG,
              command=_on_output_browse).pack(fill=tk.X, pady=(0, 6))

    # ── Acties ───────────────────────────────────────────────────────
    card_actions = card(left, "Acties")

    controller._btn_start = tk.Button(
        card_actions, text="Start transcriptie",
        bg=C_GREEN, fg=C_BTN_FG, font=("Segoe UI", 10, "bold"),
        relief=tk.FLAT, activebackground="#0F4527", activeforeground=C_BTN_FG,
        command=controller.start_transcription)
    controller._btn_start.pack(fill=tk.X, pady=(0, 4))

    controller._btn_stop = tk.Button(
        card_actions, text="Stop  [Esc]",
        bg=C_RED, fg=C_BTN_FG, font=("Segoe UI", 9), relief=tk.FLAT,
        activebackground="#5C0E0E", activeforeground=C_BTN_FG,
        state=tk.DISABLED, command=controller.stop_transcription)
    controller._btn_stop.pack(fill=tk.X, pady=(0, 4))

    btn_row = tk.Frame(card_actions, bg=C_PANEL)
    btn_row.pack(fill=tk.X, pady=(0, 4))
    for label, cmd in [
        ("Kopieer",      controller.copy_to_clipboard),
        ("Open bestand", controller.open_output_file),
        ("Open map",     controller.open_output_folder),
        ("Open log",     controller.open_log_file),
    ]:
        tk.Button(btn_row, text=label, bg=C_BG, fg=C_TEXT,
                  font=("Segoe UI", 8), relief=tk.GROOVE, bd=1,
                  command=cmd).pack(side=tk.LEFT, expand=True,
                                    fill=tk.X, padx=2)

    controller._btn_edit = tk.Button(
        card_actions, text="Bewerk transcript",
        bg=C_BG, fg=C_ACCENT,
        font=("Segoe UI", 9, "bold"), relief=tk.GROOVE, bd=1,
        command=controller.toggle_edit_mode)
    controller._btn_edit.pack(fill=tk.X, pady=(0, 2))

    tk.Button(card_actions, text="Hernoem sprekers",
              bg=C_BG, fg=C_ACCENT,
              font=("Segoe UI", 9, "bold"), relief=tk.GROOVE, bd=1,
              command=controller.rename_speakers).pack(fill=tk.X, pady=(0, 2))

    tips_label = tk.Label(card_actions, text="ⓘ Tips voor beste resultaat",
                          bg=C_PANEL, fg=C_MUTED, font=("Segoe UI", 8, "underline"),
                          cursor="hand2", anchor="w")
    tips_label.pack(fill=tk.X, pady=(0, 4))
    tips_label.bind("<Button-1>", lambda _e: controller.show_speaker_tips())

    # ── Voortgang ────────────────────────────────────────────────────
    prog_frame = tk.Frame(right, bg=C_BG)
    prog_frame.pack(fill=tk.X, pady=(0, 6))
    tk.Label(prog_frame, text="Voortgang:", bg=C_BG, fg=C_MUTED,
             font=("Segoe UI", 8)).pack(anchor="w")
    controller._progress_canvas = tk.Canvas(
        prog_frame, height=18, bg=C_BORDER, bd=0, highlightthickness=0)
    controller._progress_canvas.pack(fill=tk.X, pady=2)
    controller._progress_bar = controller._progress_canvas.create_rectangle(
        0, 0, 0, 18, fill=C_ACCENT, outline="")
    controller._status_var = tk.StringVar(value="Gereed.")
    tk.Label(prog_frame, textvariable=controller._status_var,
             bg=C_BG, fg=C_MUTED, font=("Segoe UI", 8),
             anchor="w").pack(fill=tk.X)

    # ── Preview ──────────────────────────────────────────────────────
    preview_frame = tk.Frame(right, bg=C_PANEL, relief=tk.GROOVE, bd=1)
    preview_frame.pack(fill=tk.BOTH, expand=True)
    controller._preview_text = tk.Text(
        preview_frame, font=("Segoe UI", 10), bg=C_PANEL, fg=C_TEXT,
        wrap=tk.WORD, relief=tk.FLAT, padx=8, pady=8,
        insertbackground=C_TEXT)
    scrollbar = tk.Scrollbar(preview_frame,
                             command=controller._preview_text.yview)
    controller._preview_text.configure(yscrollcommand=scrollbar.set)
    scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
    controller._preview_text.pack(fill=tk.BOTH, expand=True)
    controller._preview_text.insert("1.0",
                                    "Transcript verschijnt hier na transcriptie...")
    controller._preview_text.config(state=tk.DISABLED)

    # ── Statusbalk ───────────────────────────────────────────────────
    tk.Frame(root, bg=C_BORDER, height=1).pack(fill=tk.X)
    status_bar = tk.Frame(root, bg=C_BG)
    status_bar.pack(fill=tk.X, pady=2)

    controller._update_label = tk.Label(
        status_bar, text="", bg=C_BG, fg="#E67E22",
        font=("Segoe UI", 8, "underline"), cursor="hand2")
    controller._update_label.pack(side=tk.RIGHT, padx=8)

    tk.Label(status_bar,
             text=f"{APP_TITLE} · faster-whisper · pyannote · volledig offline · © 2026 Richard van der Veer",
             bg=C_BG, fg=C_MUTED,
             font=("Segoe UI", 8)).pack(side=tk.LEFT, padx=(8, 0))

    github_link = tk.Label(status_bar, text="· GitHub",
                            bg=C_BG, fg=C_MUTED,
                            font=("Segoe UI", 8, "underline"), cursor="hand2")
    github_link.pack(side=tk.LEFT, padx=(2, 8))
    github_link.bind(
        "<Button-1>",
        lambda _e: subprocess.Popen(["start", GITHUB_PROJECT_URL], shell=True))

    controller._stats_var = tk.StringVar(value="")
    tk.Label(status_bar, textvariable=controller._stats_var,
             bg=C_BG, fg=C_MUTED,
             font=("Segoe UI", 8)).pack(side=tk.RIGHT, padx=8)

    root.protocol("WM_DELETE_WINDOW", controller.on_close)
    root.after(200, controller._refresh_resource_meters)
    return root


# ===========================================================================
# LAAG 6 — CONTROLLER
# ===========================================================================
class AppController:
    def __init__(self) -> None:
        self.config  = ConfigManager()
        self.root    = None
        self._worker: Optional[TranscribeWorker] = None
        self._current_transcript: str = ""
        self._current_segments: list[dict] = []
        self._edit_mode: bool = False
        self._start_time: Optional[float] = None

        self._file_var           = None
        self._lang_var           = None
        self._model_var          = None
        self._mode_var           = None
        self._token_var          = None
        self._token_locked       = None
        self._output_var         = None
        self._max_speakers_var   = None
        self._diarize_model_var  = None
        self._status_var         = None
        self._stats_var          = None
        self._update_label       = None
        self._preview_text       = None
        self._progress_canvas    = None
        self._progress_bar       = None
        self._btn_start          = None
        self._btn_stop           = None
        self._btn_edit           = None

        # Systeembronnen (CPU/RAM-toewijzing)
        self._total_cores         = _detect_cpu_count()
        self._last_free_fraction  = 1.0
        self._cpu_meter_var       = None
        self._ram_meter_var       = None
        self._cpu_percent_var     = None
        self._cpu_pct_combo       = None
        self._update_cpu_pct_info = None
        self._cpu_meter_job       = None

    def set_input_file(self, path: str) -> None:
        ext = Path(path).suffix.lower()
        if ext not in Preprocessor.SUPPORTED_EXTENSIONS:
            self._show_error(f"Niet-ondersteund formaat: {ext}")
            return
        self._file_var.set(path)
        # Altijd herberekenen op basis van het nieuwe bestand. Eerder werd
        # dit alleen gezet als het veld nog leeg was, waardoor na de eerste
        # transcriptie elk volgend bestand de output van het vorige bestand
        # overschreef (bug, gemeld door gebruiker).
        self._output_var.set(str(Path(path).with_suffix(".txt")))
        if self.root:
            self.root.title(f"{APP_TITLE} — {Path(path).name}")

    def _parse_max_speakers(self) -> Optional[int]:
        raw = (self._max_speakers_var.get()
               if self._max_speakers_var else "auto").strip().lower()
        if raw in ("", "auto", "0"):
            return None
        try:
            return max(1, min(int(raw), 10))
        except ValueError:
            return None

    def start_transcription(self) -> None:
        input_path = self._file_var.get() if self._file_var else ""
        if not input_path:
            self._show_error("Kies eerst een audiobestand.")
            return
        if not os.path.isfile(input_path):
            self._show_error(f"Bestand niet gevonden:\n{input_path}")
            return

        output_path = self._output_var.get() or \
                      str(Path(input_path).with_suffix(".txt"))
        self._output_var.set(output_path)

        lang          = (self._lang_var.get()  or "nl — Nederlands").split(" ")[0]
        model_label   = (self._model_var.get() or "Nauwkeurig-langzaam")
        model         = next((k for k, v in MODEL_LABELS.items()
                              if v == model_label), "large")
        mode_label    = (self._mode_var.get() or MODE_LABELS["3"])
        mode          = next((k for k, v in MODE_LABELS.items()
                              if v == mode_label), "3")
        vad_label     = (self._vad_var.get() if self._vad_var else VAD_LABELS["auto"])
        vad_mode      = next((k for k, v in VAD_LABELS.items()
                              if v == vad_label), "auto")
        token         = self._token_var.get() if self._token_var else ""
        max_speakers  = self._parse_max_speakers()
        diarize_model = (self._diarize_model_var.get()
                         if self._diarize_model_var
                         else "Nauwkeurig (aanbevolen)")

        self.config.set("language", lang)
        self.config.set("model", model)
        self.config.set("max_speakers",
                        self._max_speakers_var.get()
                        if self._max_speakers_var else "auto")
        self.config.set("diarize_model", diarize_model)
        self.config.set("vad_mode", vad_mode)

        cpu_percent = _parse_cpu_percent(
            self._cpu_percent_var.get() if self._cpu_percent_var else "75%")
        self.config.set("cpu_percent", str(cpu_percent))
        cpu_threads = _resolve_cpu_threads(
            cpu_percent, self._last_free_fraction, self._total_cores)
        log.info("CPU-toewijzing: %d%% van vrije capaciteit -> %d threads "
                 "(van %d kernen totaal)",
                 cpu_percent, cpu_threads, self._total_cores)

        self._start_time = time.time()
        self._stats_var.set("")
        self._set_busy(True)
        self._update_progress(0.0, "Transcriptie starten...")

        filename = Path(input_path).name
        if self.root:
            self.root.title(f"{APP_TITLE} (0%) — {filename}")

        self._worker = TranscribeWorker(
            input_path=input_path, language=lang, model=model,
            output_mode=mode, hf_token=token, max_speakers=max_speakers,
            diarize_model=diarize_model,
            on_progress=self._on_progress, on_result=self._on_result,
            cpu_threads=cpu_threads, vad_mode=vad_mode,
        )
        self._worker.start()

    def stop_transcription(self) -> None:
        if self._worker and self._worker.is_alive():
            self._worker.stop()
        self._set_busy(False)
        self._update_progress(0.0, "Gestopt door gebruiker.")
        self._start_time = None
        filename = Path(self._file_var.get()).name \
                   if self._file_var and self._file_var.get() else ""
        if self.root:
            self.root.title(
                f"{APP_TITLE}{' — ' + filename if filename else ''}")

    def copy_to_clipboard(self) -> None:
        if self.root and self._current_transcript:
            self.root.clipboard_clear()
            self.root.clipboard_append(self._current_transcript)
            self._update_status("Tekst gekopieerd naar klembord.")

    def open_output_file(self) -> None:
        path = self._output_var.get() if self._output_var else ""
        if path and os.path.isfile(path):
            os.startfile(path) if sys.platform == "win32" \
                else subprocess.Popen(["xdg-open", path])
        else:
            self._show_error("Outputbestand nog niet aangemaakt.")

    def open_output_folder(self) -> None:
        path = self._output_var.get() if self._output_var else ""
        folder = str(Path(path).parent) if path else ""
        if folder and os.path.isdir(folder):
            subprocess.Popen(["explorer", folder]) if sys.platform == "win32" \
                else subprocess.Popen(["xdg-open", folder])
        else:
            self._show_error("Outputmap niet gevonden.")

    def open_log_file(self) -> None:
        """Open het logbestand in de standaard teksteditor."""
        try:
            if sys.platform == "win32":
                os.startfile(str(_LOG_PATH))
            else:
                import subprocess
                subprocess.Popen(["xdg-open", str(_LOG_PATH)])
        except Exception as exc:
            self._show_error(f"Logbestand niet gevonden:\n{_LOG_PATH}\n{exc}")

    def toggle_edit_mode(self) -> None:
        import tkinter as tk
        if not self._preview_text:
            return
        self._edit_mode = not self._edit_mode
        if self._edit_mode:
            self._preview_text.config(state=tk.NORMAL, bg="#FFFDE7")
            if self._btn_edit:
                self._btn_edit.config(text="Vergrendel transcript")
            self._update_status(
                "Bewerkingsmodus — wijzig het transcript, klik 'Vergrendel' om op te slaan.")
        else:
            self._current_transcript = self._preview_text.get(
                "1.0", tk.END).rstrip()
            self._preview_text.config(state=tk.DISABLED, bg="#FFFFFF")
            if self._btn_edit:
                self._btn_edit.config(text="Bewerk transcript")
            self._update_status("Transcript vergrendeld en bijgewerkt.")
            output_path = self._output_var.get() if self._output_var else ""
            if output_path and self._current_transcript:
                ExportWorker(self._current_transcript,
                             str(Path(output_path).with_suffix(".txt")),
                             self._on_export_done).start()

    def show_speaker_tips(self) -> None:
        import tkinter.messagebox as mb
        mb.showinfo("Tips voor beste resultaat", SPEAKER_TIPS, parent=self.root)

    def rename_speakers(self) -> None:
        import tkinter.simpledialog as sd

        if not self._current_transcript:
            self._show_error("Geen transcript aanwezig om te bewerken.")
            return

        speakers = sorted(set(re.findall(
            r"Spreker (?:[A-Z]|\?)", self._current_transcript)))
        if not speakers:
            self._show_error(
                "Geen spreker-labels gevonden.\n"
                "Gebruik uitvoermodus 'Sprekerlabels' voor sprekerherkenning."
            )
            return

        renamed: dict[str, str] = {}
        for speaker in speakers:
            name = sd.askstring(
                "Spreker hernoemen",
                f"Naam voor '{speaker}':\n(leeg laten = niet wijzigen)",
                parent=self.root,
            )
            if name and name.strip():
                renamed[speaker] = name.strip()

        if not renamed:
            self._update_status("Geen wijzigingen aangebracht.")
            return

        new_transcript = self._current_transcript
        for old, new in sorted(renamed.items(),
                                key=lambda x: len(x[0]), reverse=True):
            new_transcript = re.sub(
                r'(?<!\w)' + re.escape(old) + r'(?!\w)',
                new, new_transcript
            )

        self._current_transcript = new_transcript
        self._show_transcript(new_transcript)
        self._update_status(
            "Bijgewerkt: " +
            ", ".join(f"{o} -> {n}" for o, n in renamed.items())
        )

        output_path = self._output_var.get() if self._output_var else ""
        if output_path:
            ExportWorker(new_transcript,
                         str(Path(output_path).with_suffix(".txt")),
                         self._on_export_done).start()

    def notify_update(self, remote_version: str) -> None:
        if not self.root:
            return
        def _show():
            if self._update_label:
                self._update_label.config(
                    text=f"Nieuwe versie v{remote_version} beschikbaar — klik om te downloaden"
                )
                self._update_label.bind(
                    "<Button-1>",
                    lambda _e: subprocess.Popen(
                        ["start", GITHUB_REPO], shell=True)
                )
            import tkinter.messagebox as mb
            mb.showinfo(
                "Update beschikbaar",
                f"Er is een nieuwere versie beschikbaar: v{remote_version}.\n\n"
                f"Update nu via:\n{GITHUB_REPO}\n\n"
                "Deze melding verschijnt opnieuw bij de volgende keer "
                "opstarten, totdat de update is geïnstalleerd.",
                parent=self.root,
            )
        self.root.after(0, _show)

    def _on_progress(self, fraction: float, message: str) -> None:
        if self.root:
            self.root.after(0, self._update_progress, fraction, message)
            filename = Path(self._file_var.get()).name \
                       if self._file_var and self._file_var.get() else ""
            pct = int(fraction * 100)
            self.root.after(0, self.root.title,
                            f"{APP_TITLE} ({pct}%) — {filename}")

    def _on_result(self, transcript: str, segments: list[dict],
                   error: Optional[str]) -> None:
        if self.root:
            self.root.after(0, self._handle_result, transcript, segments, error)

    def _handle_result(self, transcript: str, segments: list[dict],
                       error: Optional[str]) -> None:
        self._set_busy(False)
        filename = Path(self._file_var.get()).name \
                   if self._file_var and self._file_var.get() else ""

        if error:
            self._update_progress(0.0, "Fout opgetreden.")
            self._show_error(error)
            if self.root:
                self.root.title(f"{APP_TITLE} — {filename}")
            return

        self._current_transcript = transcript
        self._current_segments   = segments

        elapsed = ""
        if self._start_time:
            elapsed = _format_duration(time.time() - self._start_time)
            self._start_time = None

        words = OutputFormatter.word_count(transcript)
        n_seg = len(segments)
        stats = f"Gereed in {elapsed} · {words} woorden · {n_seg} segmenten"
        self._update_progress(1.0, stats)
        if self._stats_var:
            self._stats_var.set(stats)

        self._show_transcript(transcript)

        if self.root:
            self.root.title(f"{APP_TITLE} — {filename} \u2713")

        output_path = self._output_var.get() if self._output_var else ""

        if output_path:
            ExportWorker(transcript,
                         str(Path(output_path).with_suffix(".txt")),
                         self._on_export_done).start()

    def _on_export_done(self, success: bool, message: str) -> None:
        if self.root:
            self.root.after(0, self._update_status,
                            f"Opgeslagen: {message}" if success
                            else f"Opslagfout: {message}")

    def _update_progress(self, fraction: float, message: str) -> None:
        self._update_status(message)
        if self._progress_canvas and self._progress_bar:
            w = self._progress_canvas.winfo_width()
            self._progress_canvas.coords(
                self._progress_bar, 0, 0, int(w * fraction), 18)

    def _update_status(self, message: str) -> None:
        if self._status_var:
            self._status_var.set(message)

    def _show_transcript(self, text: str) -> None:
        if not self._preview_text:
            return
        import tkinter as tk
        self._preview_text.config(state=tk.NORMAL)
        self._preview_text.delete("1.0", tk.END)
        self._preview_text.insert("1.0", text)
        if not self._edit_mode:
            self._preview_text.config(state=tk.DISABLED, bg="#FFFFFF")

    def _refresh_resource_meters(self) -> None:
        """Ververst de CPU/RAM-meters, zowel in rust als tijdens transcriptie.
        Plant zichzelf elke 2 seconden opnieuw in zolang het venster leeft."""
        if not self.root:
            return
        try:
            free_fraction = _free_cpu_fraction()
            self._last_free_fraction = free_fraction
            used_pct = round((1.0 - free_fraction) * 100)
            free_cores = round(free_fraction * self._total_cores)
            if self._cpu_meter_var:
                self._cpu_meter_var.set(
                    f"CPU: {used_pct}% in gebruik — {free_cores} van "
                    f"{self._total_cores} kernen vrij")

            ram_pct, ram_free_gb, ram_total_gb = _free_ram_info()
            if self._ram_meter_var:
                self._ram_meter_var.set(
                    f"RAM: {round(ram_pct)}% in gebruik — {ram_free_gb:.1f} GB "
                    f"vrij van {ram_total_gb:.1f} GB")

            if self._update_cpu_pct_info:
                self._update_cpu_pct_info()

            self._cpu_meter_job = self.root.after(2000, self._refresh_resource_meters)
        except Exception:
            pass  # venster waarschijnlijk gesloten; stop stil

    def _set_busy(self, busy: bool) -> None:
        import tkinter as tk
        if self._btn_start:
            self._btn_start.config(state=tk.DISABLED if busy else tk.NORMAL)
        if self._btn_stop:
            self._btn_stop.config(state=tk.NORMAL if busy else tk.DISABLED)
        if self._cpu_pct_combo:
            # Vergrendeld zodra de transcriptie loopt: het aantal threads
            # ligt dan al vast in het geladen model en kan niet meer
            # live worden bijgesteld.
            self._cpu_pct_combo.config(state=tk.DISABLED if busy else "readonly")

    def _show_error(self, message: str) -> None:
        import tkinter.messagebox as mb
        log.error(message)
        if self.root:
            mb.showerror("Transcribe", message)

    def on_close(self) -> None:
        if self._worker and self._worker.is_alive():
            self._worker.stop()
        if self._cpu_meter_job and self.root:
            try:
                self.root.after_cancel(self._cpu_meter_job)
            except Exception:
                pass
        if self.root:
            self.root.destroy()


# ===========================================================================
# TESTRUNNER
# ===========================================================================
class SkeletonTests:
    PASS = "\033[92mPASS\033[0m"
    FAIL = "\033[91mFAIL\033[0m"
    SKIP = "\033[93mSKIP\033[0m"

    def __init__(self) -> None:
        self.results: list[tuple] = []

    def run_all(self) -> bool:
        print("\n" + "=" * 60)
        print(f"  {APP_TITLE} — verificatietests")
        print("=" * 60)
        self._t1_imports()
        self._t2_instantiation()
        self._t3_config()
        self._t4_ffmpeg()
        self._t5_worker_thread()
        self._t6_gui()
        self._t7_whisper_import()
        self._t8_pyannote_import()
        return self._report()

    def _record(self, name: str, passed: bool, detail: str = "") -> None:
        self.results.append((name, self.PASS if passed else self.FAIL, detail))
        print(f"  [{'v' if passed else 'x'}] {name}")
        if detail:
            print(f"       {detail}")

    def _skip(self, name: str, reason: str) -> None:
        self.results.append((name, self.SKIP, reason))
        print(f"  [-] {name}  (overgeslagen: {reason})")

    def _t1_imports(self) -> None:
        try:
            import configparser, threading, subprocess, tempfile, os, sys, re
            self._record("T1 — Imports & stdlib", True)
        except Exception as exc:
            self._record("T1 — Imports & stdlib", False, str(exc))

    def _t2_instantiation(self) -> None:
        try:
            assert ConfigManager() and Preprocessor() and OutputFormatter() \
                   and AppController()
            self._record("T2 — Laaginstantiatie", True)
        except Exception as exc:
            self._record("T2 — Laaginstantiatie", False, str(exc))

    def _t3_config(self) -> None:
        try:
            cfg = ConfigManager()
            sentinel = f"tok_{int(time.time())}"
            cfg.set("hf_token", sentinel)
            assert ConfigManager().get("hf_token") == sentinel
            cfg.set("hf_token", "")
            self._record("T3 — Config lezen/schrijven", True, str(cfg.path()))
        except Exception as exc:
            self._record("T3 — Config lezen/schrijven", False, str(exc))

    def _t4_ffmpeg(self) -> None:
        try:
            v = Preprocessor.check_ffmpeg()
            self._record("T4 — ffmpeg/ffprobe", True,
                         " | ".join(f"{k}: {v[k][:50]}" for k in v))
        except RuntimeError as exc:
            self._skip("T4 — ffmpeg/ffprobe", str(exc))
        except Exception as exc:
            self._record("T4 — ffmpeg/ffprobe", False, str(exc))

    def _t5_worker_thread(self) -> None:
        try:
            done = threading.Event()
            results = []
            TranscribeWorker(
                "__nonexistent__.mp3", "nl", "medium", "3", "", None,
                "Nauwkeurig (aanbevolen)",
                lambda f, m: None,
                lambda t, s, e: (results.append(e), done.set()),
            ).start()
            assert done.wait(5.0) and results[0] is not None
            self._record("T5 — Worker thread", True,
                         f"Fout correct: {results[0][:60]}")
        except Exception as exc:
            self._record("T5 — Worker thread", False, str(exc))

    def _t6_gui(self) -> None:
        if os.environ.get("CI") or os.environ.get("NO_DISPLAY"):
            self._skip("T6 — GUI", "geen scherm")
            return
        try:
            ctrl = AppController()
            root = _build_gui(ctrl)
            root.after(300, root.destroy)
            root.mainloop()
            self._record("T6 — GUI opent/sluit", True)
        except Exception as exc:
            self._record("T6 — GUI opent/sluit", False, str(exc))

    def _t7_whisper_import(self) -> None:
        try:
            from faster_whisper import WhisperModel
            self._record("T7 — faster-whisper", True, "WhisperModel beschikbaar")
        except Exception as exc:
            self._record("T7 — faster-whisper", False, str(exc))

    def _t8_pyannote_import(self) -> None:
        try:
            import warnings
            warnings.filterwarnings("ignore", message="torchcodec")
            from pyannote.audio import Pipeline
            self._record("T8 — pyannote.audio", True, "Pipeline beschikbaar")
        except Exception as exc:
            self._record("T8 — pyannote.audio", False, str(exc))

    def _report(self) -> bool:
        passed  = sum(1 for _, s, _ in self.results if "PASS" in s)
        skipped = sum(1 for _, s, _ in self.results if "SKIP" in s)
        failed  = sum(1 for _, s, _ in self.results if "FAIL" in s)
        print("\n" + "-" * 60)
        print(f"  Resultaat: {passed} geslaagd / {skipped} overgeslagen / "
              f"{failed} mislukt")
        print("  Klaar voor gebruik." if failed == 0 else "  Los fouten op.")
        print("=" * 60 + "\n")
        return failed == 0


# ===========================================================================
# ENTRYPOINT
# ===========================================================================
def main() -> None:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()

    # Splash-scherm (alleen aanwezig in de gebouwde exe, zie transcribe-nlen.spec).
    # De bootloader toont 'm al tijdens het uitpakken van de onefile-exe,
    # dus de gebruiker ziet meteen iets in plaats van 10-15s "niets".
    try:
        import pyi_splash
    except ImportError:
        pyi_splash = None

    if args.test:
        if pyi_splash:
            pyi_splash.close()
        sys.exit(0 if SkeletonTests().run_all() else 1)

    log.info("%s starten...", APP_TITLE)
    if pyi_splash:
        # Zodra Python draait is het onefile-uitpakken klaar; vervang de
        # bestandsnamen die de bootloader tijdens het uitpakken toonde
        # door een vriendelijke boodschap voor de resterende laadtijd.
        pyi_splash.update_text("Applicatie wordt gestart...")
    _patch_pyannote()
    controller = AppController()
    root = _build_gui(controller)
    if pyi_splash:
        pyi_splash.close()
    root.after(2000, lambda: _check_update(controller.notify_update))
    root.mainloop()


if __name__ == "__main__":
    main()
