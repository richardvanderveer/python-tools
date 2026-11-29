"""
AudioForge – Audio Converter & Editor
Windows 11 – Python 3.14 compatible
Drag-drop via tkinterdnd2
Geschikt voor opnames van meerdere uren tot dagen.
"""
# ── Watermerk ────────────────────────────────────────────────
__author__    = "Richard van der Veer"
__version__   = "2.2.0"
__build__     = "2026-11-29"
__copyright__ = "© 2026 Richard van der Veer — github.com/richardvanderveer"
__watermark__ = "RVDV-AUDIOFORGE-2026-PYTHON-TOOLS"

import os, sys, re, json, math, time, queue, shutil, hashlib, tempfile
import threading, subprocess
from datetime import datetime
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

IS_WIN = sys.platform == 'win32'
NOWIN  = 0x08000000 if IS_WIN else 0          # geen CMD-venster

# ── instellingen ──────────────────────────────────────────────────────────────
SUPPORTED   = ('.ogg', '.opus', '.mp3', '.wav', '.m4a', '.flac', '.aac', '.mp4', '.wma')
BITRATES    = ['64k', '96k', '128k', '192k', '256k', '320k']
PEAK_RATE   = 20        # min/max-paren per seconde (basisniveau waveform, 50 ms)
DECODE_SR   = 8000      # samplerate voor basis-waveform
MIN_SPAN    = 1.0       # kleinste zichtbare tijdspanne in seconden
SIDECAR_EXT = '.audioforge.json'
ACTION_TXT  = {'save': 'opgeslagen', 'remove': 'verwijderd', 'keep': 'behouden'}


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
    """Map in %LOCALAPPDATA%\\AudioForge\\<sub> (cache, reserve-markeringen)."""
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
    """Duur en codec van de eerste audiostream via ffprobe."""
    info = {'dur': 0.0, 'codec': ''}
    try:
        r = subprocess.run(
            [FFPROBE, '-v', 'error', '-select_streams', 'a:0',
             '-show_entries', 'format=duration:stream=codec_name,duration',
             '-of', 'json', path],
            capture_output=True, text=True, timeout=120, creationflags=NOWIN)
        j = json.loads(r.stdout or '{}')
        st = (j.get('streams') or [{}])[0]
        info['codec'] = st.get('codec_name', '') or ''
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
            raise RuntimeError(f'Leeg resultaat: {os.path.basename(out)}\n'
                               '(ligt het tijdblok binnen de duur van het bestand?)')
    except BaseException:
        try:
            if os.path.isfile(out):
                os.unlink(out)
        except OSError:
            pass
        raise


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
    """Tijd voor in bestandsnamen: 1d03-15-00 / 03-15-00."""
    return fmt_t(s, False).replace(' ', '').replace(':', '-')


def unique_path(p):
    if not os.path.exists(p):
        return p
    b, e = os.path.splitext(p)
    i = 2
    while os.path.exists(f'{b}_{i}{e}'):
        i += 1
    return f'{b}_{i}{e}'


def merge_blocks(blocks, min_len=0.05):
    out = []
    for s, e in sorted((min(a, b), max(a, b)) for a, b in blocks):
        if e - s < min_len:
            continue
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def complement(blocks, dur):
    segs, t = [], 0.0
    for s, e in blocks:
        if s - t > 0.05:
            segs.append([t, s])
        t = max(t, e)
    if dur - t > 0.05:
        segs.append([t, dur])
    return segs


# ── markeringen (sidecar naast bestand) ───────────────────────────────────────
def _fallback_sidecar(path):
    h = hashlib.sha1(os.path.abspath(path).lower().encode('utf-8')).hexdigest()[:20]
    return os.path.join(data_dir('markeringen'), h + '.json')


