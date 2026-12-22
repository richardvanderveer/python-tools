"""
AudioForge – Audio Converter & Editor
Windows 11 – Python 3.14 compatible
Drag-drop via tkinterdnd2
Geschikt voor opnames van meerdere uren tot dagen.

Bewerken (v3):  selecteer een stuk in de audiogolf → Delete / ✂ Verwijder.
                Het stuk verdwijnt direct uit de golf en uit het afspelen.
                Pas bij 💾 Opslaan… wordt er een bestand geschreven
                (zelfde naam kiezen = origineel overschrijven).
Transcriptie (v3.1):  stiltes zoeken met spraakdetectie (Silero VAD, offline)
                en in één keer verwijderen; bij opslaan optioneel optimaliseren
                voor transcriptie (16 kHz mono, ruis dempen, zachte sprekers versterken).
"""
# ── Watermerk ────────────────────────────────────────────────
__author__    = "Richard van der Veer"
__version__   = "3.1.2"
__build__     = "2026-12-09"
__copyright__ = "© 2026 Richard van der Veer — github.com/richardvanderveer"
__watermark__ = "RVDV-AUDIOFORGE-2026-PYTHON-TOOLS"

import os, sys, re, json, math, time, queue, shutil, hashlib, struct
import threading, subprocess
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# ── numpy (verplicht) ─────────────────────────────────────────────────────────
try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    np = None
    HAS_NUMPY = False

# ── tkinterdnd2 ───────────────────────────────────────────────────────────────
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    HAS_DND = True
except ImportError:
    HAS_DND = False
    TkinterDnD = None

# ── onnxruntime (optioneel: AI-spraakdetectie) ────────────────────────────────
try:
    import onnxruntime as ort
    HAS_ORT = True
except Exception:
    ort = None
    HAS_ORT = False

IS_WIN = sys.platform == 'win32'
NOWIN  = 0x08000000 if IS_WIN else 0          # geen CMD-venster

# ── instellingen ──────────────────────────────────────────────────────────────
SUPPORTED   = ('.ogg', '.opus', '.mp3', '.wav', '.m4a', '.flac', '.aac', '.mp4', '.wma')
BITRATES    = ['64k', '96k', '128k', '192k', '256k', '320k']
FORMATS     = ['MP3', 'WAV']
PEAK_RATE   = 20        # min/max-paren per seconde (basisniveau waveform, 50 ms)
DECODE_SR   = 8000      # samplerate voor basis-waveform
MIN_SPAN    = 1.0       # kleinste zichtbare tijdspanne in seconden
PLAY_SR     = 44100     # afspelen: samplerate/kanalen van de PCM-stroom naar ffplay
PLAY_CH     = 2
EPS         = 1e-3      # kleinste stukje (s) dat als 'iets' telt
PREROLL     = 1.0       # s eerder decoderen bij elk stuk (zuivere overgang na knip)

# ── transcriptie ──────────────────────────────────────────────────────────────
VAD_FILES   = ('silero_vad_v6.onnx', 'silero_vad.onnx')
VAD_SR      = 16000
VAD_FRAME   = 512       # 32 ms per beoordeling
VAD_CTX     = 64
VAD_AF      = 'highpass=f=80,dynaudnorm=f=200:g=11:m=30'   # alleen voor het zoeken
SIL_MARGIN  = 0.5       # s stilte die vóór en na spraak blijft staan (samen 1 s pauze)
SIL_MINS    = ['1 s', '2 s', '3 s', '5 s', '10 s', '30 s', '60 s']
SENS        = {'Hoog (zachte sprekers)': (0.20, 5.0),   # (VAD-drempel, dB boven ruis)
               'Normaal':                (0.35, 8.0),
               'Laag (veel ruis)':       (0.55, 12.0)}
# Filterketen 'optimaliseren voor transcriptie': rommel weg → ruis dempen →
# zachte/verre sprekers versterken → pieken begrenzen. Doel = Whisper, niet mooi geluid.
TRANSCRIBE_AF = ('highpass=f=80,lowpass=f=7600,'
                 'afftdn=nr=12:nf=-50:tn=1,'
                 'dynaudnorm=f=250:g=15:p=0.9:m=30,'
                 'alimiter=limit=0.95:level=disabled')
LEVEL_AF      = ('highpass=f=80,lowpass=f=7600,'                 # zonder ruisonderdrukking
                 'dynaudnorm=f=250:g=15:p=0.9:m=30,'
                 'alimiter=limit=0.95:level=disabled')
OPT_MODES = {'Standaard (ruis dempen + niveau)': TRANSCRIBE_AF,
             'Alleen niveau gelijktrekken':      LEVEL_AF,
             'Uit (origineel geluid)':           None}
OPT_DEFAULT = 'Standaard (ruis dempen + niveau)'


# ═════════════════════════════════════════════════════════════════════════════
# ffmpeg-laag
# ═════════════════════════════════════════════════════════════════════════════
def _find(name):
    bases = [getattr(sys, '_MEIPASS', None),
             os.path.dirname(sys.executable if getattr(sys, 'frozen', False)
                             else os.path.abspath(__file__))]
    for base in bases:
        if not base:
            continue
        for c in (name, name + '.exe'):
            p = os.path.join(base, c)
            if os.path.isfile(p):
                return p
    return shutil.which(name)

FFMPEG  = _find('ffmpeg')
FFPROBE = _find('ffprobe')
FFPLAY  = _find('ffplay')


def check_requirements():
    if not HAS_NUMPY:
        messagebox.showerror('numpy ontbreekt',
                             'AudioForge heeft numpy nodig.\npip install numpy')
        sys.exit(1)
    miss = [n for n, p in [('ffmpeg', FFMPEG), ('ffprobe', FFPROBE)] if not p]
    if miss:
        messagebox.showerror('ffmpeg niet gevonden',
            f"{', '.join(miss)} niet gevonden.\n"
            'Download: https://ffmpeg.org/download.html\n'
            'Zet ffmpeg.exe + ffprobe.exe + ffplay.exe naast de exe.')
        sys.exit(1)


def data_dir(sub):
    """Map in %LOCALAPPDATA%\\AudioForge\\<sub> (cache)."""
    base = os.environ.get('LOCALAPPDATA') or os.path.join(os.path.expanduser('~'), '.cache')
    d = os.path.join(base, 'AudioForge', sub)
    os.makedirs(d, exist_ok=True)
    return d


_LIBOPUS = None
def has_libopus():
    global _LIBOPUS
    if _LIBOPUS is None:
        try:
            r = subprocess.run([FFMPEG, '-hide_banner', '-decoders'],
                               capture_output=True, text=True, timeout=15,
                               creationflags=NOWIN)
            _LIBOPUS = ' libopus ' in r.stdout
        except Exception:
            _LIBOPUS = False
    return _LIBOPUS


def dec_args(codec):
    """libopus-decoder alleen voor echte Opus-streams (niet voor OGG Vorbis)."""
    if codec == 'opus' and has_libopus():
        return ['-c:a', 'libopus']
    return []


def probe(path):
    """Duur, codec, samplerate en kanalen van de eerste audiostream via ffprobe."""
    info = {'dur': 0.0, 'codec': '', 'sr': 0, 'ch': 0}
    try:
        r = subprocess.run(
            [FFPROBE, '-v', 'error', '-select_streams', 'a:0',
             '-show_entries', 'format=duration:stream=codec_name,duration,sample_rate,channels',
             '-of', 'json', path],
            capture_output=True, text=True, timeout=120, creationflags=NOWIN)
        j = json.loads(r.stdout or '{}')
        st = (j.get('streams') or [{}])[0]
        info['codec'] = st.get('codec_name', '') or ''
        try:
            info['sr'] = int(st.get('sample_rate') or 0)
            info['ch'] = int(st.get('channels') or 0)
        except (TypeError, ValueError):
            pass
        for v in (j.get('format', {}).get('duration'), st.get('duration')):
            try:
                if v not in (None, 'N/A'):
                    info['dur'] = float(v)
                    break
            except ValueError:
                pass
    except Exception:
        pass
    return info


class Cancelled(Exception):
    pass


def run_ff(args, total=None, progress=None, cancel=None):
    """ffmpeg uitvoeren met voortgang (0..1) en annuleren. RuntimeError bij fout."""
    cmd = [FFMPEG, '-y', '-hide_banner', '-nostdin', '-v', 'error',
           '-nostats', '-progress', 'pipe:1', *args]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL, creationflags=NOWIN)
    err = []
    th = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
    th.start()
    try:
        for line in p.stdout:
            if cancel is not None and cancel.is_set():
                break
            if progress and total and line.startswith(b'out_time_us='):
                try:
                    progress(min(1.0, int(line.split(b'=', 1)[1]) / 1e6 / total))
                except ValueError:
                    pass
    finally:
        if cancel is not None and cancel.is_set() and p.poll() is None:
            p.kill()
        p.wait()
        th.join(5)
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if p.returncode != 0:
        msg = (err[0] if err else b'').decode(errors='replace').strip()
        raise RuntimeError(msg or f'ffmpeg stopte met code {p.returncode}')


def ff_to(out, args, **kw):
    """run_ff naar één uitvoerbestand; half geschreven bestand opruimen bij fout."""
    try:
        run_ff([*args, out], **kw)
        if not os.path.isfile(out) or os.path.getsize(out) == 0:
            raise RuntimeError(f'Leeg resultaat: {os.path.basename(out)}')
    except BaseException:
        try:
            if os.path.isfile(out):
                os.unlink(out)
        except OSError:
            pass
        raise


def enc_args(ext, codec, br):
    """Encoder-argumenten voor het uitvoerformaat (op extensie). None = onbekend."""
    ext = ext.lower()
    if ext == '.mp3':
        return ['-c:a', 'libmp3lame', '-b:a', br]
    if ext == '.wav':
        return ['-c:a', 'pcm_s16le']
    if ext == '.flac':
        return ['-c:a', 'flac']
    if ext in ('.m4a', '.mp4'):
        return ['-c:a', 'aac', '-b:a', br]
    if ext == '.aac':
        return ['-c:a', 'aac', '-b:a', br, '-f', 'adts']
    if ext == '.opus':
        return ['-c:a', 'libopus', '-b:a', br]
    if ext == '.ogg':
        return (['-c:a', 'libopus', '-b:a', br] if codec == 'opus'
                else ['-c:a', 'libvorbis', '-q:a', '6'])
    if ext == '.wma':
        return ['-c:a', 'wmav2', '-b:a', br]
    return None


# ── PCM-stroom van de overgebleven stukken (afspelen én opslaan) ──────────────
def wav_header(sr, ch):
    """WAV-kop met 'onbekende' lengte; lezer gebruikt -ignore_length 1."""
    ba = ch * 2
    return (b'RIFF' + struct.pack('<I', 0xFFFFFFFF) + b'WAVE'
            + b'fmt ' + struct.pack('<IHHIIHH', 16, 1, ch, sr, sr * ba, ba, 16)
            + b'data' + struct.pack('<I', 0xFFFFFFFF))


def feed_segments(path, codec, segs, sr, ch, sink, cancel, on_bytes=None, hold=None, af=None):
    """Decodeer de bronstukken één voor één (met snelle seek) en schrijf ze als
    één doorlopende WAV-stroom naar `sink`. Weggeknipte delen worden nooit
    gedecodeerd, dus ook bij uren aan knipwerk geen wachttijd.
    → True als alles geschreven is, False bij annuleren."""
    sink.write(wav_header(sr, ch))
    fb = ch * 2
    for s, e in segs:
        if cancel.is_set():
            return False
        want = int(round((e - s) * sr)) * fb          # exact aantal bytes
        if want <= 0:
            continue
        # decoder (mp3/opus/aac) heeft na een seek even nodig om 'in te slingeren':
        # ruim een seconde eerder starten en dat stuk ongezien weggooien.
        pre = min(s, PREROLL)
        skip = int(round(pre * sr)) * fb
        p = subprocess.Popen(
            [FFMPEG, '-v', 'error', '-nostdin', *dec_args(codec),
             '-ss', f'{s - pre:.6f}', '-t', f'{e - s + pre + 0.05:.6f}', '-i', path,
             '-vn', '-map', '0:a:0', *(['-af', af] if af else []),
             '-ac', str(ch), '-ar', str(sr),
             '-f', 's16le', 'pipe:1'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, creationflags=NOWIN)
        if hold is not None:
            hold[0] = p
        try:
            while skip > 0:
                if cancel.is_set():
                    return False
                b = p.stdout.read(min(65536, skip))
                if not b:
                    break
                skip -= len(b)
            got = 0
            while got < want:
                if cancel.is_set():
                    return False
                b = p.stdout.read(min(65536, want - got))
                if not b:
                    break
                sink.write(b)
                got += len(b)
                if on_bytes:
                    on_bytes(len(b))
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()
            if hold is not None:
                hold[0] = None
    return True


def save_edit(path, codec, segs, sr, ch, enc, out, progress, cancel):
    """Schrijf de bewerkte audio naar `out` (via tijdelijk bestand + vervangen)."""
    d, name = os.path.split(out)
    tmp = os.path.join(d, f'~audioforge_{os.getpid()}{os.path.splitext(name)[1]}')
    p = subprocess.Popen(
        [FFMPEG, '-y', '-hide_banner', '-v', 'error',
         '-ignore_length', '1', '-f', 'wav', '-i', 'pipe:0',
         *enc, tmp],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        creationflags=NOWIN)
    err = []
    th = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
    th.start()
    total = max(1, sum(int(round((e - s) * sr)) for s, e in segs) * ch * 2)
    done = [0]

    def on_bytes(n):
        done[0] += n
        progress(min(1.0, done[0] / total))

    hold = [None]
    ok = False
    try:
        try:
            ok = feed_segments(path, codec, segs, sr, ch, p.stdin, cancel, on_bytes, hold)
        except (BrokenPipeError, OSError):
            ok = False
        try:
            p.stdin.close()
        except OSError:
            pass
        if not ok and p.poll() is None:
            p.kill()
        p.wait()
        th.join(5)
        if cancel.is_set():
            raise Cancelled()
        if not ok or p.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            msg = (err[0] if err else b'').decode(errors='replace').strip()
            raise RuntimeError(msg or 'Opslaan mislukt (encoder stopte onverwacht).')
        try:
            os.replace(tmp, out)
        except OSError as ex:
            raise RuntimeError(f'Kan {name} niet overschrijven:\n{ex}\n\n'
                               'Is het bestand nog geopend in een ander programma?')
    finally:
        if p.poll() is None:
            p.kill()
        try:
            if os.path.isfile(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    return out


# ═════════════════════════════════════════════════════════════════════════════
# Spraakdetectie (stiltes zoeken)
# ═════════════════════════════════════════════════════════════════════════════
def vad_model_path():
    """silero_vad_v6.onnx naast de exe/py, anders uit een geïnstalleerde faster-whisper."""
    bases = [getattr(sys, '_MEIPASS', None),
             os.path.dirname(sys.executable if getattr(sys, 'frozen', False)
                             else os.path.abspath(__file__))]
    try:
        import importlib.util
        spec = importlib.util.find_spec('faster_whisper')      # zonder te importeren
        if spec and spec.submodule_search_locations:
            bases.append(os.path.join(list(spec.submodule_search_locations)[0], 'assets'))
    except Exception:
        pass
    for base in bases:
        for nm in VAD_FILES:
            if base and os.path.isfile(os.path.join(base, nm)):
                return os.path.join(base, nm)
    return None


def detector_kind():
    """'vad' (AI) of 'energie' (terugval) + toelichting."""
    if HAS_ORT and vad_model_path():
        return 'vad', 'Spraakdetectie: AI (Silero VAD)'
    why = 'pip install onnxruntime' if not HAS_ORT else 'silero_vad_v6.onnx niet gevonden'
    return 'energie', f'Spraakdetectie: eenvoudig (volume) — {why}'


class SpeechScan:
    """Sink voor feed_segments (16 kHz mono s16): per 32 ms een spraakkans 0..1
    (VAD) of een niveau in dB (terugval)."""
    BLOCK = VAD_FRAME * 2000            # ±64 s per keer door het model

    def __init__(self, kind):
        self.kind = kind
        self.skip = 44                  # WAV-kop van feed_segments
        self.buf = bytearray()
        self.out = []
        if kind == 'vad':
            o = ort.SessionOptions()
            o.inter_op_num_threads = 1
            o.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 2) // 2))
            o.log_severity_level = 4
            self.sess = ort.InferenceSession(vad_model_path(), providers=['CPUExecutionProvider'],
                                             sess_options=o)
            self.h = np.zeros((1, 1, 128), np.float32)
            self.c = np.zeros((1, 1, 128), np.float32)
            self.ctx = np.zeros(VAD_CTX, np.float32)

    def write(self, b):
        if self.skip:
            n = min(self.skip, len(b)); b = b[n:]; self.skip -= n
        self.buf += b
        blk = self.BLOCK * 2
        while len(self.buf) >= blk:
            self._run(bytes(self.buf[:blk])); del self.buf[:blk]

    def finish(self):
        n = len(self.buf) // 2
        if n:
            x = np.frombuffer(bytes(self.buf[:n * 2]), np.int16)
            pad = (-len(x)) % VAD_FRAME
            self._run(np.concatenate([x, np.zeros(pad, np.int16)]).tobytes())
        self.buf.clear()
        return np.concatenate(self.out) if self.out else np.zeros(0, np.float32)

    def _run(self, raw):
        fr = (np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0).reshape(-1, VAD_FRAME)
        if self.kind == 'vad':
            ctx = np.vstack([self.ctx[None, :], fr[:-1, -VAD_CTX:]])
            inp = np.ascontiguousarray(np.concatenate([ctx, fr], axis=1))
            p, self.h, self.c = self.sess.run(None, {'input': inp, 'h': self.h, 'c': self.c})
            self.ctx = fr[-1, -VAD_CTX:].copy()
            self.out.append(np.asarray(p, np.float32).reshape(-1)[:len(fr)])
        else:
            y = np.diff(fr, axis=1, prepend=fr[:, :1])          # dempt brom/laag gerommel
            rms = np.sqrt(np.mean(y * y, axis=1)) + 1e-9
            self.out.append((20 * np.log10(rms)).astype(np.float32))


def env_levels(mn, mx, n_frames):
    """Niveau (dB) per 32 ms-frame uit de audiogolf-envelop, als mediaan over 0,5 s:
    aanhoudend geluid telt, losse tikken/klikken niet."""
    if len(mn) == 0 or n_frames == 0:
        return np.zeros(n_frames, np.float32)
    db = 20 * np.log10(np.maximum(mx - mn, 1e-5))
    k = int(PEAK_RATE * 0.5) | 1
    pad = np.pad(db, (k // 2, k // 2), mode='edge')
    med = np.median(np.lib.stride_tricks.sliding_window_view(pad, k), axis=1)
    idx = np.minimum((np.arange(n_frames) * (VAD_FRAME / VAD_SR) * PEAK_RATE).astype(np.int64),
                     len(med) - 1)
    return med[idx].astype(np.float32)


def find_silences(vals, kind, sens, min_sil, total, lev=None):
    """Spraakkansen/niveaus per 32 ms → lijst [a,b] (bewerkte tijd) om weg te knippen.
    Rond spraak blijft SIL_MARGIN staan. Met `lev` (niveau uit de audiogolf) telt
    een stuk alleen als stilte als het óók zacht is: luid geluid blijft altijd staan,
    ook als de spraakdetectie het (bijv. een blikkerige Teams-stem) niet herkent."""
    if len(vals) == 0 or total <= 0:
        return []
    thr_p, thr_db = SENS.get(sens, SENS['Normaal'])
    if kind == 'vad':
        sp = vals >= thr_p
        if lev is not None and len(lev) == len(vals):
            floor = float(np.percentile(lev, 10))
            sp = sp | (lev >= floor + thr_db)
    else:
        floor = float(np.percentile(vals, 15))
        sp = vals >= floor + thr_db
    fs = VAD_FRAME / VAD_SR
    edges = np.flatnonzero(np.diff(np.concatenate([[0], sp.astype(np.int8), [0]])))
    speech = [[a, min(total, b)] for a, b in edges.reshape(-1, 2) * fs]
    if not speech:                                          # helemaal geen spraak: niets doen
        return []
    m = SIL_MARGIN
    cuts, t = [], None                                      # t = einde vorige spraak
    for a, b in speech + [[total, total]]:
        gap0 = 0.0 if t is None else t
        if a - gap0 >= max(min_sil, 2 * m + 0.1):
            ca = 0.0 if t is None else gap0 + m             # begin opname: stilte helemaal weg
            cb = total if a >= total else a - m             # einde opname: stilte helemaal weg
            if cb - ca > 0.05:
                cuts.append([float(ca), float(cb)])
        t = b if t is None else max(t, b)
    return cuts


def write_timemap(out, keep):
    """CSV naast het uitvoerbestand: welk stuk nieuwe tijd hoort bij welke originele tijd."""
    p = os.path.splitext(out)[0] + '.tijden.csv'
    c = 0.0
    with open(p, 'w', encoding='utf-8-sig', newline='') as fh:
        fh.write('nieuw_start;nieuw_eind;origineel_start;origineel_eind;'
                 'nieuw_start_s;nieuw_eind_s;origineel_start_s;origineel_eind_s\n')
        for s, e in keep:
            n0, n1 = c, c + (e - s)
            fh.write(f'{fmt_t(n0)};{fmt_t(n1)};{fmt_t(s)};{fmt_t(e)};'
                     f'{n0:.3f};{n1:.3f};{s:.3f};{e:.3f}\n')
            c = n1
    return p


# ── tijd ──────────────────────────────────────────────────────────────────────
def fmt_t(s, frac=True):
    """Seconden → '1d 03:15:00.5' (dag alleen als > 24 uur)."""
    if s is None:
        return '—'
    s = max(0.0, float(s))
    if frac:
        whole, tenth = divmod(int(round(s * 10)), 10)
    else:
        whole, tenth = int(s), None
    d, r = divmod(whole, 86400)
    h, r = divmod(r, 3600)
    m, sec = divmod(r, 60)
    core = f'{h:02d}:{m:02d}:{sec:02d}' + (f'.{tenth}' if tenth is not None else '')
    return f'{d}d {core}' if d else core


def parse_t(txt):
    """'1d 03:15:00.5', '03:15:00', '15:00', '90.5' → seconden (ValueError bij fout)."""
    t = txt.strip().lower().replace(',', '.')
    m = re.fullmatch(r'(?:(\d+)\s*d\s*)?([\d:.]*)', t)
    if not m or (not m.group(1) and not m.group(2)):
        raise ValueError(f'Ongeldige tijd: {txt!r}')
    days = int(m.group(1) or 0)
    rest = m.group(2)
    secs = 0.0
    if rest:
        parts = rest.split(':')
        if len(parts) > 3 or any(p == '' for p in parts):
            raise ValueError(f'Ongeldige tijd: {txt!r}')
        for p in parts:
            secs = secs * 60 + float(p)
    return days * 86400 + secs


def fn_t(s):
    """Tijd voor in bestandsnamen: 00-06-30 / 1d03-15-00."""
    return fmt_t(s, False).replace(' ', '').replace(':', '-')


def unique_path(p):
    if not os.path.exists(p):
        return p
    b, e = os.path.splitext(p)
    i = 2
    while os.path.exists(f'{b}_{i}{e}'):
        i += 1
    return f'{b}_{i}{e}'


# ── bewerkingslijst ───────────────────────────────────────────────────────────
# `keep` = lijst [bron_start, bron_eind] van de stukken die overblijven, in volgorde.
# De 'bewerkte tijdlijn' is die stukken achter elkaar geplakt.
def keep_total(keep):
    return sum(e - s for s, e in keep)


def keep_cut(keep, a, b):
    """Haal bewerkte tijd [a,b] weg uit keep → nieuwe keep."""
    out, c = [], 0.0
    for s, e in keep:
        c0, c1 = c, c + (e - s)
        if b <= c0 or a >= c1:
            out.append([s, e])
        else:
            if a > c0:
                out.append([s, s + (a - c0)])
            if b < c1:
                out.append([s + (b - c0), e])
        c = c1
    return [x for x in out if x[1] - x[0] > EPS]


def keep_src(keep, a, b):
    """Bronstukken die bewerkte tijd [a,b] vormen."""
    out, c = [], 0.0
    for s, e in keep:
        c0, c1 = c, c + (e - s)
        lo, hi = max(a, c0), min(b, c1)
        if hi - lo > 1e-4:
            out.append([s + lo - c0, s + hi - c0])
        c = c1
    return out


def keep_find(keep, t):
    """→ (index, bewerkte start van dat stuk) voor bewerkte tijd t."""
    c = 0.0
    for i, (s, e) in enumerate(keep):
        if t < c + (e - s) or i == len(keep) - 1:
            return i, c
        c += e - s
    return None, 0.0


def keep_cuts(keep, src_dur):
    """Bewerkte tijdstippen waar iets is weggeknipt (voor de rode streepjes)."""
    pts, c, prev = [], 0.0, 0.0
    for s, e in keep:
        if s - prev > EPS:
            pts.append(c)
        c += e - s
        prev = e
    if keep and src_dur - prev > EPS:
        pts.append(c)
    return pts


# ═════════════════════════════════════════════════════════════════════════════
# Waveform-engine
# ═════════════════════════════════════════════════════════════════════════════
def envelope(mn, mx, n, rate, t_off, t0, t1, W):
    """Min/max per pixelkolom voor [t0,t1] → (lo, hi, valid) of None."""
    if n <= 0 or W <= 0 or t1 <= t0:
        return None
    edges = (t0 - t_off + np.arange(W + 1) * ((t1 - t0) / W)) * rate
    st = np.floor(edges[:-1]).astype(np.int64)
    valid = (st >= 0) & (st < n)
    if not valid.any():
        return None
    a = int(st[valid][0])
    b = int(min(n, max(a + 1, math.ceil(edges[-1]) + 1)))
    idx = np.clip(st - a, 0, b - a - 1)
    lo = np.minimum.reduceat(mn[a:b], idx)
    hi = np.maximum.reduceat(mx[a:b], idx)
    return lo, hi, valid


class Wave:
    """Basis-envelop van het bronbestand: min/max per 1/PEAK_RATE s."""
    def __init__(self, est_dur):
        cap = max(4096, int(est_dur * PEAK_RATE * 1.02) + 64)
        self.mn = np.zeros(cap, np.float32)
        self.mx = np.zeros(cap, np.float32)
        self.n = 0
        self.peak = 1e-6
        self.done = False
        self.error = None
        self.progress = 0.0
        self.lock = threading.Lock()

    def append(self, mn, mx):
        k = len(mn)
        with self.lock:
            if self.n + k > len(self.mn):
                cap = max(len(self.mn) * 2, self.n + k)
                for nm in ('mn', 'mx'):
                    a = np.zeros(cap, np.float32)
                    a[:self.n] = getattr(self, nm)[:self.n]
                    setattr(self, nm, a)
            self.mn[self.n:self.n + k] = mn
            self.mx[self.n:self.n + k] = mx
            self.n += k
            self.peak = max(self.peak, float(np.abs(mn).max()), float(np.abs(mx).max()))

    def seconds(self):
        return self.n / PEAK_RATE

    def columns(self, t0, t1, W):
        with self.lock:
            return envelope(self.mn, self.mx, self.n, PEAK_RATE, 0.0, t0, t1, W)


class EditView:
    """De audiogolf zoals hij er na het knippen uitziet (stukken aan elkaar)."""
    def __init__(self, wave, keep, src_dur):
        self.wave = wave
        self.peak = wave.peak
        trivial = (len(keep) == 1 and keep[0][0] <= EPS and keep[0][1] >= src_dur - EPS)
        self.mn = self.mx = None
        if trivial:
            return
        with wave.lock:
            mns, mxs = [], []
            for s, e in keep:
                i1 = min(wave.n, int(round(e * PEAK_RATE)))
                i0 = min(i1, int(round(s * PEAK_RATE)))
                mns.append(wave.mn[i0:i1]); mxs.append(wave.mx[i0:i1])
            self.mn = np.concatenate(mns) if mns else np.zeros(0, np.float32)
            self.mx = np.concatenate(mxs) if mxs else np.zeros(0, np.float32)

    def columns(self, t0, t1, W):
        if self.mn is None:
            return self.wave.columns(t0, t1, W)
        return envelope(self.mn, self.mx, len(self.mn), PEAK_RATE, 0.0, t0, t1, W)


class Detail:
    """Fijne samples voor diep inzoomen (alleen het zichtbare stuk).
    t0/t1 in bewerkte tijd; `ver` = bewerkingsversie waarvoor het geldt."""
    def __init__(self, path, t0, sr, data, ver):
        self.path, self.t0, self.sr, self.data, self.ver = path, t0, sr, data, ver
        self.t1 = t0 + len(data) / sr

    def columns(self, t0, t1, W):
        return envelope(self.data, self.data, len(self.data), self.sr, self.t0, t0, t1, W)


def _cache_file(path):
    st = os.stat(path)
    key = f'{os.path.abspath(path).lower()}|{st.st_size}|{st.st_mtime_ns}|{PEAK_RATE}|{DECODE_SR}'
    return os.path.join(data_dir('cache'),
                        hashlib.sha1(key.encode('utf-8')).hexdigest()[:24] + '.npz')


def load_wave(path, codec, wave, cancel, on_update):
    """Streamt ffmpeg-uitvoer in blokken naar de envelop. Draait in een thread."""
    try:
        cf = _cache_file(path)
        if os.path.isfile(cf):
            z = np.load(cf)
            wave.append(z['mn'], z['mx'])
            wave.progress = 1.0
            wave.done = True
            on_update()
            return
    except Exception:
        cf = None

    B = DECODE_SR // PEAK_RATE
    total = max(1.0, len(wave.mn) / 1.02 / PEAK_RATE)
    p = subprocess.Popen(
        [FFMPEG, '-v', 'error', '-nostdin', *dec_args(codec), '-i', path,
         '-vn', '-map', '0:a:0', '-ac', '1', '-ar', str(DECODE_SR),
         '-f', 'f32le', 'pipe:1'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, creationflags=NOWIN, bufsize=0)
    buf = bytearray()
    step = 4 * B
    last = 0.0
    try:
        while True:
            if cancel.is_set():
                p.kill()
                return
            data = p.stdout.read(step * PEAK_RATE * 30)        # ±30 s audio
            if not data:
                break
            buf += data
            use = len(buf) // step * step
            if use:
                a = np.frombuffer(bytes(buf[:use]), np.float32).reshape(-1, B)
                wave.append(a.min(axis=1), a.max(axis=1))
                del buf[:use]
            now = time.monotonic()
            if now - last > 0.7:
                wave.progress = min(0.99, wave.seconds() / total)
                on_update()
                last = now
        p.wait()
        if len(buf) >= 4:
            a = np.frombuffer(bytes(buf[:len(buf) // 4 * 4]), np.float32)
            wave.append(np.array([a.min()], np.float32), np.array([a.max()], np.float32))
        if wave.n == 0:
            wave.error = 'Geen audio gedecodeerd.'
        else:
            wave.progress = 1.0
            wave.done = True
            if cf:
                try:
                    with wave.lock:
                        np.savez(cf, mn=wave.mn[:wave.n], mx=wave.mx[:wave.n])
                except Exception:
                    pass
    except Exception as ex:
        wave.error = str(ex)
    finally:
        if p.poll() is None:
            p.kill()
        on_update()


def load_detail(path, codec, src_t0, span, sr):
    r = subprocess.run(
        [FFMPEG, '-v', 'error', '-nostdin', *dec_args(codec),
         '-ss', f'{src_t0:.3f}', '-t', f'{span:.3f}', '-i', path,
         '-vn', '-map', '0:a:0', '-ac', '1', '-ar', str(sr), '-f', 'f32le', 'pipe:1'],
        capture_output=True, timeout=120, creationflags=NOWIN)
    raw = r.stdout[:len(r.stdout) // 4 * 4]
    if not raw:
        return None
    return np.frombuffer(raw, np.float32).copy()


# ═════════════════════════════════════════════════════════════════════════════
# Player
# ═════════════════════════════════════════════════════════════════════════════
class Player:
    """Speelt de bewerkte versie af: de overgebleven stukken worden achter elkaar
    als WAV-stroom naar ffplay gepijpt. Positie (bewerkte tijd) via wall-clock."""
    def __init__(self):
        self._proc = None
        self._cancel = threading.Event()
        self._hold = [None]
        self._active = False
        self._offset = 0.0
        self._end = 0.0
        self._t0 = 0.0

    def play(self, path, codec, segs, offset, end, volume=100, af=None):
        self.stop()
        if not FFPLAY or not segs:
            return False
        self._cancel = cancel = threading.Event()
        self._hold = hold = [None]
        self._active = True
        self._offset, self._end = max(0.0, offset), end
        self._t0 = time.time()
        self._proc = proc = subprocess.Popen(
            [FFPLAY, '-nodisp', '-autoexit', '-loglevel', 'quiet',
             '-volume', str(int(max(0, min(100, volume)))),
             *(['-af', af] if af else []),
             '-ignore_length', '1', '-f', 'wav', '-i', 'pipe:0'],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=NOWIN)

        def feed():
            try:
                feed_segments(path, codec, segs, PLAY_SR, PLAY_CH, proc.stdin, cancel, hold=hold)
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
        threading.Thread(target=feed, daemon=True).start()
        return True

    def stop(self):
        self._active = False
        self._cancel.set()
        dp = self._hold[0]
        if dp is not None and dp.poll() is None:
            try:
                dp.kill()
            except Exception:
                pass
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass

    def playing(self):
        if not self._active:
            return False
        if self._proc and self._proc.poll() is not None:
            self._active = False
            return False
        return True

    def pos(self):
        if not self._active:
            return None
        return min(self._end, self._offset + (time.time() - self._t0))


# ── themes ────────────────────────────────────────────────────────────────────
THEMES = {
    'dark': {
        'BG': '#1e1e1e', 'SURF': '#252526', 'SURF2': '#2d2d2d', 'SURF3': '#3a3a3a',
        'FG': '#d4d4d4', 'FGD': '#858585', 'ACC': '#0078d4', 'ACCFG': '#ffffff',
        'DANGER': '#c42b1c', 'BORDER': '#454545',
        'WAVE': '#4db8ff', 'WSEL': '#ffa040', 'SELBG': '#5a4320', 'CUR': '#ffffff',
        'CUT': '#e53935', 'MARKER': '#3ddc84', 'SIL': '#9e9e9e',
        'TL': '#2d2d2d', 'BTNBG': '#3a3a3a', 'BTNFG': '#cccccc', 'BTNACT': '#505050',
    },
    'light': {
        'BG': '#f0f0f0', 'SURF': '#ffffff', 'SURF2': '#f5f5f5', 'SURF3': '#e8e8e8',
        'FG': '#1a1a1a', 'FGD': '#666666', 'ACC': '#0067c0', 'ACCFG': '#ffffff',
        'DANGER': '#c42b1c', 'BORDER': '#cccccc',
        'WAVE': '#0067c0', 'WSEL': '#e07000', 'SELBG': '#ffe1bd', 'CUR': '#000000',
        'CUT': '#d32f2f', 'MARKER': '#1b9e4b', 'SIL': '#7a7a7a',
        'TL': '#e0e0e0', 'BTNBG': '#e1e1e1', 'BTNFG': '#1a1a1a', 'BTNACT': '#c8c8c8',
    }
}

TICKS = [.1, .2, .5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800,
         3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800]


def _bind_wheel(widget, fn):
    widget.bind('<MouseWheel>', lambda e: fn(e, 1 if e.delta > 0 else -1))
    widget.bind('<Button-4>', lambda e: fn(e, 1))      # Linux
    widget.bind('<Button-5>', lambda e: fn(e, -1))


# ═════════════════════════════════════════════════════════════════════════════
class WaveCanvas(tk.Canvas):
    TLH = 24; HR = 5

    def __init__(self, master, app, **kw):
        super().__init__(master, bd=0, highlightthickness=0, **kw)
        self.app = app
        self.v0 = 0.0; self.v1 = 0.0
        self._drag = None
        self._px = 0
        self._last_cur = None
        self._ckey = None; self._ccoords = None

        self.bind('<Configure>',       lambda e: self.draw())
        self.bind('<ButtonPress-1>',   self._press)
        self.bind('<B1-Motion>',       self._move)
        self.bind('<ButtonRelease-1>', self._release)
        self.bind('<Button-3>',        self._rmenu)
        _bind_wheel(self, self._wheel)
        self.bind('<Shift-MouseWheel>', lambda e: self.pan(-0.15 if e.delta > 0 else 0.15))

    # ── geometrie ─────────────────────────────────────────────────────────────
    def _W(self):  return max(1, self.winfo_width())
    def _H(self):  return max(1, self.winfo_height())
    def _WH(self): return self._H() - self.TLH
    def dur(self): return self.app.dur()

    def t2x(self, t):
        sp = self.v1 - self.v0
        return 0.0 if sp <= 0 else (t - self.v0) / sp * self._W()

    def x2t(self, x):
        t = self.v0 + x / self._W() * (self.v1 - self.v0)
        return max(0.0, min(self.dur(), t))

    # ── view ──────────────────────────────────────────────────────────────────
    def reset_view(self):
        self.v0, self.v1 = 0.0, self.dur()
        self.draw(); self.app.view_changed()

    def set_view(self, v0, span):
        d = self.dur()
        if d <= 0:
            return
        span = max(min(MIN_SPAN, d), min(d, span))
        v0 = max(0.0, min(d - span, v0))
        self.v0, self.v1 = v0, v0 + span
        self.draw(); self.app.view_changed()

    def zoom(self, f, center=None):
        sp = self.v1 - self.v0
        if center is None:
            center = self.v0 + sp / 2
        r = (center - self.v0) / sp if sp > 0 else .5
        nsp = sp * f
        self.set_view(center - r * max(min(MIN_SPAN, self.dur()), min(self.dur(), nsp)), nsp)

    def pan(self, frac):
        sp = self.v1 - self.v0
        self.set_view(self.v0 + sp * frac, sp)

    def goto(self, s, e):
        d = self.dur()
        span = max(MIN_SPAN, (e - s) * 1.3)
        if span >= d:
            self.set_view(0, d)
        else:
            self.set_view((s + e) / 2 - span / 2, span)

    def clear(self):
        self.v0 = self.v1 = 0.0
        self._ckey = None
        self.draw()

    # ── tekenen ───────────────────────────────────────────────────────────────
    def _env_coords(self, W, WH):
        app = self.app
        view = app.view
        key = (self.v0, self.v1, W, WH, app.wave.n if app.wave else 0,
               id(view), id(app.detail), app.wave.peak if app.wave else 0)
        if key == self._ckey:
            return self._ccoords
        res = None
        d = app.detail
        if (d is not None and d.ver == app.ver and d.t0 <= self.v0
                and d.t1 >= min(self.v1, self.dur() - 0.05)):
            res = d.columns(self.v0, self.v1, W)
        if res is None and view is not None:
            res = view.columns(self.v0, self.v1, W)
        coords = None
        if res is not None:
            lo, hi, valid = res
            xs = np.nonzero(valid)[0]
            if len(xs) >= 2:
                sc = (WH * 0.46) / max(app.wave.peak, 1e-6)
                cy = WH / 2
                top = cy - np.clip(hi[xs], -1.2, 1.2) * sc
                bot = cy - np.clip(lo[xs], -1.2, 1.2) * sc
                bot = np.maximum(bot, top + 1)
                xf = xs.astype(np.float64)
                pts = np.concatenate([np.column_stack([xf, top]),
                                      np.column_stack([xf[::-1], bot[::-1]])])
                coords = pts.ravel().tolist()
        self._ckey, self._ccoords = key, coords
        return coords

    def draw(self):
        T = self.app.T; W = self._W(); H = self._H(); WH = self._WH()
        self.delete('all')
        self.create_rectangle(0, 0, W, WH, fill=T['SURF2'], outline='')
        self.create_rectangle(0, WH, W, H, fill=T['TL'], outline='')
        app = self.app
        d = self.dur()
        if app.wave is None or d <= 0 or self.v1 <= self.v0:
            msg = ('Duur bepalen …' if app.cur_file() and d <= 0
                   else 'Selecteer een bestand om de audiogolf te laden')
            self.create_text(W // 2, WH // 2, text=msg, fill=T['FGD'], font=('Segoe UI', 10))
            return

        sel = app.sel
        if sel and sel[1] >= self.v0 and sel[0] <= self.v1:
            self.create_rectangle(self.t2x(sel[0]), 0, self.t2x(sel[1]), WH,
                                  fill=T['SELBG'], outline='')

        coords = self._env_coords(W, WH)
        if coords:
            self.create_polygon(*coords, fill=T['WAVE'], outline=T['WAVE'])
        self.create_line(0, WH // 2, W, WH // 2, fill=T['BORDER'])

        # gevonden stiltes (grijs gearceerd = wordt verwijderd bij 'Verwijder stiltes')
        for a, b in app.sil:
            if b >= self.v0 and a <= self.v1:
                x0, x1 = self.t2x(a), max(self.t2x(b), self.t2x(a) + 2)
                self.create_rectangle(x0, 0, x1, WH, fill=T['SIL'], stipple='gray50', outline='')
                self.create_rectangle(x0, WH - 5, x1, WH, fill=T['SIL'], outline='')

        # knippunten (rode streepjes)
        for c in app.cuts:
            if self.v0 <= c <= self.v1:
                x = self.t2x(c)
                self.create_line(x, 0, x, WH, fill=T['CUT'], width=2, dash=(3, 3))
                self.create_polygon(x - 4, WH, x + 4, WH, x, WH - 6, fill=T['CUT'], outline='')

        w = app.wave
        if w.error:
            self.create_text(W // 2, 14, text=f'⚠  Audiogolf laden mislukt: {w.error[:80]}',
                             fill=T['DANGER'], font=('Segoe UI', 9, 'bold'))
        elif not w.done:
            self.create_text(W - 8, 12, anchor='e',
                             text=f'Audiogolf laden … {w.progress * 100:.0f}%',
                             fill=T['ACC'], font=('Segoe UI', 9, 'bold'))

        # selectieranden + label
        if sel and sel[1] >= self.v0 and sel[0] <= self.v1:
            s, e = sel
            xs, xe = self.t2x(s), self.t2x(e)
            for hx in (xs, xe):
                self.create_line(hx, 0, hx, WH, fill=T['WSEL'], width=2)
                self.create_oval(hx - self.HR, WH / 2 - self.HR, hx + self.HR, WH / 2 + self.HR,
                                 fill=T['ACC'], outline=T['SURF'])
            txt = f'{fmt_t(s)} – {fmt_t(e)}   ({fmt_t(e - s)})'
            lw = 4 + 6 * len(txt)
            lx = max(lw / 2 + 2, min((xs + xe) / 2, W - lw / 2 - 2))
            self.create_rectangle(lx - lw / 2, 2, lx + lw / 2, 16, fill=T['SURF3'], outline='')
            self.create_text(lx, 9, text=txt, fill=T['ACC'], font=('Segoe UI', 7, 'bold'))

        # startmarker (groen)
        if app.marker is not None and self.v0 <= app.marker <= self.v1:
            mx = self.t2x(app.marker)
            self.create_line(mx, 0, mx, WH, fill=T['MARKER'], width=1)
            self.create_polygon(mx - 5, 0, mx + 5, 0, mx, 7, fill=T['MARKER'], outline='')

        self._draw_tl(WH, W)
        self._last_cur = None
        self.set_cur(app._pl.pos() if app._pl.playing() else None, follow=False)
        app._schedule_detail()

    def _draw_tl(self, y, W):
        T = self.app.T; app = self.app
        if app.sel and app.sel[1] >= self.v0 and app.sel[0] <= self.v1:
            s, e = app.sel
            self.create_rectangle(self.t2x(s), y + 5, max(self.t2x(e), self.t2x(s) + 2),
                                  y + 8, fill=T['WSEL'], outline='')
        vd = self.v1 - self.v0
        lab = 100 if self.v1 >= 86400 else 70
        iv = TICKS[-1]
        for c in TICKS:
            if vd / c <= W / lab:
                iv = c
                break
        t = math.ceil(self.v0 / iv) * iv
        while t <= self.v1 + 1e-6:
            x = self.t2x(t)
            self.create_line(x, y, x, y + 9, fill=T['FGD'])
            self.create_text(x, y + 16, text=fmt_t(t, iv < 1), fill=T['FGD'],
                             font=('Segoe UI', 7), anchor='center')
            t += iv

    def set_cur(self, pos, follow=True):
        self.delete('cursor')
        if pos is None:
            self._last_cur = None
            return
        sp = self.v1 - self.v0
        if (follow and self._last_cur is not None and self._last_cur <= self.v1 < pos
                and sp < self.dur()):
            self._last_cur = pos
            self.set_view(pos - sp * 0.05, sp)       # pagina verder (tekent opnieuw)
            return
        self._last_cur = pos
        if self.v0 <= pos <= self.v1:
            x = self.t2x(pos)
            self.create_line(x, 0, x, self._WH(), fill=self.app.T['CUR'], width=2,
                             dash=(4, 3), tags='cursor')

    # ── muis ──────────────────────────────────────────────────────────────────
    def _press(self, e):
        self.focus_set()
        if self.dur() <= 0 or self.v1 <= self.v0 or e.y > self._WH():
            return
        sel = self.app.sel
        if sel:
            for side, t in (('L', sel[0]), ('R', sel[1])):
                if abs(e.x - self.t2x(t)) <= self.HR + 3:
                    self._drag = ['edge', side]
                    return
        self._drag = ['new', self.x2t(e.x), False]
        self._px = e.x

    def _move(self, e):
        d = self._drag
        if not d:
            return
        app = self.app
        t = self.x2t(e.x)
        if d[0] == 'edge':
            if not app.sel:
                return
            s, en = app.sel
            app.sel = [min(t, en - 0.01), en] if d[1] == 'L' else [s, max(t, s + 0.01)]
            self.config(cursor='sb_h_double_arrow')
        else:
            if not d[2]:
                if abs(e.x - self._px) < 4:
                    return
                d[2] = True
            app.sel = [min(d[1], t), max(d[1], t)]
            self.config(cursor='crosshair')
        self.draw(); app.sel_changed()

    def _release(self, e):
        d, self._drag = self._drag, None
        self.config(cursor='')
        if not d:
            return
        if d[0] == 'new' and not d[2]:
            self.app.click_at(d[1])              # klik = startpositie
            return
        if self.app.sel and self.app.sel[1] - self.app.sel[0] < 0.01:
            self.app.sel = None
        self.draw(); self.app.sel_changed()

    def _rmenu(self, e):
        if self.dur() <= 0:
            return
        t = self.x2t(e.x)
        app = self.app
        m = tk.Menu(self, tearoff=0)
        st = 'normal' if app.sel else 'disabled'
        m.add_command(label='✂  Verwijder selectie          Del', state=st,
                      command=app._delete_sel)
        m.add_command(label='💾  Selectie opslaan…', state=st,
                      command=lambda: app._save(sel_only=True))
        m.add_command(label='▶  Selectie afspelen', state=st, command=app._play_sel)
        m.add_command(label='Selectie wissen                 Esc', state=st,
                      command=app._sel_clear)
        m.add_separator()
        m.add_command(label='▶  Afspelen vanaf hier', command=lambda: app._play_from(t))
        hit = [i for i, (a, b) in enumerate(app.sil) if a <= t <= b]
        if hit:
            m.add_separator()
            m.add_command(label='Deze stilte NIET verwijderen', command=lambda: app._sil_skip(hit))
            a, b = app.sil[hit[0]]
            m.add_command(label='▶  Deze stilte beluisteren', command=lambda: app._play_from(a, b))
        if app.sil:
            m.add_command(label='Alle stilte-markeringen wissen', command=app._sil_clear)
        m.add_separator()
        m.add_command(label='↶  Ongedaan maken             Ctrl+Z',
                      state='normal' if app._undo else 'disabled', command=app._undo_last)
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    def _wheel(self, e, d):
        if self.dur() <= 0:
            return
        self.zoom(0.75 if d > 0 else 1.33, self.x2t(e.x))


# ═════════════════════════════════════════════════════════════════════════════
class MiniMap(tk.Canvas):
    H = 34

    def __init__(self, master, app, wc, **kw):
        super().__init__(master, height=self.H, bd=0, highlightthickness=0, **kw)
        self.app = app; self.wc = wc; self._d = False
        self._ckey = None; self._ccoords = None
        self.bind('<Configure>',       lambda e: self.draw_full())
        self.bind('<ButtonPress-1>',   self._press)
        self.bind('<B1-Motion>',       self._move)
        self.bind('<ButtonRelease-1>', lambda e: setattr(self, '_d', False))
        _bind_wheel(self, lambda e, d: wc.zoom(0.75 if d > 0 else 1.33))

    def _W(self): return max(1, self.winfo_width())

    def draw_full(self):
        T = self.app.T; W = self._W(); H = self.H
        self.delete('all')
        self.create_rectangle(0, 0, W, H, fill=T['SURF2'], outline='')
        app = self.app; d = app.dur(); w = app.wave
        if w is None or d <= 0 or app.view is None:
            return
        key = (W, w.n, w.peak, d, id(app.view))
        if key != self._ckey:
            res = app.view.columns(0.0, d, W)
            coords = None
            if res is not None:
                lo, hi, valid = res
                xs = np.nonzero(valid)[0]
                if len(xs) >= 2:
                    sc = (H - 8) * 0.48 / max(w.peak, 1e-6); cy = H / 2
                    top = cy - hi[xs] * sc
                    bot = np.maximum(cy - lo[xs] * sc, top + 1)
                    xf = xs.astype(np.float64)
                    coords = np.concatenate([np.column_stack([xf, top]),
                                             np.column_stack([xf[::-1], bot[::-1]])]).ravel().tolist()
            self._ckey, self._ccoords = key, coords
        if self._ccoords:
            self.create_polygon(*self._ccoords, fill=T['WAVE'], outline=T['WAVE'])
        for a, b in app.sil:
            self.create_rectangle(a / d * W, H - 6, max(a / d * W + 1, b / d * W), H,
                                  fill=T['SIL'], outline='')
        for c in app.cuts:
            x = c / d * W
            self.create_line(x, 0, x, H, fill=T['CUT'], width=2)
        if app.sel:
            s, e = app.sel
            x0 = s / d * W; x1 = max(x0 + 2, e / d * W)
            self.create_rectangle(x0, 0, x1, 3, fill=T['WSEL'], outline='')
        self.draw_vp()

    def draw_vp(self):
        T = self.app.T; W = self._W(); d = self.app.dur()
        self.delete('vp')
        if d <= 0:
            return
        x0 = self.wc.v0 / d * W; x1 = max(x0 + 3, self.wc.v1 / d * W)
        self.create_rectangle(x0, 1, x1, self.H - 1, outline=T['ACC'], width=2, tags='vp')

    def _press(self, e): self._d = True; self._pan(e.x)

    def _move(self, e):
        if self._d:
            self._pan(e.x)

    def _pan(self, x):
        d = self.app.dur()
        if d <= 0:
            return
        sp = self.wc.v1 - self.wc.v0
        self.wc.set_view(x / self._W() * d - sp / 2, sp)


# ═════════════════════════════════════════════════════════════════════════════
# App – base class switches between TkinterDnD.Tk and tk.Tk
# ═════════════════════════════════════════════════════════════════════════════
_Base = TkinterDnD.Tk if HAS_DND else tk.Tk


class App(_Base):

    def __init__(self):
        super().__init__()
        check_requirements()
        self._tn = 'light'; self.T = THEMES['light']

        self.geometry('1400x960'); self.minsize(1100, 800)
        self.configure(bg=self.T['BG'])

        def _ico_path():
            for base in [getattr(sys, '_MEIPASS', None),
                         os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else None,
                         os.path.dirname(os.path.abspath(__file__))]:
                if base:
                    p = os.path.join(base, 'audioconvert.ico')
                    if os.path.isfile(p):
                        return p
            return None
        _i = _ico_path()
        if _i:
            try: self.iconbitmap(_i)
            except Exception: pass

        # state
        self.files = []; self.sel_idx = None
        self.wave = None; self.view = None; self.detail = None
        self.sel = None; self.marker = None
        self.keep = []; self._saved_keep = []; self._undo = []
        self.cuts = []; self.ver = 0
        self.sil = []; self._scan = None            # gevonden stiltes / ruwe scan (ver, kind, vals)
        self._det_kind, self._det_txt = detector_kind()
        self._src_dur = 0.0; self._dur = 0.0
        self._wave_token = 0; self._wave_cancel = threading.Event()
        self._detail_token = 0; self._detail_after = None; self._detail_busy = False
        self._job = None; self._prog_last = 0.0
        self._pl = Player(); self._poll = None; self._vol_after = None; self._play_end = None
        self._q = queue.Queue()
        self._probe_q = queue.Queue()
        self._keep_ui = {'out': '', 'br': '192k', 'fmt': 'MP3', 'vol': 100,
                         'minsil': '3 s', 'sens': 'Normaal', 'opt': OPT_DEFAULT, 'csv': False}

        self._styles()
        self._ui()
        self._register_dnd()
        self._title()
        self.bind_all('<Delete>',    lambda e: self._key(e, self._delete_sel))
        self.bind_all('<Control-z>', lambda e: self._key(e, self._undo_last))
        self.bind_all('<Control-Z>', lambda e: self._key(e, self._undo_last))
        self.bind_all('<Control-s>', lambda e: self._save())
        self.bind_all('<Control-S>', lambda e: self._save())
        self.bind_all('<Escape>',    lambda e: self._key(e, self._sel_clear))
        threading.Thread(target=self._probe_worker, daemon=True).start()
        self.protocol('WM_DELETE_WINDOW', self._close)
        self.after(40, self._pump)

    def _key(self, e, fn):
        """Sneltoets niet uitvoeren als je in een tekstveld aan het typen bent."""
        if isinstance(e.widget, (tk.Entry, ttk.Entry, ttk.Combobox, tk.Text)):
            return
        fn()
        return 'break'

    # ── thread → GUI ──────────────────────────────────────────────────────────
    def _post(self, fn):
        self._q.put(fn)

    def _pump(self):
        try:
            for _ in range(200):
                fn = self._q.get_nowait()
                try:
                    fn()
                except Exception as ex:
                    print('GUI-callback fout:', ex, file=sys.stderr)
        except queue.Empty:
            pass
        self.after(40, self._pump)

    def _register_dnd(self):
        if HAS_DND:
            self.drop_target_register(DND_FILES)
            self.dnd_bind('<<Drop>>', self._dnd_drop)

    def _dnd_drop(self, event):
        paths = re.findall(r'\{([^}]+)\}|([^\s{}]+)', event.data)
        self._add_paths([a or b for a, b in paths])

    # ── state helpers ─────────────────────────────────────────────────────────
    def cur_file(self):
        if self.sel_idx is None or self.sel_idx >= len(self.files):
            return None
        return self.files[self.sel_idx]

    def dur(self):
        return self._dur

    def dirty(self):
        return self.keep != self._saved_keep

    def _title(self):
        f = self.cur_file()
        t = f'AudioForge {__version__}'
        if f:
            t += f"  —  {f['name']}" + ('  *' if self.dirty() else '')
        self.title(t)

    # ── styles ────────────────────────────────────────────────────────────────
    def _styles(self):
        T = self.T; s = ttk.Style(self); s.theme_use('clam')
        s.configure('.', background=T['BG'], foreground=T['FG'],
                    font=('Segoe UI', 9), borderwidth=0, relief='flat')
        s.configure('TFrame', background=T['BG'])
        s.configure('TLabel', background=T['BG'], foreground=T['FG'], font=('Segoe UI', 9))
        s.configure('TEntry', fieldbackground=T['SURF3'], foreground=T['FG'],
                    insertcolor=T['FG'], borderwidth=1, relief='flat', padding=(4, 3))
        s.configure('TCombobox', fieldbackground=T['SURF3'], background=T['SURF3'],
                    foreground=T['FG'], arrowcolor=T['FG'],
                    selectbackground=T['ACC'], selectforeground=T['ACCFG'],
                    borderwidth=1, relief='flat')
        s.map('TCombobox', fieldbackground=[('readonly', T['SURF3']), ('disabled', T['SURF2'])],
              foreground=[('readonly', T['FG']), ('disabled', T['FGD'])],
              background=[('readonly', T['SURF3'])])
        self.option_add('*TCombobox*Listbox.background', T['SURF2'])
        self.option_add('*TCombobox*Listbox.foreground', T['FG'])
        s.configure('Horizontal.TProgressbar', troughcolor=T['SURF3'],
                    background=T['ACC'], borderwidth=0, thickness=8)
        s.configure('TScrollbar', background=T['SURF3'], troughcolor=T['SURF2'],
                    arrowcolor=T['FGD'], borderwidth=0)
        for nm, bg, fg, act in [
            ('W.TButton', T['BTNBG'], T['BTNFG'], T['BTNACT']),
            ('A.TButton', T['ACC'],   T['ACCFG'], T['SURF3']),
            ('D.TButton', T['DANGER'], '#fff',    '#a02020'),
        ]:
            s.configure(nm, background=bg, foreground=fg, font=('Segoe UI', 9),
                        padding=(8, 4), borderwidth=1, relief='flat')
            s.map(nm, background=[('active', act), ('pressed', act), ('disabled', T['SURF3'])],
                  foreground=[('active', fg), ('disabled', T['FGD'])])
        for nm, bg, fg, act in [
            ('BA.TButton', T['ACC'],    T['ACCFG'], T['SURF3']),
            ('BD.TButton', T['DANGER'], '#fff',     '#a02020'),
            ('BW.TButton', T['BTNBG'],  T['BTNFG'], T['BTNACT']),
        ]:
            s.configure(nm, background=bg, foreground=fg, font=('Segoe UI', 10, 'bold'),
                        padding=(14, 7), borderwidth=1, relief='flat')
            s.map(nm, background=[('active', act), ('pressed', act), ('disabled', T['SURF3'])],
                  foreground=[('active', fg), ('disabled', T['FGD'])])

    # ── UI ────────────────────────────────────────────────────────────────────
    def _ui(self):
        T = self.T
        hdr = tk.Frame(self, bg=T['SURF'], height=44)
        hdr.pack(fill='x'); hdr.pack_propagate(False)
        tk.Label(hdr, text='AudioForge', bg=T['SURF'], fg=T['FG'],
                 font=('Segoe UI', 14, 'bold')).pack(side='left', padx=16, pady=10)
        tk.Label(hdr, text=f'v{__version__}  ·  {__build__}  ·  audio converter & editor',
                 bg=T['SURF'], fg=T['FGD'], font=('Segoe UI', 9)).pack(side='left', pady=14)
        if not HAS_DND:
            tk.Label(hdr, text='⚠  pip install tkinterdnd2  voor drag-drop',
                     bg=T['SURF'], fg='#e08000', font=('Segoe UI', 8)).pack(side='left', padx=20)
        if not FFPLAY:
            tk.Label(hdr, text='⚠  ffplay niet gevonden — afspelen niet mogelijk',
                     bg=T['SURF'], fg='#e08000', font=('Segoe UI', 8)).pack(side='left', padx=20)
        ttk.Button(hdr, text='Thema', style='W.TButton',
                   command=self._theme).pack(side='right', padx=12, pady=8)

        # statusbalk + voortgang/annuleren
        self.v_status = tk.StringVar(value='Klaar.')
        sb = tk.Frame(self, bg=T['SURF'], height=26)
        sb.pack(fill='x', side='bottom'); sb.pack_propagate(False)
        tk.Frame(sb, bg=T['BORDER'], height=1).pack(fill='x', side='top')
        tk.Label(sb, textvariable=self.v_status, bg=T['SURF'], fg=T['FGD'],
                 font=('Segoe UI', 8)).pack(side='left', padx=10, pady=3)
        self._jobbox = tk.Frame(sb, bg=T['SURF'])
        self.v_jobtxt = tk.StringVar(value='')
        tk.Label(self._jobbox, textvariable=self.v_jobtxt, bg=T['SURF'], fg=T['ACC'],
                 font=('Segoe UI', 8, 'bold')).pack(side='left', padx=6)
        self._jobpb = ttk.Progressbar(self._jobbox, length=240, mode='determinate', maximum=1000)
        self._jobpb.pack(side='left', pady=5)
        ttk.Button(self._jobbox, text='Annuleren', style='D.TButton',
                   command=self._job_cancel).pack(side='left', padx=8)

        main = tk.Frame(self, bg=T['BG']); main.pack(fill='both', expand=True)
        self._left(main); self._right(main)

    def _left(self, p):
        T = self.T
        lf = tk.Frame(p, bg=T['BG'], width=290)
        lf.pack(side='left', fill='y', padx=(10, 0), pady=10)
        lf.pack_propagate(False)

        hr = tk.Frame(lf, bg=T['BG']); hr.pack(fill='x', pady=(0, 4))
        tk.Label(hr, text='Bestanden', bg=T['BG'], fg=T['FG'],
                 font=('Segoe UI', 9, 'bold')).pack(side='left')
        ttk.Button(hr, text='Toevoegen', style='A.TButton',
                   command=self._add).pack(side='right', padx=(4, 0))
        ttk.Button(hr, text='Leegmaken', style='W.TButton',
                   command=self._clear).pack(side='right')

        tk.Label(lf, text=('Sleep bestanden hierheen' if HAS_DND
                           else 'Drag-drop: pip install tkinterdnd2'),
                 bg=T['BG'], fg=T['FGD'], font=('Segoe UI', 8, 'italic')).pack(anchor='w', pady=(0, 3))

        lbf = tk.Frame(lf, bg=T['BORDER'], bd=1); lbf.pack(fill='both', expand=True)
        self.lb = tk.Listbox(lbf, bg=T['SURF2'], fg=T['FG'], exportselection=False,
                             selectbackground=T['ACC'], selectforeground=T['ACCFG'],
                             activestyle='none', font=('Segoe UI', 9),
                             borderwidth=0, highlightthickness=0)
        sb2 = ttk.Scrollbar(lbf, orient='vertical', command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb2.set)
        sb2.pack(side='right', fill='y'); self.lb.pack(fill='both', expand=True)
        self.lb.bind('<<ListboxSelect>>', self._sel)

        of = tk.Frame(lf, bg=T['BG']); of.pack(fill='x', pady=(5, 0))
        ttk.Button(of, text='▲', style='W.TButton', width=3, command=self._up).pack(side='left', padx=(0, 3))
        ttk.Button(of, text='▼', style='W.TButton', width=3, command=self._dn).pack(side='left', padx=(0, 3))
        ttk.Button(of, text='Uit lijst', style='W.TButton', command=self._rm).pack(side='right')

    def _right(self, p):
        T = self.T
        rf = tk.Frame(p, bg=T['BG'])
        rf.pack(side='left', fill='both', expand=True, padx=10, pady=10)

        wc = tk.Frame(rf, bg=T['SURF'], highlightbackground=T['BORDER'], highlightthickness=1)
        wc.pack(fill='both', expand=True, pady=(0, 6))
        self.wv = WaveCanvas(wc, self, bg=T['SURF2'], height=240)
        self.wv.pack(fill='both', expand=True, padx=4, pady=(4, 2))
        self.mm = MiniMap(wc, self, self.wv, bg=T['SURF3'])
        self.mm.pack(fill='x', padx=4, pady=(0, 2))

        # Rij 1: transport + zoom + volume
        pc = tk.Frame(wc, bg=T['SURF']); pc.pack(fill='x', padx=6, pady=(4, 2))
        ttk.Button(pc, text='▶ Afspelen', style='A.TButton',
                   command=self._play).pack(side='left', padx=(0, 3))
        ttk.Button(pc, text='▶ Selectie', style='W.TButton',
                   command=self._play_sel).pack(side='left', padx=(0, 3))
        ttk.Button(pc, text='■ Stop', style='W.TButton',
                   command=self._stop).pack(side='left', padx=(0, 14))
        ttk.Button(pc, text='+ Zoom', style='W.TButton',
                   command=lambda: self.wv.zoom(.6)).pack(side='left', padx=(0, 2))
        ttk.Button(pc, text='− Zoom', style='W.TButton',
                   command=lambda: self.wv.zoom(1 / .6)).pack(side='left', padx=(0, 2))
        ttk.Button(pc, text='Zoom selectie', style='W.TButton',
                   command=self._zoom_sel).pack(side='left', padx=(0, 2))
        ttk.Button(pc, text='Alles', style='W.TButton',
                   command=self.wv.reset_view).pack(side='left', padx=(0, 10))
        tk.Label(pc, text='Vol:', bg=T['SURF'], fg=T['FGD'],
                 font=('Segoe UI', 8)).pack(side='left', padx=(8, 2))
        self.v_vol = tk.IntVar(value=self._keep_ui['vol'])
        tk.Scale(pc, variable=self.v_vol, from_=0, to=100, orient='horizontal',
                 length=130, showvalue=True, resolution=1, bg=T['SURF'], fg=T['FGD'],
                 activebackground=T['ACC'], troughcolor=T['SURF3'], highlightthickness=1,
                 highlightbackground=T['BORDER'], bd=1, sliderrelief='raised',
                 command=lambda v: self._vol_changed()).pack(side='left', padx=(0, 8))

        # Rij 2: voortgang afspelen
        pc2 = tk.Frame(wc, bg=T['SURF']); pc2.pack(fill='x', padx=6, pady=(0, 6))
        self._pb_canvas = tk.Canvas(pc2, height=8, bg=T['SURF3'], highlightthickness=0, bd=0)
        self._pb_canvas.pack(side='left', fill='x', expand=True, padx=(0, 8))
        self._pb_bar = self._pb_canvas.create_rectangle(0, 0, 0, 8, fill=T['ACC'], outline='')
        self.v_playtime = tk.StringVar(value='')
        tk.Label(pc2, textvariable=self.v_playtime, bg=T['SURF'], fg=T['ACC'],
                 font=('Segoe UI', 9, 'bold'), width=30).pack(side='left')

        # ── bewerken
        self._hdr(rf, 'Bewerken')
        ed = self._card(rf)
        er = tk.Frame(ed, bg=T['SURF']); er.pack(fill='x', padx=8, pady=(8, 4))
        ttk.Button(er, text='✂  Verwijder selectie   (Del)', style='BD.TButton',
                   command=self._delete_sel).pack(side='left', padx=(0, 6))
        self.b_undo = ttk.Button(er, text='↶  Ongedaan maken   (Ctrl+Z)', style='BW.TButton',
                                 command=self._undo_last)
        self.b_undo.pack(side='left', padx=(0, 6))
        ttk.Button(er, text='💾  Opslaan…   (Ctrl+S)', style='BA.TButton',
                   command=self._save).pack(side='right')
        self.b_selsave = ttk.Button(er, text='💾  Selectie opslaan…', style='BW.TButton',
                                    command=lambda: self._save(sel_only=True))
        self.b_selsave.pack(side='right', padx=(0, 6))
        self.b_selsave.configure(state='normal' if self.sel else 'disabled')

        sr_ = tk.Frame(ed, bg=T['SURF']); sr_.pack(fill='x', padx=8, pady=(2, 4))
        tk.Label(sr_, text='Selectie  van', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_cs = tk.StringVar(value='')
        e1 = ttk.Entry(sr_, textvariable=self.v_cs, width=15); e1.pack(side='left', padx=(4, 6))
        tk.Label(sr_, text='tot', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_ce = tk.StringVar(value='')
        e2 = ttk.Entry(sr_, textvariable=self.v_ce, width=15); e2.pack(side='left', padx=(4, 6))
        for en in (e1, e2):
            en.bind('<Return>', lambda e: self._sel_apply())
        ttk.Button(sr_, text='Selecteer', style='W.TButton',
                   command=self._sel_apply).pack(side='left', padx=(0, 3))
        ttk.Button(sr_, text='Wis selectie', style='W.TButton',
                   command=self._sel_clear).pack(side='left')
        tk.Label(ed, text='Slepen in de golf = selecteren · randen verslepen = bijstellen · '
                          'klik = startpunt · muiswiel = zoom · Shift+wiel = schuiven · '
                          'rechtsklik = menu.\n'
                          'Verwijderen gebeurt eerst alleen hier in AudioForge (rode streepjes = knippunten). '
                          'Opslaan = hele bewerkte opname (zelfde naam = overschrijven); '
                          'Selectie opslaan = alleen het geselecteerde stuk.',
                 bg=T['SURF'], fg=T['FGD'], justify='left',
                 font=('Segoe UI', 8)).pack(anchor='w', padx=8, pady=(0, 8))

        # ── transcriptie
        self._hdr(rf, 'Transcriptie')
        tc = self._card(rf)
        tr = tk.Frame(tc, bg=T['SURF']); tr.pack(fill='x', padx=8, pady=(8, 4))
        ttk.Button(tr, text='🔍  Stiltes zoeken', style='W.TButton',
                   command=self._sil_scan).pack(side='left', padx=(0, 4))
        self.b_sildel = ttk.Button(tr, text='✂  Verwijder gevonden stiltes', style='D.TButton',
                                   command=self._sil_delete)
        self.b_sildel.pack(side='left', padx=(0, 14))
        tk.Label(tr, text='Min. stilte:', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_minsil = tk.StringVar(value=self._keep_ui['minsil'])
        ttk.Combobox(tr, textvariable=self.v_minsil, values=SIL_MINS, width=5,
                     state='readonly').pack(side='left', padx=(4, 12))
        tk.Label(tr, text='Gevoeligheid:', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_sens = tk.StringVar(value=self._keep_ui['sens'])
        ttk.Combobox(tr, textvariable=self.v_sens, values=list(SENS), width=20,
                     state='readonly').pack(side='left', padx=(4, 12))
        self.v_silinfo = tk.StringVar(value='')
        tk.Label(tr, textvariable=self.v_silinfo, bg=T['SURF'], fg=T['ACC'],
                 font=('Segoe UI', 9, 'bold')).pack(side='left')
        for v in (self.v_minsil, self.v_sens):
            v.trace_add('write', lambda *_: self._sil_recalc())

        to = tk.Frame(tc, bg=T['SURF']); to.pack(fill='x', padx=8, pady=(2, 2))
        tk.Label(to, text='Bij opslaan optimaliseren voor transcriptie:',
                 bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_opt = tk.StringVar(value=self._keep_ui['opt'])
        ttk.Combobox(to, textvariable=self.v_opt, values=list(OPT_MODES), width=30,
                     state='readonly').pack(side='left', padx=(6, 0))
        self.v_csv = tk.BooleanVar(value=self._keep_ui['csv'])
        tk.Checkbutton(to, text='Tijdkoppeling (.csv) meeschrijven', variable=self.v_csv,
                       bg=T['SURF'], fg=T['FG'], selectcolor=T['SURF3'],
                       activebackground=T['SURF'], activeforeground=T['FG'],
                       highlightthickness=0, bd=0).pack(side='left', padx=(16, 0))
        tk.Label(tc, text=f'{self._det_txt}.   Grijs = gevonden stilte (rechtsklik = overslaan of '
                          'beluisteren); van elke stilte blijft 1 s pauze staan.\n'
                          'Optimaliseren = 16 kHz mono, zachte/verre sprekers versterkt; Afspelen laat '
                          'de gekozen stand horen.',
                 bg=T['SURF'], fg=(T['FGD'] if self._det_kind == 'vad' else '#e08000'),
                 justify='left', font=('Segoe UI', 8)).pack(anchor='w', padx=8, pady=(0, 8))

        ir = tk.Frame(rf, bg=T['SURF'], highlightbackground=T['BORDER'], highlightthickness=1)
        ir.pack(fill='x', pady=(0, 6))
        self.v_name = self._cell(ir, 'Bestand', '—')
        self.v_dur  = self._cell(ir, 'Duur', '—')
        self.v_selinfo = self._cell(ir, 'Selectie', '—')
        self.v_editinfo = self._cell(ir, 'Verwijderd (niet opgeslagen)', '—')

        # ── converteren + uitvoermap (onder)
        bot = tk.Frame(rf, bg=T['BG']); bot.pack(fill='x')
        c1 = tk.Frame(bot, bg=T['BG']); c1.pack(side='left', fill='both', expand=True, padx=(0, 6))
        c2 = tk.Frame(bot, bg=T['BG']); c2.pack(side='left', fill='both', expand=True)

        self._hdr(c1, 'Converteren  (UC-11/12)')
        cv = self._card(c1)
        br = tk.Frame(cv, bg=T['SURF']); br.pack(fill='x', padx=8, pady=(6, 4))
        tk.Label(br, text='Uitvoer:', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_fmt = tk.StringVar(value=self._keep_ui['fmt'])
        ttk.Combobox(br, textvariable=self.v_fmt, values=FORMATS, width=6,
                     state='readonly').pack(side='left', padx=(6, 14))
        tk.Label(br, text='MP3-bitrate:', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_br = tk.StringVar(value=self._keep_ui['br'])
        self.cb_br = ttk.Combobox(br, textvariable=self.v_br, values=BITRATES, width=7,
                                  state='readonly')
        self.cb_br.pack(side='left', padx=6)
        bc = tk.Frame(cv, bg=T['SURF']); bc.pack(fill='x', padx=8, pady=(0, 8))
        self.b_c1 = ttk.Button(bc, style='W.TButton', command=self._conv1)
        self.b_c2 = ttk.Button(bc, style='W.TButton', command=self._convall)
        self.b_c3 = ttk.Button(bc, style='W.TButton', command=self._merge)
        for b in (self.b_c1, self.b_c2, self.b_c3):
            b.pack(side='left', fill='x', expand=True, padx=(0, 3))
        self.v_fmt.trace_add('write', lambda *_: self._fmt_changed())
        self._fmt_changed()

        self._hdr(c2, 'Uitvoermap  (voor converteren)')
        oc = self._card(c2)
        oi = tk.Frame(oc, bg=T['SURF']); oi.pack(fill='x', padx=8, pady=(10, 12))
        self.v_out = tk.StringVar(value=self._keep_ui['out'])
        ttk.Entry(oi, textvariable=self.v_out).pack(side='left', fill='x', expand=True)
        ttk.Button(oi, text='…', style='W.TButton', width=3,
                   command=self._pick_out).pack(side='left', padx=(4, 0))
        self._edit_ui()

    def _hdr(self, p, t):
        T = self.T; f = tk.Frame(p, bg=T['BG']); f.pack(fill='x', pady=(4, 2))
        tk.Label(f, text=t, bg=T['BG'], fg=T['FGD'], font=('Segoe UI', 8, 'bold')).pack(side='left')
        tk.Frame(f, bg=T['BORDER'], height=1).pack(side='left', fill='x', expand=True, padx=5, pady=5)

    def _card(self, p, expand=False):
        T = self.T
        c = tk.Frame(p, bg=T['SURF'], highlightbackground=T['BORDER'], highlightthickness=1)
        c.pack(fill='both' if expand else 'x', expand=expand, pady=(0, 4))
        return c

    def _cell(self, p, lbl, val):
        T = self.T; c = tk.Frame(p, bg=T['SURF'])
        c.pack(side='left', fill='x', expand=True, padx=1, pady=1)
        tk.Label(c, text=lbl, bg=T['SURF'], fg=T['FGD'], font=('Segoe UI', 7)).pack(anchor='w', padx=8, pady=(4, 0))
        v = tk.StringVar(value=val)
        tk.Label(c, textvariable=v, bg=T['SURF'], fg=T['FG'],
                 font=('Segoe UI', 9, 'bold')).pack(anchor='w', padx=8, pady=(0, 4))
        return v

    def _fmt_changed(self):
        fmt = self.v_fmt.get()
        self.cb_br.configure(state='readonly' if fmt == 'MP3' else 'disabled')
        self.b_c1.configure(text=f'Dit bestand → {fmt}')
        self.b_c2.configure(text=f'Alle bestanden → {fmt}')
        self.b_c3.configure(text=f'Samenvoegen tot {fmt}')

    # ── theme (state blijft behouden) ─────────────────────────────────────────
    def _theme(self):
        self._keep_ui = {'out': self.v_out.get(), 'br': self.v_br.get(),
                         'fmt': self.v_fmt.get(), 'vol': self.v_vol.get(),
                         'minsil': self.v_minsil.get(), 'sens': self.v_sens.get(),
                         'opt': self.v_opt.get(), 'csv': self.v_csv.get()}
        cs, ce = self.v_cs.get(), self.v_ce.get()
        v0, v1 = self.wv.v0, self.wv.v1
        job = self._job
        self._tn = 'light' if self._tn == 'dark' else 'dark'
        self.T = THEMES[self._tn]; self._styles()
        for w in self.winfo_children():
            w.destroy()
        self.configure(bg=self.T['BG']); self._ui()
        self._register_dnd()
        self.v_cs.set(cs); self.v_ce.set(ce)
        self._rlb()
        if self.cur_file():
            self.lb.selection_set(self.sel_idx)
            self._info()
        self.update_idletasks()
        self.wv.v0, self.wv.v1 = v0, v1
        self.wv.draw(); self.mm.draw_full()
        if job:
            self._jobbox.pack(side='right', padx=6)
        if self._pl.playing():
            self._tick()

    # ── bestanden ─────────────────────────────────────────────────────────────
    def _add(self):
        ps = filedialog.askopenfilenames(
            title='Audiobestanden toevoegen',
            filetypes=[('Audio', ' '.join(f'*{e}' for e in SUPPORTED)), ('Alle bestanden', '*.*')])
        self._add_paths(list(ps))

    def _add_paths(self, paths, after_idx=None):
        added = 0
        for p in paths:
            p = os.path.normpath(p.strip()) if p and p.strip() else ''
            if not p or os.path.splitext(p)[1].lower() not in SUPPORTED or not os.path.isfile(p):
                continue
            if any(os.path.normcase(f['path']) == os.path.normcase(p) for f in self.files):
                continue
            f = {'path': p, 'name': os.path.basename(p), 'dur': None, 'codec': '', 'sr': 0, 'ch': 0}
            if after_idx is not None:
                after_idx += 1
                self.files.insert(after_idx, f)
                if self.sel_idx is not None and after_idx <= self.sel_idx:
                    self.sel_idx += 1
            else:
                self.files.append(f)
            self._probe_q.put(f)
            added += 1
        self._rlb()
        if self.sel_idx is not None:
            self.lb.selection_set(self.sel_idx)
        if added:
            self._st(f'{added} bestand(en) toegevoegd.')

    def _probe_worker(self):
        while True:
            f = self._probe_q.get()
            info = probe(f['path'])
            def done(f=f, info=info):
                f.update(info)
                self._rlb()
                if self.sel_idx is not None and self.sel_idx < len(self.files):
                    self.lb.selection_set(self.sel_idx)
                if self.cur_file() is f and self.wave is None:
                    self._start_load(f)
            self._post(done)

    def _rlb(self):
        self.lb.delete(0, tk.END)
        for f in self.files:
            d = '…' if f['dur'] is None else fmt_t(f['dur'], False)
            self.lb.insert(tk.END, f"  {f['name']}  [{d}]")

    def _confirm_discard(self):
        if not self.dirty():
            return True
        f = self.cur_file()
        return messagebox.askyesno(
            'Niet opgeslagen',
            f"Er zijn niet-opgeslagen wijzigingen in\n{f['name'] if f else ''}.\n\n"
            'Wijzigingen weggooien?', icon='warning')

    def _sel(self, _=None):
        s = self.lb.curselection()
        if not s:
            return
        i = s[0]
        if i == self.sel_idx and self.wave is not None:
            return
        if not self._confirm_discard():
            self.lb.selection_clear(0, tk.END)
            if self.sel_idx is not None:
                self.lb.selection_set(self.sel_idx)
            return
        self._stop()
        self.sel_idx = i
        self._unload()
        f = self.files[i]
        self._info()
        if f['dur'] is None:
            self._st(f"Duur bepalen: {f['name']} …")
            self.wv.draw()
        else:
            self._start_load(f)

    def _unload(self):
        self._wave_cancel.set()
        self._wave_token += 1
        self.wave = None; self.view = None; self.detail = None
        self.sel = None; self.marker = None
        self.keep = []; self._saved_keep = []; self._undo = []; self.cuts = []
        self.sil = []; self._scan = None
        self.ver += 1
        self._src_dur = 0.0; self._dur = 0.0
        self.wv.clear(); self.mm.draw_full(); self.sel_changed(); self._edit_ui(); self._title()

    def _start_load(self, f):
        self._wave_cancel.set()
        self._wave_token += 1
        tok = self._wave_token
        cancel = threading.Event(); self._wave_cancel = cancel
        self._src_dur = f['dur'] or 0.0
        self.keep = [[0.0, self._src_dur]]; self._saved_keep = [list(x) for x in self.keep]
        self._undo = []
        self.wave = Wave(self._src_dur); self.detail = None
        self.sel = None; self.marker = 0.0
        self._edits_changed(redraw=False)
        self.wv.reset_view(); self.mm.draw_full(); self.sel_changed()
        self._st(f"Audiogolf laden: {f['name']} …")
        wave = self.wave
        state = {'pending': False}

        def upd():
            if state['pending']:
                return
            state['pending'] = True
            self._post(lambda: (state.__setitem__('pending', False), self._wave_update(tok, f, wave)))
        threading.Thread(target=load_wave, args=(f['path'], f['codec'], wave, cancel, upd),
                         daemon=True).start()

    def _wave_update(self, tok, f, wave):
        if tok != self._wave_token or wave is not self.wave:
            return
        if wave.done:
            real = wave.seconds()
            if abs(real - self._src_dur) > 1.0 and not self._undo:   # ffprobe-schatting corrigeren
                full = self.wv.v1 >= self._dur - 1e-6 and self.wv.v0 <= 0
                self._src_dur = real; f['dur'] = real
                self.keep = [[0.0, real]]; self._saved_keep = [[0.0, real]]
                self._edits_changed(redraw=False)
                self._rlb(); self.lb.selection_set(self.sel_idx)
                if full:
                    self.wv.v0, self.wv.v1 = 0.0, real
            self.view = EditView(wave, self.keep, self._src_dur)
            self._st(f"Klaar.  {f['name']}  ({fmt_t(self._src_dur, False)})  —  "
                     'sleep in de golf om te selecteren, Delete = verwijderen.')
        elif wave.error:
            self._st('⚠  Audiogolf laden mislukt.')
        else:
            self._st(f"Audiogolf laden: {f['name']} … {wave.progress * 100:.0f}%")
        self.wv.draw(); self.mm.draw_full()

    def _info(self):
        f = self.cur_file()
        self.v_name.set(f['name'] if f else '—')
        if not f:
            self.v_dur.set('—')
        elif self.keep and self._dur < self._src_dur - EPS:
            self.v_dur.set(f'{fmt_t(self._dur, False)}   (was {fmt_t(self._src_dur, False)})')
        else:
            self.v_dur.set(fmt_t(self._dur or f['dur'] or 0, False))

    def _rm(self):
        if self.cur_file() is None or not self._confirm_discard():
            return
        self._stop()
        self.files.pop(self.sel_idx); self.sel_idx = None
        self._unload(); self._rlb(); self._info()

    def _clear(self):
        if not self.files:
            return
        if not messagebox.askyesno('Leegmaken', 'Alle bestanden uit de werklijst halen?\n'
                                   '(Bestanden op schijf blijven staan.)'):
            return
        if not self._confirm_discard():
            return
        self._stop()
        self.files.clear(); self.sel_idx = None
        self._unload(); self._rlb(); self._info()

    def _move_file(self, d):
        i = self.sel_idx
        if i is None or not (0 <= i + d < len(self.files)):
            return
        self.files[i], self.files[i + d] = self.files[i + d], self.files[i]
        self.sel_idx = i + d; self._rlb(); self.lb.selection_set(self.sel_idx)

    def _up(self): self._move_file(-1)
    def _dn(self): self._move_file(1)

    # ── detail-niveau bij diep inzoomen ───────────────────────────────────────
    def view_changed(self):
        self.mm.draw_vp()

    def _schedule_detail(self):
        if self._detail_after:
            self.after_cancel(self._detail_after)
        self._detail_after = self.after(200, self._request_detail)

    def _request_detail(self):
        self._detail_after = None
        f = self.cur_file(); wv = self.wv
        if not f or self.wave is None or self._detail_busy or not self.keep:
            return
        v0, v1 = wv.v0, wv.v1; span = v1 - v0; W = wv._W()
        if span <= 0 or span * PEAK_RATE >= W * 0.7:
            return
        d = self.detail
        need_sr = W / span * 2
        if (d and d.path == f['path'] and d.ver == self.ver and d.t0 <= v0
                and d.t1 >= min(v1, self._dur - .05) and d.sr >= need_sr):
            return
        # alleen als het zichtbare deel binnen één overgebleven stuk valt
        i0, c = keep_find(self.keep, v0)
        i1, _ = keep_find(self.keep, max(v0, v1 - 1e-6))
        if i0 is None or i0 != i1:
            return
        s, e = self.keep[i0]
        e0 = max(c, v0 - span); e1 = min(c + (e - s), v1 + span)
        src0 = s + (e0 - c)
        sr = int(min(48000, max(4000, W / span * 4)))
        self._detail_token += 1; tok = self._detail_token
        self._detail_busy = True
        ver = self.ver

        def work():
            try:
                data = load_detail(f['path'], f['codec'], src0, e1 - e0, sr)
            except Exception:
                data = None
            def done():
                self._detail_busy = False
                if (tok == self._detail_token and data is not None
                        and self.cur_file() is f and ver == self.ver):
                    self.detail = Detail(f['path'], e0, sr, data, ver)
                    self.wv.draw()
                else:
                    self._schedule_detail()
            self._post(done)
        threading.Thread(target=work, daemon=True).start()

    def _zoom_sel(self):
        if self.sel:
            self.wv.goto(*self.sel)

    # ── selectie ──────────────────────────────────────────────────────────────
    def click_at(self, t):
        self.marker = t
        if self.sel:
            self.sel = None
            self.sel_changed()
        self.wv.draw()
        if self._pl.playing():
            self._play_from(t)

    def sel_changed(self):
        if self.sel:
            s, e = self.sel
            self.v_selinfo.set(f'{fmt_t(s)} – {fmt_t(e)}  ({fmt_t(e - s)})')
            self.v_cs.set(fmt_t(s)); self.v_ce.set(fmt_t(e))
        else:
            self.v_selinfo.set('—')
            self.v_cs.set(''); self.v_ce.set('')
        try:
            self.b_selsave.configure(state='normal' if self.sel else 'disabled')
        except (AttributeError, tk.TclError):
            pass
        self.mm.draw_full()

    def _sel_clear(self):
        if self.sel:
            self.sel = None; self.wv.draw(); self.sel_changed()

    def _sel_apply(self):
        if not self.cur_file() or self._dur <= 0:
            return
        try:
            s = parse_t(self.v_cs.get()); e = parse_t(self.v_ce.get())
        except ValueError as ex:
            messagebox.showerror('Tijdfout', str(ex)); return
        s, e = sorted((max(0.0, min(s, self._dur)), max(0.0, min(e, self._dur))))
        if e - s < 0.01:
            messagebox.showerror('Tijdfout', 'Eindtijd moet na de starttijd liggen.'); return
        self.sel = [s, e]
        if e < self.wv.v0 or s > self.wv.v1 or (e - s) > (self.wv.v1 - self.wv.v0):
            self.wv.goto(s, e)
        else:
            self.wv.draw()
        self.sel_changed()

    # ── knippen / ongedaan maken ──────────────────────────────────────────────
    def _edits_changed(self, redraw=True):
        self._dur = keep_total(self.keep)
        self.cuts = keep_cuts(self.keep, self._src_dur)
        self.ver += 1
        self.sil = []; self._scan = None           # gevonden stiltes gelden niet meer
        self.detail = None; self._detail_token += 1
        if self.wave is not None and self.wave.done:
            self.view = EditView(self.wave, self.keep, self._src_dur)
        elif self.wave is not None:
            self.view = EditView(self.wave, [[0.0, self._src_dur]], self._src_dur)
        removed = self._src_dur - self._dur
        n = len(self._undo)
        self.v_editinfo.set(f'{fmt_t(removed)}  ({n} keer geknipt)' if self.dirty() and n
                            else ('—' if not self.dirty() else 'gewijzigd'))
        self._info(); self._edit_ui(); self._title()
        if redraw:
            sp = self.wv.v1 - self.wv.v0
            self.wv.set_view(self.wv.v0, sp)
            self.mm.draw_full()

    def _edit_ui(self):
        try:
            self.b_undo.configure(state='normal' if self._undo else 'disabled')
            n = len(self.sil)
            self.b_sildel.configure(state='normal' if n else 'disabled',
                                    text=f'✂  Verwijder gevonden stiltes ({n})' if n
                                    else '✂  Verwijder gevonden stiltes')
            if n:
                tot = sum(b - a for a, b in self.sil)
                self.v_silinfo.set(f'{n} stiltes · samen {fmt_t(tot, False)} '
                                   f'({tot / max(self._dur, 1e-9) * 100:.0f}%)')
            elif self._scan is not None and self._scan[0] == self.ver:
                self.v_silinfo.set('Geen stiltes gevonden met deze instellingen.')
            else:
                self.v_silinfo.set('')
        except (AttributeError, tk.TclError):
            pass

    def _delete_sel(self):
        f = self.cur_file()
        if not f or self._dur <= 0:
            return
        if not self.sel:
            self._st('Sleep eerst in de audiogolf om een stuk te selecteren.')
            return
        if self.wave is None or not self.wave.done:
            self._st('Even wachten tot de audiogolf helemaal geladen is …')
            return
        if self._job:
            self._st('Wacht tot de lopende bewerking klaar is.')
            return
        a, b = self.sel
        if b - a < 0.01:
            return
        if a <= EPS and b >= self._dur - EPS:
            messagebox.showinfo('Verwijderen', 'Je kunt niet de hele opname verwijderen.')
            return
        was_playing = self._pl.playing()
        self._stop()
        self._undo.append([list(x) for x in self.keep])
        self.keep = keep_cut(self.keep, a, b)
        self.sel = None
        self.marker = min(a, self._dur)
        self._edits_changed()
        self.marker = min(a, self._dur)
        self.sel_changed(); self.wv.draw()
        self._st(f'✂  {fmt_t(b - a)} verwijderd (vanaf {fmt_t(a)}).  '
                 'Nog niet opgeslagen — Ctrl+Z = terug, Ctrl+S = opslaan.')
        if was_playing:
            self._play_from(max(0.0, a - 2.0))       # even terug om de overgang te horen

    def _undo_last(self):
        if not self._undo or self._job:
            return
        self._stop()
        self.keep = self._undo.pop()
        self.sel = None
        self._edits_changed()
        self.sel_changed(); self.wv.draw()
        self._st('↶  Laatste verwijdering ongedaan gemaakt.')

    # ── stiltes ───────────────────────────────────────────────────────────────
    def _min_sil(self):
        try:
            return float(self.v_minsil.get().split()[0])
        except (ValueError, IndexError):
            return 3.0

    def _sil_scan(self):
        f = self.cur_file()
        if not f or not self.keep:
            messagebox.showinfo('Stiltes zoeken', 'Selecteer eerst een bestand.'); return
        if self._job:
            messagebox.showinfo('Bezig', 'Er loopt al een bewerking.'); return
        if self.wave is None or not self.wave.done:
            self._st('Even wachten tot de audiogolf helemaal geladen is …'); return
        self._stop()
        kind = self._det_kind
        path, codec = f['path'], f['codec']
        segs = [list(x) for x in self.keep]
        ver = self.ver
        total = max(1, sum(int(round((e - s) * VAD_SR)) for s, e in segs) * 2)
        t_start = time.monotonic()

        def work(pr, c):
            scan = SpeechScan(kind)
            done = [0]

            def on_bytes(n):
                done[0] += n
                pr(min(1.0, done[0] / total))
            ok = feed_segments(path, codec, segs, VAD_SR, 1, scan, c, on_bytes,
                               af=VAD_AF if kind == 'vad' else None)
            if not ok or c.is_set():
                raise Cancelled()
            return scan.finish()

        def ok(vals):
            if self.cur_file() is not f or self.ver != ver:
                self._st('Bestand is intussen gewijzigd — zoek opnieuw.'); return
            v = self.view
            if v is not None and v.mn is not None:
                mn, mx = v.mn, v.mx
            else:
                with self.wave.lock:
                    mn, mx = self.wave.mn[:self.wave.n].copy(), self.wave.mx[:self.wave.n].copy()
            self._scan = (ver, kind, vals, env_levels(mn, mx, len(vals)))
            self._sil_recalc()
            secs = time.monotonic() - t_start
            n = len(self.sil)
            self._st(f'🔍  {n} stiltes gevonden in {secs:.0f} s'
                     + ('  —  controleer de grijze stukken en klik "Verwijder gevonden stiltes".'
                        if n else '.'))
        self._run_job('Stiltes zoeken', work, ok)

    def _sil_recalc(self):
        """Opnieuw bepalen bij andere 'min. stilte'/'gevoeligheid' — zonder opnieuw te scannen."""
        if not hasattr(self, 'v_minsil'):
            return
        sc = self._scan
        if sc is None or sc[0] != self.ver:
            return
        self.sil = find_silences(sc[2], sc[1], self.v_sens.get(), self._min_sil(), self._dur,
                                 lev=sc[3])
        self._edit_ui(); self.wv.draw(); self.mm.draw_full()

    def _sil_skip(self, idxs):
        for i in sorted(idxs, reverse=True):
            if i < len(self.sil):
                self.sil.pop(i)
        self._edit_ui(); self.wv.draw(); self.mm.draw_full()

    def _sil_clear(self):
        self.sil = []; self._scan = None
        self._edit_ui(); self.wv.draw(); self.mm.draw_full()

    def _sil_delete(self):
        if not self.sil or self._job:
            return
        n = len(self.sil); tot = sum(b - a for a, b in self.sil)
        self._stop()
        self._undo.append([list(x) for x in self.keep])
        keep = self.keep
        for a, b in sorted(self.sil, reverse=True):      # achteraan beginnen: tijden blijven kloppen
            keep = keep_cut(keep, a, b)
        self.keep = keep
        self.sel = None
        self._edits_changed()
        self.sel_changed(); self.wv.draw()
        self._st(f'✂  {n} stiltes verwijderd, samen {fmt_t(tot, False)}.  '
                 'Nog niet opgeslagen — Ctrl+Z = terug, Ctrl+S = opslaan.')

    # ── opslaan ───────────────────────────────────────────────────────────────
    def _save(self, sel_only=False):
        f = self.cur_file()
        if not f or not self.keep:
            messagebox.showinfo('Opslaan', 'Selecteer eerst een bestand.'); return
        if self._job:
            messagebox.showinfo('Bezig', 'Er loopt al een bewerking.'); return
        if sel_only and not self.sel:
            messagebox.showinfo('Selectie opslaan',
                                'Sleep eerst in de audiogolf om een stuk te selecteren.'); return
        src_dir, name = os.path.split(f['path'])
        ext = os.path.splitext(name)[1].lower()
        if sel_only:
            a, b = self.sel
            name = f'{os.path.splitext(name)[0]}_{fn_t(a)}_{fn_t(b)}{os.path.splitext(name)[1]}'
        types = [(f'Zelfde formaat ({ext})', f'*{ext}')]
        for lbl, x in (('MP3', '.mp3'), ('WAV', '.wav'), ('FLAC', '.flac')):
            if x != ext:
                types.append((lbl, f'*{x}'))
        types.append(('Alle bestanden', '*.*'))
        out = filedialog.asksaveasfilename(
            title=('Selectie opslaan' if sel_only else 'Bewerkte audio opslaan'),
            initialdir=src_dir, initialfile=name,
            defaultextension=ext, filetypes=types)
        if not out:
            return
        out = os.path.normpath(out)
        oext = os.path.splitext(out)[1].lower()
        enc = enc_args(oext, f['codec'], self.v_br.get())
        if enc is None:
            messagebox.showerror('Opslaan', f'Onbekend uitvoerformaat: {oext or "(geen extensie)"}\n'
                                 'Kies bijv. .mp3, .wav, .flac, .m4a, .ogg of .opus.')
            return
        same = os.path.normcase(os.path.abspath(out)) == os.path.normcase(os.path.abspath(f['path']))
        self._stop()
        sr = f.get('sr') or 44100
        ch = f.get('ch') or 2
        if oext in ('.mp3', '.aac', '.m4a', '.mp4', '.wma'):
            ch = min(ch, 2)
        mode = self.v_opt.get()
        opt_af = OPT_MODES.get(mode)
        opt = opt_af is not None
        if opt:
            if oext == '.mp3':                       # MP3 op 16 kHz kan max. 160k
                enc = ['-c:a', 'libmp3lame', '-b:a', '64k']
            enc = ['-af', opt_af, '-ac', '1', '-ar', str(VAD_SR), *enc]
        want_csv = self.v_csv.get()
        segs = (keep_src(self.keep, *self.sel) if sel_only
                else [list(x) for x in self.keep])
        if not segs:
            messagebox.showerror('Opslaan', 'De selectie is leeg.'); return
        path, codec = f['path'], f['codec']
        saved_keep = [list(x) for x in self.keep]

        def work(pr, c):
            res = save_edit(path, codec, segs, sr, ch, enc, out, pr, c)
            if want_csv:
                write_timemap(out, segs)
            return res

        def ok(_):
            if same:
                # origineel overschreven → vers inlezen (cache-sleutel verandert vanzelf)
                if self.cur_file() is f:
                    self._unload()
                    f['dur'] = None
                    self._rlb(); self.lb.selection_set(self.sel_idx)
                    self.wv.draw()
                else:
                    f['dur'] = None; self._rlb()
                self._probe_q.put(f)
                self._st(f'✓  Opgeslagen (overschreven): {os.path.basename(out)}'
                         + (f'  (geoptimaliseerd: {mode.split(" (")[0].lower()})' if opt else ''))
            else:
                if not sel_only and self.cur_file() is f and self.keep == saved_keep:
                    self._saved_keep = [list(x) for x in saved_keep]
                    self._edits_changed(redraw=False)
                idx = next((i for i, x in enumerate(self.files) if x is f), None)
                self._add_paths([out], after_idx=idx)
                self._st(f'✓  Opgeslagen: {out}'
                         + (f'  (geoptimaliseerd: {mode.split(" (")[0].lower()})' if opt else ''))
        self._run_job('Selectie opslaan' if sel_only else 'Opslaan', work, ok)

    # ── afspelen ──────────────────────────────────────────────────────────────
    def _play_from(self, off, end=None):
        f = self.cur_file() or self._gf()
        if not f or not self.keep:
            return
        if not FFPLAY:
            messagebox.showwarning('Afspelen', 'ffplay(.exe) niet gevonden naast AudioForge.')
            return
        end = self._dur if end is None else min(end, self._dur)
        off = max(0.0, min(off, max(0.0, end - 0.05)))
        segs = keep_src(self.keep, off, end)
        self._play_end = end
        af = OPT_MODES.get(self.v_opt.get())
        if self._pl.play(f['path'], f['codec'], segs, off, end, self.v_vol.get(), af):
            self._st(f"▶  {f['name']}  vanaf {fmt_t(off)}")
            self._tick()

    def _play(self):
        self._play_from(self.marker or 0.0)

    def _play_sel(self):
        if self.sel:
            self._play_from(self.sel[0], self.sel[1])
        else:
            self._play()

    def _vol_changed(self):
        if self._vol_after:
            self.after_cancel(self._vol_after)
        def apply():
            self._vol_after = None
            if self._pl.playing():
                self._play_from(self._pl.pos() or 0.0, self._play_end)
        self._vol_after = self.after(400, apply)

    def _tick(self):
        if self._poll:
            self.after_cancel(self._poll)
        self._poll = None
        self.__tick()

    def __tick(self):
        if not self._pl.playing():
            self._poll = None
            self.wv.set_cur(None)
            self._pb_canvas.coords(self._pb_bar, 0, 0, 0, 8)
            self.v_playtime.set('')
            return
        pos = self._pl.pos(); dur = self._dur
        if pos is not None and dur:
            self.wv.set_cur(pos)
            w = self._pb_canvas.winfo_width()
            if w > 1:
                self._pb_canvas.coords(self._pb_bar, 0, 0, int(w * min(1.0, pos / dur)), 8)
            self.v_playtime.set(f'{fmt_t(min(pos, dur))} / {fmt_t(dur, False)}')
        self._poll = self.after(100, self.__tick)

    def _stop(self):
        self._pl.stop()
        if self._poll:
            self.after_cancel(self._poll); self._poll = None
        self.wv.set_cur(None)
        self._pb_canvas.coords(self._pb_bar, 0, 0, 0, 8)
        self.v_playtime.set('')

    # ── achtergrond-bewerkingen met voortgang ─────────────────────────────────
    def _run_job(self, title, worker, on_ok=None):
        if self._job:
            messagebox.showinfo('Bezig', 'Er loopt al een bewerking. Wacht of annuleer die eerst.')
            return
        cancel = threading.Event(); self._job = cancel
        self.v_jobtxt.set(title); self._jobpb['value'] = 0
        self._jobbox.pack(side='right', padx=6)
        self._st(f'{title} …')
        self._prog_last = 0.0

        def prog(p):
            now = time.monotonic()
            if now - self._prog_last > 0.25 or p >= 1:
                self._prog_last = now
                self._post(lambda p=p: self._job_prog(title, p))

        def th():
            try:
                res = worker(prog, cancel)
                self._post(lambda: (self._job_end(), on_ok and on_ok(res)))
            except Cancelled:
                self._post(lambda: (self._job_end(), self._st('Geannuleerd.')))
            except Exception as ex:
                msg = str(ex)
                self._post(lambda: (self._job_end(), self._err(msg)))
        threading.Thread(target=th, daemon=True).start()

    def _job_prog(self, title, p):
        if self._job:
            self._jobpb['value'] = int(p * 1000)
            self.v_jobtxt.set(f'{title}  {p * 100:.0f}%')

    def _job_end(self):
        self._job = None
        self._jobbox.pack_forget()

    def _job_cancel(self):
        if self._job:
            self._job.set()
            self.v_jobtxt.set('Annuleren …')

    # ── converteren (hele bestanden, origineel blijft staan) ──────────────────
    def _conv_fmt(self):
        """→ (extensie, encoder-args) voor de keuze MP3/WAV."""
        if self.v_fmt.get() == 'WAV':
            return '.wav', ['-vn', '-map', '0:a:0', '-c:a', 'pcm_s16le']
        return '.mp3', ['-vn', '-map', '0:a:0', '-c:a', 'libmp3lame', '-b:a', self.v_br.get()]

    def _conv1(self):
        f = self._gf()
        if not f:
            return
        od = self._od()
        if not od:
            return
        ext, enc = self._conv_fmt()
        out = unique_path(os.path.join(od, os.path.splitext(f['name'])[0] + ext))
        args = [*dec_args(f['codec']), '-i', f['path'], *enc]
        total = f['dur'] or None
        self._run_job('Converteren',
                      lambda pr, c: ff_to(out, args, total=total, progress=pr, cancel=c),
                      lambda _: self._st(f'✓  {os.path.basename(out)}'))

    def _convall(self):
        if not self.files:
            messagebox.showinfo('Leeg', 'Geen bestanden.'); return
        od = self._od()
        if not od:
            return
        files = list(self.files); ext, enc = self._conv_fmt()
        total = sum(f['dur'] or 0 for f in files) or None

        def work(pr, c):
            errs, done = [], 0.0
            for f in files:
                out = unique_path(os.path.join(od, os.path.splitext(f['name'])[0] + ext))
                d = f['dur'] or 0
                try:
                    ff_to(out, [*dec_args(f['codec']), '-i', f['path'], *enc], total=d or None,
                          progress=(lambda p, b=done, d=d: pr((b + p * d) / total)) if total else None,
                          cancel=c)
                except Cancelled:
                    raise
                except Exception:
                    errs.append(f['name'])
                done += d
            return errs

        def ok(errs):
            n = len(files)
            msg = f'✓  {n - len(errs)}/{n} geconverteerd.' + (f'\nFouten: {", ".join(errs)}' if errs else '')
            self._st(msg.splitlines()[0]); messagebox.showinfo('Batch klaar', msg)
        self._run_job(f'Alles → {ext[1:].upper()}', work, ok)

    def _merge(self):
        if len(self.files) < 2:
            messagebox.showinfo('Te weinig', 'Minimaal 2 bestanden.'); return
        if any(f['dur'] is None for f in self.files):
            messagebox.showinfo('Even wachten', 'Duur van alle bestanden wordt nog bepaald.'); return
        ext, enc = self._conv_fmt()
        out = filedialog.asksaveasfilename(defaultextension=ext,
                                           filetypes=[(ext[1:].upper(), f'*{ext}')])
        if not out:
            return
        files = list(self.files)
        args, fc = [], ''
        for i, f in enumerate(files):
            args += [*dec_args(f['codec']), '-i', f['path']]
            fc += f'[{i}:a:0]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}];'
        fc += ''.join(f'[a{i}]' for i in range(len(files))) + f'concat=n={len(files)}:v=0:a=1[out]'
        args += ['-filter_complex', fc, '-map', '[out]', *enc[3:]]     # zonder -vn/-map 0:a:0
        total = sum(f['dur'] for f in files) or None
        self._run_job('Samenvoegen',
                      lambda pr, c: ff_to(out, args, total=total, progress=pr, cancel=c),
                      lambda _: self._st(f'✓  {os.path.basename(out)}'))

    # ── utils ─────────────────────────────────────────────────────────────────
    def _pick_out(self):
        d = filedialog.askdirectory()
        if d:
            self.v_out.set(d)

    def _od(self):
        d = self.v_out.get().strip()
        if not d:
            d = filedialog.askdirectory(title='Kies uitvoermap')
            if not d:
                self._st('Geen uitvoermap gekozen.')
                return None
            self.v_out.set(d)
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as ex:
            messagebox.showerror('Uitvoermap', f'Kan map niet maken:\n{ex}')
            return None
        return d

    def _gf(self):
        f = self.cur_file()
        if f is None:
            messagebox.showinfo('Geen selectie', 'Selecteer eerst een bestand.')
            return None
        if f['dur'] is None:
            messagebox.showinfo('Even wachten', 'De duur van dit bestand wordt nog bepaald.')
            return None
        return f

    def _st(self, m):   self.v_status.set(m)
    def _err(self, d):  self._st('⚠  Fout.'); messagebox.showerror('Fout', d[-800:])

    def _close(self):
        if self._job and not messagebox.askyesno('Bezig', 'Er loopt nog een bewerking. Toch afsluiten?'):
            return
        if not self._confirm_discard():
            return
        self._wave_cancel.set()
        if self._job:
            self._job.set()
        self._pl.stop()
        self.destroy()


if __name__ == '__main__':
    app = App()
    app.mainloop()