def load_marks(path):
    """→ (marks, melding). Markeringen van een ander bestand (andere grootte) negeren."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], ''
    for sc in (path + SIDECAR_EXT, _fallback_sidecar(path)):
        if not os.path.isfile(sc):
            continue
        try:
            with open(sc, encoding='utf-8') as fh:
                j = json.load(fh)
        except Exception:
            return [], '⚠  Markeringsbestand onleesbaar, genegeerd.'
        if j.get('size') not in (None, size):
            return [], '⚠  Markeringen horen bij een andere versie van dit bestand, genegeerd.'
        marks = []
        for m in j.get('processed', []):
            try:
                marks.append({'start': float(m['start']), 'end': float(m['end']),
                              'action': m.get('action', 'save'),
                              'date': m.get('date', ''), 'output': m.get('output', '')})
            except (KeyError, ValueError, TypeError):
                pass
        return marks, ''
    return [], ''


def save_marks(path, marks, dur):
    """Schrijf naast het bestand; lukt dat niet → AppData. Geeft locatie terug."""
    j = {'app': 'AudioForge', 'version': __version__,
         'file': os.path.basename(path), 'size': os.path.getsize(path),
         'duration': round(dur, 3), 'updated': datetime.now().isoformat(timespec='seconds'),
         'processed': [{**m, 'start': round(m['start'], 3), 'end': round(m['end'], 3)}
                       for m in sorted(marks, key=lambda m: m['start'])]}
    for sc in (path + SIDECAR_EXT, _fallback_sidecar(path)):
        try:
            tmp = sc + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(j, fh, indent=1, ensure_ascii=False)
            os.replace(tmp, sc)
            return sc
        except OSError:
            continue
    return None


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
    """Basis-envelop: min/max per 1/PEAK_RATE s. Groeit tijdens het laden."""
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


class Detail:
    """Fijne samples voor diep inzoomen (alleen het zichtbare stuk)."""
    def __init__(self, path, t0, sr, data):
        self.path, self.t0, self.sr, self.data = path, t0, sr, data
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


def load_detail(path, codec, t0, span, sr):
    r = subprocess.run(
        [FFMPEG, '-v', 'error', '-nostdin', *dec_args(codec),
         '-ss', f'{t0:.3f}', '-t', f'{span:.3f}', '-i', path,
         '-vn', '-map', '0:a:0', '-ac', '1', '-ar', str(sr), '-f', 'f32le', 'pipe:1'],
        capture_output=True, timeout=120, creationflags=NOWIN)
    raw = r.stdout[:len(r.stdout) // 4 * 4]
    if not raw:
        return None
    return Detail(path, t0, sr, np.frombuffer(raw, np.float32).copy())


# ═════════════════════════════════════════════════════════════════════════════
# Player
# ═════════════════════════════════════════════════════════════════════════════
class Player:
    """Afspelen via ffplay (fallback: Windows standaard-mediaspeler).
    Positie via wall-clock."""
    def __init__(self):
        self._proc = None
        self._active = False
        self._offset = 0.0
        self._t0 = 0.0
        self.path = None
        self.codec = ''

    def play(self, path, offset=0.0, codec='', volume=100):
        self.stop()
        self._active = True
        self._offset = max(0.0, offset)
        self._t0 = time.time()
        self.path, self.codec = path, codec
        if FFPLAY:
            args = [FFPLAY, '-nodisp', '-autoexit', '-loglevel', 'quiet',
                    '-volume', str(int(max(0, min(100, volume))))]
            args += dec_args(codec)
            if offset > 0:
                args += ['-ss', f'{offset:.3f}']
            args.append(path)
            self._proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, creationflags=NOWIN)
        elif IS_WIN:
            self._offset = 0.0
            self._proc = subprocess.Popen(['cmd', '/c', 'start', '', '/wait', path],
                                          stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, creationflags=NOWIN)
        else:
            self._offset = 0.0
            self._proc = subprocess.Popen(['xdg-open', path])

    def stop(self):
        self._active = False
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            try:
                if IS_WIN:
                    subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)],
                                   capture_output=True, creationflags=NOWIN)
                else:
                    p.kill()
            except Exception:
                try:
                    p.terminate()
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
        return self._offset + (time.time() - self._t0)


# ── themes ────────────────────────────────────────────────────────────────────
THEMES = {
    'dark': {
        'BG': '#1e1e1e', 'SURF': '#252526', 'SURF2': '#2d2d2d', 'SURF3': '#3a3a3a',
        'FG': '#d4d4d4', 'FGD': '#858585', 'ACC': '#0078d4', 'ACCFG': '#ffffff',
        'DANGER': '#c42b1c', 'BORDER': '#454545',
        'WAVE': '#4db8ff', 'WSEL': '#ffa040', 'SELBG': '#5a4320', 'CUR': '#ffffff',
        'MARK': '#e53935', 'MARKBG': '#5c2424', 'MARKER': '#3ddc84',
        'TL': '#2d2d2d', 'BTNBG': '#3a3a3a', 'BTNFG': '#cccccc', 'BTNACT': '#505050',
    },
    'light': {
        'BG': '#f0f0f0', 'SURF': '#ffffff', 'SURF2': '#f5f5f5', 'SURF3': '#e8e8e8',
        'FG': '#1a1a1a', 'FGD': '#666666', 'ACC': '#0067c0', 'ACCFG': '#ffffff',
        'DANGER': '#c42b1c', 'BORDER': '#cccccc',
        'WAVE': '#0067c0', 'WSEL': '#e07000', 'SELBG': '#ffe1bd', 'CUR': '#000000',
        'MARK': '#d32f2f', 'MARKBG': '#f8cccc', 'MARKER': '#1b9e4b',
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
        self.bind('<Escape>',          lambda e: app._sel_clear())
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
        wave = app.wave
        key = (self.v0, self.v1, W, WH, wave.n if wave else 0,
               id(app.detail), wave.peak if wave else 0)
        if key == self._ckey:
            return self._ccoords
        res = None
        d = app.detail
        if d is not None and d.t0 <= self.v0 and d.t1 >= min(self.v1, self.dur() - 0.05):
            res = d.columns(self.v0, self.v1, W)
        if res is None and wave is not None:
            res = wave.columns(self.v0, self.v1, W)
        coords = None
        if res is not None:
            lo, hi, valid = res
            xs = np.nonzero(valid)[0]
            if len(xs) >= 2:
                sc = (WH * 0.46) / max(wave.peak, 1e-6)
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

        # verwerkte blokken (rood) en selectie (oranje) als achtergrond
        for m in app.marks:
            if m['end'] >= self.v0 and m['start'] <= self.v1:
                x0 = self.t2x(m['start'])
                self.create_rectangle(x0, 0, max(self.t2x(m['end']), x0 + 3), WH,
                                      fill=T['MARKBG'], outline='')
        for s, e in app.sel:
            if e >= self.v0 and s <= self.v1:
                self.create_rectangle(self.t2x(s), 0, self.t2x(e), WH,
                                      fill=T['SELBG'], outline='')

        coords = self._env_coords(W, WH)
        if coords:
            self.create_polygon(*coords, fill=T['WAVE'], outline=T['WAVE'])
        self.create_line(0, WH // 2, W, WH // 2, fill=T['BORDER'])

        w = app.wave
        if w.error:
            self.create_text(W // 2, 14, text=f'⚠  Audiogolf laden mislukt: {w.error[:80]}',
                             fill=T['DANGER'], font=('Segoe UI', 9, 'bold'))
        elif not w.done:
            self.create_text(W - 8, 12, anchor='e',
                             text=f'Audiogolf laden … {w.progress * 100:.0f}%',
                             fill=T['ACC'], font=('Segoe UI', 9, 'bold'))

        # selectieranden + labels
        for s, e in app.sel:
            if e < self.v0 or s > self.v1:
                continue
            xs, xe = self.t2x(s), self.t2x(e)
            for hx in (xs, xe):
                self.create_line(hx, 0, hx, WH, fill=T['WSEL'], width=2)
                self.create_oval(hx - self.HR, WH / 2 - self.HR, hx + self.HR, WH / 2 + self.HR,
                                 fill=T['ACC'], outline=T['SURF'])
            lw1 = 4 + 6 * len(fmt_t(s))
            if xe - xs > 2 * lw1 + 6:
                labels = ((xs, fmt_t(s)), (xe, fmt_t(e)))
            elif xe - xs > 40 or len(app.sel) == 1:
                labels = (((xs + xe) / 2, f'{fmt_t(s)} – {fmt_t(e)}'),)
            else:
                labels = ()
            for hx, txt in labels:
                lw = 4 + 6 * len(txt)
                lx = max(lw / 2 + 2, min(hx, W - lw / 2 - 2))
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
        # verwerkt (rood) / selectie (oranje) balkjes in tijdlijn
        for m in app.marks:
            if m['end'] >= self.v0 and m['start'] <= self.v1:
                self.create_rectangle(self.t2x(m['start']), y, max(self.t2x(m['end']),
                                      self.t2x(m['start']) + 3), y + 5, fill=T['MARK'], outline='')
        for s, e in app.sel:
            if e >= self.v0 and s <= self.v1:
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
        for i, (s, en) in enumerate(self.app.sel):
            for side, t in (('L', s), ('R', en)):
                if abs(e.x - self.t2x(t)) <= self.HR + 3:
                    self._drag = ('edge', i, side)
                    return
        ctrl = bool(e.state & 0x0004)
        self._drag = ['new', self.x2t(e.x), ctrl, None]
        self._px = e.x

    def _move(self, e):
        if not self._drag:
            return
        app = self.app
        t = self.x2t(e.x)
        if self._drag[0] == 'edge':
            _, i, side = self._drag
            if i < len(app.sel):
                s, en = app.sel[i]
                if side == 'L':
                    app.sel[i][0] = min(t, en - 0.05)
                else:
                    app.sel[i][1] = max(t, s + 0.05)
            self.config(cursor='sb_h_double_arrow')
        else:
            _, a, ctrl, idx = self._drag
            if idx is None:
                if abs(e.x - self._px) < 4:
                    return
                if not ctrl:
                    app.sel.clear()
                app.sel.append([a, a])
                idx = self._drag[3] = len(app.sel) - 1
            app.sel[idx] = [min(a, t), max(a, t)]
            self.config(cursor='crosshair')
        self.draw(); app.sel_changed(live=True)

    def _release(self, e):
        d, self._drag = self._drag, None
        self.config(cursor='')
        if not d:
            return
        if d[0] == 'new' and d[3] is None:
            self.app.set_marker(d[1])            # klik = startpositie
            return
        self.app.sel[:] = merge_blocks(self.app.sel)
        self.draw(); self.app.sel_changed()

    def _rmenu(self, e):
        if self.dur() <= 0:
            return
        t = self.x2t(e.x)
        app = self.app
        m = tk.Menu(self, tearoff=0)
        st = 'normal' if app.sel else 'disabled'
        m.add_command(label='💾  Geselecteerde opslaan', state=st,
                      command=lambda: app._frag('save'))
        m.add_command(label='✂  Geselecteerde verwijderen', state=st,
                      command=lambda: app._frag('remove'))
        m.add_command(label='✂  Niet-geselecteerde verwijderen', state=st,
                      command=lambda: app._frag('keep'))
        m.add_separator()
        m.add_command(label='▶  Afspelen vanaf hier', command=lambda: app._play_from(t))
        m.add_command(label='Splitspunt hier', command=lambda: app.v_sp.set(fmt_t(t)))
        m.add_command(label='Selectie wissen', state=st, command=app._sel_clear)
        hits = [k for k, mk in enumerate(app.marks) if mk['start'] <= t <= mk['end']]
        if hits:
            m.add_separator()
            m.add_command(label='Rode markering hier wissen',
                          command=lambda: app._mark_delete(hits))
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
        if w is None or d <= 0:
            return
        key = (W, w.n, w.peak, d)
        if key != self._ckey:
            res = w.columns(0.0, d, W)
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
        for m in app.marks:
            x0 = m['start'] / d * W; x1 = max(x0 + 3, m['end'] / d * W)
            self.create_rectangle(x0, H - 4, x1, H, fill=T['MARK'], outline='')
        for s, e in app.sel:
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

        self.title(f'AudioForge {__version__}')
        self.geometry('1400x900'); self.minsize(1150, 760)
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
        self.wave = None; self.detail = None
        self.sel = []; self.marks = []; self.marker = None
        self._dur = 0.0
        self._wave_token = 0; self._wave_cancel = threading.Event()
        self._detail_token = 0; self._detail_after = None; self._detail_busy = False
        self._job = None; self._prog_last = 0.0
        self._pl = Player(); self._poll = None; self._vol_after = None
        self._q = queue.Queue()
        self._probe_q = queue.Queue()
        self._keep = {'out': '', 'br': '192k', 'fast': True, 'vol': 100, 'sp': '00:00:00.0'}

        self._styles()
        self._ui()
        self._register_dnd()
        threading.Thread(target=self._probe_worker, daemon=True).start()
        self.protocol('WM_DELETE_WINDOW', self._close)
        self.after(40, self._pump)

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
        s.map('TCombobox', fieldbackground=[('readonly', T['SURF3'])],
              foreground=[('readonly', T['FG'])], background=[('readonly', T['SURF3'])])
        self.option_add('*TCombobox*Listbox.background', T['SURF2'])
        self.option_add('*TCombobox*Listbox.foreground', T['FG'])
        s.configure('TCheckbutton', background=T['SURF'], foreground=T['FG'])
        s.map('TCheckbutton', background=[('active', T['SURF'])])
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
            s.map(nm, background=[('active', act), ('pressed', act)],
                  foreground=[('active', fg)])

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
        ttk.Button(of, text='Verwijder', style='D.TButton', command=self._rm).pack(side='right')

    def _right(self, p):
        T = self.T
        rf = tk.Frame(p, bg=T['BG'])
        rf.pack(side='left', fill='both', expand=True, padx=10, pady=10)

        wc = tk.Frame(rf, bg=T['SURF'], highlightbackground=T['BORDER'], highlightthickness=1)
        wc.pack(fill='x', pady=(0, 6))
        self.wv = WaveCanvas(wc, self, bg=T['SURF2'], height=210)
        self.wv.pack(fill='x', padx=4, pady=(4, 2))
        self.mm = MiniMap(wc, self, self.wv, bg=T['SURF3'])
        self.mm.pack(fill='x', padx=4, pady=(0, 2))

        # Rij 1: transport + zoom + volume
        pc = tk.Frame(wc, bg=T['SURF']); pc.pack(fill='x', padx=6, pady=(4, 2))
        ttk.Button(pc, text='▶ Afspelen', style='A.TButton',
                   command=self._play).pack(side='left', padx=(0, 3))
        ttk.Button(pc, text='▶ Vanaf selectie', style='W.TButton',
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
        self.v_vol = tk.IntVar(value=self._keep['vol'])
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

        ir = tk.Frame(rf, bg=T['SURF'], highlightbackground=T['BORDER'], highlightthickness=1)
        ir.pack(fill='x', pady=(0, 6))
        self.v_name = self._cell(ir, 'Bestand', '—')
        self.v_dur  = self._cell(ir, 'Duur', '—')
        self.v_selinfo = self._cell(ir, 'Selectie', '—')
        self.v_markinfo = self._cell(ir, 'Verwerkt (rood)', '—')

        ops = tk.Frame(rf, bg=T['BG']); ops.pack(fill='both', expand=True)
        c1 = tk.Frame(ops, bg=T['BG'], width=250); c1.pack(side='left', fill='y', padx=(0, 6))
        c1.pack_propagate(False)
        c2 = tk.Frame(ops, bg=T['BG']); c2.pack(side='left', fill='both', expand=True, padx=(0, 6))
        c3 = tk.Frame(ops, bg=T['BG']); c3.pack(side='left', fill='both', expand=True)

        # ── kolom 1: converteren + uitvoermap
        self._hdr(c1, 'Converteren  (UC-11/12)')
        cv = self._card(c1)
        br = tk.Frame(cv, bg=T['SURF']); br.pack(fill='x', padx=8, pady=(6, 4))
        tk.Label(br, text='MP3-bitrate:', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_br = tk.StringVar(value=self._keep['br'])
        ttk.Combobox(br, textvariable=self.v_br, values=BITRATES, width=7,
                     state='readonly').pack(side='left', padx=6)
        bc = tk.Frame(cv, bg=T['SURF']); bc.pack(fill='x', padx=8, pady=(0, 8))
        ttk.Button(bc, text='Geselecteerde → MP3', style='W.TButton',
                   command=self._conv1).pack(fill='x', pady=2)
        ttk.Button(bc, text='Alle bestanden → MP3', style='W.TButton',
                   command=self._convall).pack(fill='x', pady=2)
        ttk.Button(bc, text='Samenvoegen tot MP3', style='W.TButton',
                   command=self._merge).pack(fill='x', pady=2)

        self._hdr(c1, 'Splitsen  (UC-13)')
        sc = self._card(c1)
        self.v_sp = self._trow(sc, 'Splitspunt:', self._keep['sp'])
        ttk.Button(sc, text='✂  Splits in 2 delen', style='W.TButton',
                   command=self._split).pack(fill='x', padx=8, pady=(4, 8))

        self._hdr(c1, 'Uitvoermap')
        oc = self._card(c1)
        oi = tk.Frame(oc, bg=T['SURF']); oi.pack(fill='x', padx=8, pady=(6, 8))
        self.v_out = tk.StringVar(value=self._keep['out'])
        ttk.Entry(oi, textvariable=self.v_out).pack(side='left', fill='x', expand=True)
        ttk.Button(oi, text='…', style='W.TButton', width=3,
                   command=self._pick_out).pack(side='left', padx=(4, 0))

        # ── kolom 2: fragmenten
        self._hdr(c2, 'Fragmenten  (UC-09/10)')
        fc = self._card(c2, expand=True)
        lbf = tk.Frame(fc, bg=T['BORDER'], bd=1); lbf.pack(fill='both', expand=True, padx=8, pady=(6, 4))
        self.lb_sel = tk.Listbox(lbf, height=5, bg=T['SURF2'], fg=T['FG'], exportselection=False,
                                 selectbackground=T['WSEL'], selectforeground='#000',
                                 activestyle='none', font=('Consolas', 9),
                                 borderwidth=0, highlightthickness=0)
        s3 = ttk.Scrollbar(lbf, orient='vertical', command=self.lb_sel.yview)
        self.lb_sel.configure(yscrollcommand=s3.set)
        s3.pack(side='right', fill='y'); self.lb_sel.pack(fill='both', expand=True)
        self.lb_sel.bind('<<ListboxSelect>>', self._blk_pick)
        self.lb_sel.bind('<Delete>', lambda e: self._blk_del())

        er = tk.Frame(fc, bg=T['SURF']); er.pack(fill='x', padx=8)
        tk.Label(er, text='Start', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_cs = tk.StringVar(value='00:00:00.0')
        ttk.Entry(er, textvariable=self.v_cs, width=15).pack(side='left', padx=(4, 8))
        tk.Label(er, text='Einde', bg=T['SURF'], fg=T['FG']).pack(side='left')
        self.v_ce = tk.StringVar(value='00:00:00.0')
        ttk.Entry(er, textvariable=self.v_ce, width=15).pack(side='left', padx=4)

        bb = tk.Frame(fc, bg=T['SURF']); bb.pack(fill='x', padx=8, pady=(4, 2))
        for txt, cmd in [('+ Blok', self._blk_add), ('Bijwerken', self._blk_upd),
                         ('Blok weg', self._blk_del), ('Wis selectie', self._sel_clear)]:
            ttk.Button(bb, text=txt, style='W.TButton', command=cmd).pack(side='left', padx=(0, 3))

        self.v_fast = tk.BooleanVar(value=self._keep['fast'])
        ttk.Checkbutton(fc, text='Snel (zelfde formaat, geen hercodering, ±0,3 s)',
                        variable=self.v_fast).pack(anchor='w', padx=8, pady=(4, 2))
        ab = tk.Frame(fc, bg=T['SURF']); ab.pack(fill='x', padx=8, pady=(2, 8))
        ttk.Button(ab, text='💾  Geselecteerde opslaan', style='A.TButton',
                   command=lambda: self._frag('save')).pack(fill='x', pady=2)
        ttk.Button(ab, text='✂  Geselecteerde verwijderen', style='W.TButton',
                   command=lambda: self._frag('remove')).pack(fill='x', pady=2)
        ttk.Button(ab, text='✂  Niet-geselecteerde verwijderen', style='W.TButton',
                   command=lambda: self._frag('keep')).pack(fill='x', pady=2)
        tk.Label(fc, text='Slepen = nieuw blok · Ctrl+slepen = blok erbij · randen verslepen\n'
                          'Muiswiel = zoom · Shift+wiel = schuiven · klik = startpunt · rechtsklik = menu',
                 bg=T['SURF'], fg=T['FGD'], justify='left',
                 font=('Segoe UI', 8)).pack(anchor='w', padx=8, pady=(0, 6))

        # ── kolom 3: verwerkt
        self._hdr(c3, 'Verwerkt  (rood)')
        vc = self._card(c3, expand=True)
        lbf2 = tk.Frame(vc, bg=T['BORDER'], bd=1); lbf2.pack(fill='both', expand=True, padx=8, pady=(6, 4))
        self.lb_mark = tk.Listbox(lbf2, height=5, bg=T['SURF2'], fg=T['FG'], exportselection=False,
                                  selectbackground=T['MARK'], selectforeground='#fff',
                                  activestyle='none', font=('Consolas', 9),
                                  borderwidth=0, highlightthickness=0)
        s4 = ttk.Scrollbar(lbf2, orient='vertical', command=self.lb_mark.yview)
        self.lb_mark.configure(yscrollcommand=s4.set)
        s4.pack(side='right', fill='y'); self.lb_mark.pack(fill='both', expand=True)
        self.lb_mark.bind('<Double-Button-1>', lambda e: self._mark_goto())
        mb = tk.Frame(vc, bg=T['SURF']); mb.pack(fill='x', padx=8, pady=(2, 2))
        ttk.Button(mb, text='Ga naar', style='W.TButton',
                   command=self._mark_goto).pack(side='left', padx=(0, 3))
        ttk.Button(mb, text='Selecteren', style='W.TButton',
                   command=self._mark_reselect).pack(side='left', padx=(0, 3))
        ttk.Button(mb, text='Wissen', style='D.TButton',
                   command=lambda: self._mark_delete(list(self.lb_mark.curselection()))
                   ).pack(side='left')
        self.v_markloc = tk.StringVar(value='')
        tk.Label(vc, textvariable=self.v_markloc, bg=T['SURF'], fg=T['FGD'], wraplength=360,
                 justify='left', font=('Segoe UI', 8)).pack(anchor='w', padx=8, pady=(0, 6))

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

    def _trow(self, p, lbl, val):
        T = self.T; r = tk.Frame(p, bg=T['SURF']); r.pack(fill='x', padx=8, pady=(6, 2))
        tk.Label(r, text=lbl, bg=T['SURF'], fg=T['FG'], width=10, anchor='w').pack(side='left')
        v = tk.StringVar(value=val)
        ttk.Entry(r, textvariable=v, width=15).pack(side='left')
        return v

    # ── theme (state blijft behouden) ─────────────────────────────────────────
    def _theme(self):
        self._keep = {'out': self.v_out.get(), 'br': self.v_br.get(),
                      'fast': self.v_fast.get(), 'vol': self.v_vol.get(), 'sp': self.v_sp.get()}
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
        f = self.cur_file()
        if f:
            self.lb.selection_set(self.sel_idx)
            self._info()
        self.update_idletasks()
        self.wv.v0, self.wv.v1 = v0, v1
        self.wv.draw(); self.mm.draw_full()
        self._refresh_lists()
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
            f = {'path': p, 'name': os.path.basename(p), 'dur': None, 'codec': ''}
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
                f['dur'] = info['dur']; f['codec'] = info['codec']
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

    def _sel(self, _=None):
        s = self.lb.curselection()
        if not s:
            return
        i = s[0]
        if i == self.sel_idx and self.wave is not None:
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
        self.wave = None; self.detail = None
        self.sel = []; self.marks = []; self.marker = None; self._dur = 0.0
        self.wv.clear(); self.mm.draw_full(); self._refresh_lists()

    def _start_load(self, f):
        self._wave_cancel.set()
        self._wave_token += 1
        tok = self._wave_token
        cancel = threading.Event(); self._wave_cancel = cancel
        self._dur = f['dur'] or 0.0
        self.wave = Wave(self._dur); self.detail = None
        self.sel = []; self.marker = 0.0
        self.marks, warn = load_marks(f['path'])
        self._info()
        self.v_markloc.set(self._mark_loc_txt(f) + (f'\n{warn}' if warn else ''))
        self.v_ce.set(fmt_t(self._dur)); self.v_cs.set(fmt_t(0))
        self.wv.reset_view(); self.mm.draw_full(); self._refresh_lists()
        self._st(f"Audiogolf laden: {f['name']} …" + (f'   {warn}' if warn else ''))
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
            if abs(real - self._dur) > 1.0:          # ffprobe-schatting corrigeren
                full = self.wv.v1 >= self._dur - 1e-6 and self.wv.v0 <= 0
                self._dur = real; f['dur'] = real
                self._rlb(); self.lb.selection_set(self.sel_idx); self._info()
                if full:
                    self.wv.v0, self.wv.v1 = 0.0, real
                self.v_ce.set(fmt_t(real))
            self._st(f"Klaar.  {f['name']}  ({fmt_t(self._dur, False)})")
        elif wave.error:
            self._st('⚠  Audiogolf laden mislukt.')
        else:
            self._st(f"Audiogolf laden: {f['name']} … {wave.progress * 100:.0f}%")
        self.wv.draw(); self.mm.draw_full()

    def _info(self):
        f = self.cur_file()
        self.v_name.set(f['name'] if f else '—')
        self.v_dur.set(fmt_t(self._dur or (f['dur'] if f else 0), False) if f else '—')

    def _rm(self):
        if self.cur_file() is None:
            return
        self._stop()
        self.files.pop(self.sel_idx); self.sel_idx = None
        self._unload(); self._rlb(); self._info()

    def _clear(self):
        if not self.files:
            return
        if messagebox.askyesno('Leegmaken', 'Alle bestanden uit de werklijst halen?\n'
                               '(Bestanden op schijf blijven staan.)'):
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
        if not f or self.wave is None or self._detail_busy:
            return
        v0, v1 = wv.v0, wv.v1; span = v1 - v0; W = wv._W()
        if span <= 0 or span * PEAK_RATE >= W * 0.7:
            return
        d = self.detail
        need_sr = W / span * 2
        if d and d.path == f['path'] and d.t0 <= v0 and d.t1 >= min(v1, self._dur - .05) and d.sr >= need_sr:
            return
        seg0 = max(0.0, v0 - span); seg1 = min(self._dur, v1 + span)
        sr = int(min(48000, max(4000, W / span * 4)))
        self._detail_token += 1; tok = self._detail_token
        self._detail_busy = True

        def work():
            try:
                det = load_detail(f['path'], f['codec'], seg0, seg1 - seg0, sr)
            except Exception:
                det = None
            def done():
                self._detail_busy = False
                if tok == self._detail_token and det is not None and self.cur_file() is f:
                    self.detail = det
                    self.wv.draw()
                else:
                    self._schedule_detail()
            self._post(done)
        threading.Thread(target=work, daemon=True).start()

    def _zoom_sel(self):
        b = self._cur_block()
        if b:
            self.wv.goto(*b)

    # ── selectie / blokken ────────────────────────────────────────────────────
    def set_marker(self, t):
        self.marker = t
        self.v_sp.set(fmt_t(t))
        self.wv.draw()
        if self._pl.playing():
            self._play_from(t)

    def sel_changed(self, live=False):
        tot = sum(e - s for s, e in self.sel)
        self.v_selinfo.set(f'{len(self.sel)} blok(ken) · {fmt_t(tot, False)}' if self.sel else '—')
        if self.sel:
            s, e = self.sel[-1] if live else self.sel[0]
            self.v_cs.set(fmt_t(s)); self.v_ce.set(fmt_t(e))
        if not live:
            self._refresh_lists(marks=False)
            self.mm.draw_full()

    def _sel_clear(self):
        self.sel.clear(); self.wv.draw(); self.sel_changed()

    def _cur_block(self):
        c = self.lb_sel.curselection()
        if c and c[0] < len(self.sel):
            return self.sel[c[0]]
        return self.sel[0] if self.sel else None

    def _blk_pick(self, _=None):
        c = self.lb_sel.curselection()
        if not c or c[0] >= len(self.sel):
            return
        s, e = self.sel[c[0]]
        self.v_cs.set(fmt_t(s)); self.v_ce.set(fmt_t(e))
        self.wv.goto(s, e)

    def _entry_block(self):
        try:
            s = parse_t(self.v_cs.get()); e = parse_t(self.v_ce.get())
        except ValueError as ex:
            messagebox.showerror('Tijdfout', str(ex)); return None
        d = self._dur
        s, e = max(0.0, min(s, d)), max(0.0, min(e, d))
        if e - s < 0.05:
            messagebox.showerror('Tijdfout', 'Eindtijd moet na de starttijd liggen.'); return None
        return [s, e]

    def _blk_add(self):
        if not self.cur_file():
            return
        b = self._entry_block()
        if b:
            self.sel[:] = merge_blocks(self.sel + [b]); self.wv.draw(); self.sel_changed()

    def _blk_upd(self):
        c = self.lb_sel.curselection()
        if not c or c[0] >= len(self.sel):
            return self._blk_add()
        b = self._entry_block()
        if b:
            self.sel[c[0]] = b
            self.sel[:] = merge_blocks(self.sel); self.wv.draw(); self.sel_changed()

    def _blk_del(self):
        c = self.lb_sel.curselection()
        if not c or c[0] >= len(self.sel):
            return
        self.sel.pop(c[0]); self.wv.draw(); self.sel_changed()

    def _refresh_lists(self, marks=True):
        self.lb_sel.delete(0, tk.END)
        for i, (s, e) in enumerate(self.sel, 1):
            self.lb_sel.insert(tk.END, f'{i:>2}  {fmt_t(s):>14} → {fmt_t(e):>14}  ({fmt_t(e - s, False)})')
        if not marks:
            return
        self.lb_mark.delete(0, tk.END)
        for m in self.marks:
            self.lb_mark.insert(tk.END, f"{fmt_t(m['start'], False):>11}→{fmt_t(m['end'], False):>11}"
                                f" {ACTION_TXT.get(m['action'], m['action']):<10} {self._short_date(m['date'])}")
        tot = sum(m['end'] - m['start'] for m in self.marks)
        self.v_markinfo.set(f'{len(self.marks)} blok(ken) · {fmt_t(tot, False)}' if self.marks else '—')
        self.v_selinfo.set(f'{len(self.sel)} blok(ken) · {fmt_t(sum(e - s for s, e in self.sel), False)}'
                           if self.sel else '—')

    # ── markeringen ───────────────────────────────────────────────────────────
    @staticmethod
    def _short_date(d):
        try:
            return datetime.strptime(d[:16], '%Y-%m-%d %H:%M').strftime('%d-%m %H:%M')
        except ValueError:
            return d[:16]

    def _mark_loc_txt(self, f):
        sc = f['path'] + SIDECAR_EXT
        if os.path.isfile(sc):
            return f'Markeringen: {os.path.basename(sc)} (naast het bestand)'
        if os.path.isfile(_fallback_sidecar(f['path'])):
            return 'Markeringen: in %LOCALAPPDATA%\\AudioForge (map naast bestand niet schrijfbaar)'
        return 'Nog niets verwerkt in dit bestand.'

    def _marks_changed(self):
        f = self.cur_file()
        if not f:
            return
        loc = save_marks(f['path'], self.marks, self._dur)
        self.v_markloc.set(self._mark_loc_txt(f) if loc else '⚠  Markeringen konden niet worden opgeslagen.')
        self._refresh_lists(); self.wv.draw(); self.mm.draw_full()

    def _mark_goto(self):
        c = self.lb_mark.curselection()
        if c and c[0] < len(self.marks):
            m = self.marks[c[0]]
            self.wv.goto(m['start'], m['end'])

    def _mark_reselect(self):
        idx = self.lb_mark.curselection()
        if not idx:
            return
        self.sel[:] = merge_blocks(self.sel + [[self.marks[i]['start'], self.marks[i]['end']] for i in idx])
        self.wv.draw(); self.sel_changed()

    def _mark_delete(self, idxs):
        idxs = [i for i in idxs if i < len(self.marks)]
        if not idxs:
            return
        if not messagebox.askyesno('Markering wissen',
                                   f'{len(idxs)} rode markering(en) wissen?\n'
                                   'De uitvoerbestanden zelf blijven bestaan.'):
            return
        for i in sorted(idxs, reverse=True):
            self.marks.pop(i)
        self._marks_changed()

    # ── afspelen ──────────────────────────────────────────────────────────────
    def _play_from(self, off):
        f = self.cur_file() or self._gf()
        if not f:
            return
        off = max(0.0, min(off, max(0.0, self._dur - 0.2)))
        self._pl.play(f['path'], off, f['codec'], self.v_vol.get())
        self._st(f"▶  {f['name']}  vanaf {fmt_t(off)}")
        self._tick()

    def _play(self):
        self._play_from(self.marker or 0.0)

    def _play_sel(self):
        b = self._cur_block()
        self._play_from(b[0] if b else (self.marker or 0.0))

    def _vol_changed(self):
        if self._vol_after:
            self.after_cancel(self._vol_after)
        def apply():
            self._vol_after = None
            if self._pl.playing():
                self._play_from(self._pl.pos() or 0.0)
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

    # ── converteren ───────────────────────────────────────────────────────────
    def _mp3_args(self):
        return ['-vn', '-map', '0:a:0', '-c:a', 'libmp3lame', '-b:a', self.v_br.get()]

    def _conv1(self):
        f = self._gf()
        if not f:
            return
        od = self._od()
        if not od:
            return
        out = unique_path(os.path.join(od, os.path.splitext(f['name'])[0] + '.mp3'))
        args = [*dec_args(f['codec']), '-i', f['path'], *self._mp3_args()]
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
        files = list(self.files); mp3 = self._mp3_args()
        total = sum(f['dur'] or 0 for f in files) or None

        def work(pr, c):
            errs, done = [], 0.0
            for f in files:
                out = unique_path(os.path.join(od, os.path.splitext(f['name'])[0] + '.mp3'))
                d = f['dur'] or 0
                try:
                    ff_to(out, [*dec_args(f['codec']), '-i', f['path'], *mp3], total=d or None,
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
        self._run_job('Alles → MP3', work, ok)

    def _merge(self):
        if len(self.files) < 2:
            messagebox.showinfo('Te weinig', 'Minimaal 2 bestanden.'); return
        if any(f['dur'] is None for f in self.files):
            messagebox.showinfo('Even wachten', 'Duur van alle bestanden wordt nog bepaald.'); return
        out = filedialog.asksaveasfilename(defaultextension='.mp3', filetypes=[('MP3', '*.mp3')])
        if not out:
            return
        files = list(self.files)
        args, fc = [], ''
        for i, f in enumerate(files):
            args += [*dec_args(f['codec']), '-i', f['path']]
            fc += f'[{i}:a:0]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}];'
        fc += ''.join(f'[a{i}]' for i in range(len(files))) + f'concat=n={len(files)}:v=0:a=1[out]'
        args += ['-filter_complex', fc, '-map', '[out]', '-c:a', 'libmp3lame', '-b:a', self.v_br.get()]
        total = sum(f['dur'] for f in files) or None
        self._run_job('Samenvoegen',
                      lambda pr, c: ff_to(out, args, total=total, progress=pr, cancel=c),
                      lambda _: self._st(f'✓  {os.path.basename(out)}'))

    def _split(self):
        f = self._gf()
        if not f:
            return
        try:
            at = parse_t(self.v_sp.get())
        except ValueError as ex:
            messagebox.showerror('Tijdfout', str(ex)); return
        if at <= 0 or at >= self._dur:
            messagebox.showerror('Tijdfout', 'Splitspunt buiten bereik.'); return
        od = self._od()
        if not od:
            return
        base = os.path.splitext(f['name'])[0]
        o1 = unique_path(os.path.join(od, f'{base}_deel1.mp3'))
        o2 = unique_path(os.path.join(od, f'{base}_deel2.mp3'))
        dec = dec_args(f['codec']); mp3 = self._mp3_args(); dur = self._dur

        def work(pr, c):
            ff_to(o1, [*dec, '-t', f'{at:.3f}', '-i', f['path'], *mp3],
                  total=at, progress=lambda p: pr(p * at / dur), cancel=c)
            ff_to(o2, [*dec, '-ss', f'{at:.3f}', '-i', f['path'], *mp3],
                  total=dur - at, progress=lambda p: pr((at + p * (dur - at)) / dur), cancel=c)

        def ok(_):
            msg = f'✓  Deel 1: {os.path.basename(o1)}\n   Deel 2: {os.path.basename(o2)}'
            self._st(msg.splitlines()[0]); messagebox.showinfo('Gesplitst', msg)
        self._run_job('Splitsen', work, ok)

    # ── fragmenten: opslaan / verwijderen / behouden ──────────────────────────
    def _frag(self, mode):
        f = self._gf()
        if not f:
            return
        blocks = merge_blocks([[max(0.0, min(s, self._dur)), max(0.0, min(e, self._dur))]
                               for s, e in self.sel])
        if not blocks:
            messagebox.showinfo('Geen selectie',
                                'Selecteer eerst één of meer blokken in de audiogolf\n'
                                '(slepen; Ctrl+slepen voor extra blokken).')
            return
        dur = self._dur
        fast = self.v_fast.get(); br = self.v_br.get()
        base, ext = os.path.splitext(f['name'])
        oext = ({'.mp4': '.m4a'}.get(ext.lower(), ext) if fast else '.mp3')
        segs = complement(blocks, dur) if mode == 'remove' else blocks
        if not segs:
            messagebox.showerror('Fout', 'Er blijft niets over na deze bewerking.'); return
        n = len(blocks)
        tot_sel = sum(e - s for s, e in blocks)
        if mode != 'save':
            what = ('zonder de geselecteerde' if mode == 'remove' else 'met alleen de geselecteerde')
            if not messagebox.askyesno(
                    'Bevestigen',
                    f'Nieuw bestand maken {what} {n} blok(ken) ({fmt_t(tot_sel, False)})?\n'
                    f'Resultaat: {fmt_t(sum(e - s for s, e in segs), False)}.\n\n'
                    'Het origineel blijft ongewijzigd; het nieuwe bestand komt onder het\n'
                    'origineel in de werklijst.'):
                return
        od = self._od()
        if not od:
            return
        path, codec = f['path'], f['codec']
        enc = (['-c:a', 'copy'] if fast else ['-c:a', 'libmp3lame', '-b:a', br])

        def seg_args(s, e):
            a = [] if fast else list(dec_args(codec))
            a += ['-ss', f'{s:.3f}']
            if e < dur - 0.05:
                a += ['-t', f'{e - s:.3f}']
            a += ['-i', path]
            return a

        if mode == 'save':
            outs = [unique_path(os.path.join(od, f'{base}_{fn_t(s)}_{fn_t(e)}{oext}')) for s, e in blocks]
        else:
            tag = 'zonder' if mode == 'remove' else 'alleen'
            outs = [unique_path(os.path.join(od, f"{base}_{tag}_{n}blok{'ken' if n > 1 else ''}{oext}"))]
        total = sum(min(e, dur) - s for s, e in segs) or 1.0

        def work(pr, c):
            if mode == 'save':
                done = 0.0
                for (s, e), out in zip(blocks, outs):
                    d = e - s
                    ff_to(out, [*seg_args(s, e), '-vn', '-map', '0:a:0', *enc,
                                *(['-avoid_negative_ts', 'make_zero'] if fast else [])],
                          total=d, progress=lambda p, b=done, d=d: pr((b + p * d) / total), cancel=c)
                    done += d
                return outs
            out = outs[0]
            if fast:
                tmpd = tempfile.mkdtemp(prefix='~audioforge_', dir=od)
                try:
                    parts, done = [], 0.0
                    for i, (s, e) in enumerate(segs):
                        pt = os.path.join(tmpd, f'deel{i:04d}{oext}')
                        d = e - s
                        ff_to(pt, [*seg_args(s, e), '-vn', '-map', '0:a:0', '-c:a', 'copy',
                                   '-avoid_negative_ts', 'make_zero'],
                              total=d, progress=lambda p, b=done, d=d: pr(0.9 * (b + p * d) / total),
                              cancel=c)
                        parts.append(pt); done += d
                    lst = os.path.join(tmpd, 'lijst.txt')
                    with open(lst, 'w', encoding='utf-8') as fh:
                        for pt in parts:
                            fh.write("file '" + pt.replace('\\', '/').replace("'", "'\\''") + "'\n")
                    ff_to(out, ['-f', 'concat', '-safe', '0', '-i', lst, '-map', '0:a', '-c', 'copy'],
                          total=total, progress=lambda p: pr(0.9 + 0.1 * p), cancel=c)
                finally:
                    shutil.rmtree(tmpd, ignore_errors=True)
            else:
                args, fc = [], ''
                for i, (s, e) in enumerate(segs):
                    args += seg_args(s, e)
                    fc += f'[{i}:a:0]'
                if len(segs) == 1:
                    args += ['-map', '0:a:0']
                else:
                    args += ['-filter_complex', fc + f'concat=n={len(segs)}:v=0:a=1[out]', '-map', '[out]']
                ff_to(out, [*args, *enc], total=total, progress=pr, cancel=c)
            return outs

        def ok(res):
            now = datetime.now().strftime('%Y-%m-%d %H:%M')
            if self.cur_file() is f:
                for i, (s, e) in enumerate(blocks):
                    self.marks.append({'start': s, 'end': e, 'action': mode, 'date': now,
                                       'output': os.path.basename(res[i] if mode == 'save' else res[0])})
                self.marks.sort(key=lambda m: m['start'])
                self.sel.clear(); self.sel_changed()
                self._marks_changed()
            else:      # gebruiker is intussen naar ander bestand gegaan
                marks, _ = load_marks(path)
                for i, (s, e) in enumerate(blocks):
                    marks.append({'start': s, 'end': e, 'action': mode, 'date': now,
                                  'output': os.path.basename(res[i] if mode == 'save' else res[0])})
                save_marks(path, marks, dur)
            if mode != 'save':
                idx = next((i for i, x in enumerate(self.files) if x is f), None)
                self._add_paths(res, after_idx=idx)
            names = ', '.join(os.path.basename(r) for r in res[:3]) + (' …' if len(res) > 3 else '')
            self._st(f'✓  {len(res)} bestand(en): {names}')
        title = {'save': 'Opslaan', 'remove': 'Verwijderen', 'keep': 'Behouden'}[mode]
        self._run_job(f'{title} ({n} blok{"ken" if n > 1 else ""})', work, ok)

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
        self._wave_cancel.set()
        if self._job:
            self._job.set()
        self._pl.stop()
        self.destroy()


if __name__ == '__main__':
    app = App()
    app.mainloop()
