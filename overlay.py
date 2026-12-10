"""Tenhou translator v2: replaces Japanese text in the Tenhou Windows client with English, in place.

Two sources of text:
  1. Tenhou's own buttons/tabs/dialogs are real Windows controls. Their text is read directly and
     the garbled (cp1252) characters are converted back to Japanese, so they are exact.
  2. Everything drawn inside the game (lobby panels, stats, table) is read with Windows OCR (ja-JP).
Each translated piece is drawn on top of the original, using the colours sampled from the screen.

Hotkeys:  F2 = on/off   F3 = mark untranslated text   Ctrl+F2 = quit
"""
import asyncio
import ctypes
import ctypes.wintypes as W
import difflib
import os
import queue
import re
import threading
import time
import traceback
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
TARGETS = {"tenhou.exe", "logana.exe"}
KEY = "#010203"               # transparent colour of the overlay window
FONT_FILE = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "segoeui.ttf")
FONT_FAMILY = "Segoe UI"
SCAN_PAUSE = float(os.environ.get("TENHOU_OVERLAY_SCAN_PAUSE", "0.25"))   # seconds between OCR scans
SKIP_CLASSES = {"Edit", "Internet Explorer_Server", "Shell DocObject View", "Shell Embedding",
                "AtlAxWin", "WC_WWW", "WC_VIEW", "WC_SOUND", "WC_WELCOME", "WC_CLIENT"}

user32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32
user32.GetParent.restype = W.HWND
user32.GetParent.argtypes = [W.HWND]
user32.GetForegroundWindow.restype = W.HWND


def log(msg):
    try:
        with open(os.path.join(HERE, "overlay.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")
    except Exception:
        pass


# =====================================================================================
# Text: normalising, de-garbling, translating
# =====================================================================================
_REV = {}
for _b in range(256):
    try:
        _REV[bytes([_b]).decode("cp1252")] = _b
    except UnicodeDecodeError:
        _REV[chr(_b)] = _b       # Windows maps undefined cp1252 bytes to U+0081 etc.


def is_jp(s):
    return any("\u3040" <= c <= "\u30ff" or "\u4e00" <= c <= "\u9fff" or "\uff66" <= c <= "\uff9f"
               for c in s)


def degarble(s):
    """Text of an ANSI Shift-JIS program read on a cp1252 system -> real Japanese."""
    if not s or s.isascii():
        return s
    try:
        raw = bytes(_REV[c] for c in s)
        j = raw.decode("cp932")
    except (KeyError, UnicodeDecodeError):
        return s
    return j if is_jp(j) else s


def utf16_in_ansi(s):
    """Some Tenhou labels hold UTF-16 text that Windows hands out byte by byte (and cuts at the first
    zero byte). Those can't be read reliably, so they are left to OCR."""
    if not s or s.isascii():
        return False
    try:
        raw = bytes(_REV[c] for c in s)
    except KeyError:
        return False
    if len(raw) < 4:
        return False
    hi = raw[1::2][:len(raw) // 2]
    if not all(c == 0x30 or 0x4E <= c <= 0x9F or c in (0x00, 0xFF) for c in hi):
        return False
    try:                                   # a clean Shift-JIS reading wins
        j = raw.decode("cp932")
        if is_jp(j) and all(c.isascii() and c.isalnum() or "\u3040" <= c <= "\u30ff" or
                            "\u4e00" <= c <= "\u9fff" or c in " /()・" for c in j.strip()):
            return False
    except UnicodeDecodeError:
        pass
    return True


def norm(s):
    s = unicodedata.normalize("NFKC", s)
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if not c.isspace() and c not in "\u3099\u309a\u30fb\u30fc")
    s = s.replace("〜", "~").replace("～", "~").replace("？", "?").replace("。", "").replace("、", ",")
    return unicodedata.normalize("NFC", s)


# Room / rule codes used in Tenhou game-type names (verified against tenhou.net/man)
RULE = {"四": "4P", "三": "3P", "般": "General", "上": "Upper", "特": "Expert", "鳳": "Phoenix",
        "若": "Beginner", "銀": "Silver", "琥": "Amber", "孔": "Peacock", "東": "East",
        "南": "Hanchan", "喰": "Kuitan", "赤": "Red", "速": "Fast", "技": "Skill", "暗": "Hidden"}
RULE_CHIPS = {"祝0": "No chips", "祝2": "Chips 2k", "祝5": "Chips 5k"}


def rule_code(s):
    """'三琥南喰赤祝5' -> '3P Amber Hanchan Kuitan Red Chips 5k' (None if not a rule code)."""
    out, i, n_rule = [], 0, 0
    while i < len(s):
        two = s[i:i + 2]
        if two in RULE_CHIPS:
            out.append(RULE_CHIPS[two]); i += 2; n_rule += 1
        elif s[i] in RULE:
            out.append(RULE[s[i]]); i += 1; n_rule += 1
        else:
            return None
    return " · ".join(out) if n_rule >= 2 else None


# Lobby header "接続 1121人 待機 196人 オーラス 93人" (normalised keys)
COUNT_LABELS = {"接続": "Online:", "待機": "Waiting:", "オラス": "In final hand:", "対戦": "Playing:",
                "観戦": "Watching:"}


class Dictionary:
    def __init__(self, path):
        self.exact = {}
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                    continue
                jp, en = line.split("=", 1)
                jp, en = norm(jp), en.strip()
                if jp:
                    self.exact[jp] = en
        self.patterns = []                       # keys with %d / %s: the game fills in numbers
        for k, v in list(self.exact.items()):
            if "%" in k and v:
                rx = re.escape(k)
                rx = re.sub(r"%0?\d*d", r"(\\d+)", rx)
                rx = rx.replace("%s", "([^\\d]*?)")
                try:
                    self.patterns.append((re.compile(rx + "$"), v))
                except re.error:
                    pass
                del self.exact[k]
        self.patterns.sort(key=lambda p: -len(p[0].pattern))
        self.maxlen = max((len(k) for k in self.exact), default=1)
        self.fuzzy_keys = [k for k, v in self.exact.items() if len(k) >= 3 and v]

    def __len__(self):
        return len(self.exact)

    def _segment(self, s):
        """Greedy longest-match translation of a mixed string. Returns (text, unknown_jp, known_jp)."""
        parts, i, unknown, known = [], 0, 0, 0
        while i < len(s):
            hit = None
            for L in range(min(self.maxlen, len(s) - i), 0, -1):
                sub = s[i:i + L]
                if sub in self.exact and (L >= 2 or sub in ("人",) or not is_jp(sub)):
                    hit = sub
                    break
            if hit is None:
                j = i
                while j < len(s) and (s[j] in RULE or s[j:j + 2] in RULE_CHIPS):
                    j += 2 if s[j:j + 2] in RULE_CHIPS else 1
                rc = rule_code(s[i:j]) if j - i >= 2 else None
                if rc:
                    parts.append(("t", rc)); known += j - i; i = j
                    continue
                c = s[i]
                if is_jp(c):
                    unknown += 1
                parts.append(("r", c)); i += 1
            else:
                parts.append(("t", self.exact[hit])); known += len(hit); i += len(hit)
        text, last = "", None
        for kind, t in parts:
            if kind == "t":
                t = t.lstrip("▾").split("|")[0]
                if not t:
                    continue
                if text and not text.endswith((" ", "(", "/")):
                    text += " · " if last == "t" else " "
                text += t
            else:
                if last == "t" and text and t not in ")],.:;!?%":
                    text += " "
                text += t
            last = kind
        text = " ".join(text.split()).replace(" )", ")").replace("( ", "(").replace(" :", ":")
        return text, unknown, known

    def translate_lines(self, raw):
        """Multi-line message: translate line by line; English and separator lines are kept."""
        out, any_jp = [], False
        for line in raw.replace("\r", "").split("\n"):
            if not is_jp(line):
                out.append(line)
                continue
            any_jp = True
            ascii_letters = sum(1 for c in line if c.isascii() and c.isalpha())
            mu = re.search(r"https?://[\x21-\x7e]+", line)
            if mu:                             # keep the link, translate the text around it
                pre, post = line[:mu.start()], line[mu.end():]
                tp = (self.translate(pre) or pre).lstrip("▾").split("|")[0] if is_jp(pre) else pre
                tq = (self.exact.get(norm(post), None) if is_jp(post) else post)
                tq = post if tq is None else tq
                out.append((tp + " " + mu.group() + (" " + tq if tq else "")).strip())
                continue
            en = self.exact.get(norm(line)) or (self.translate(line) if ascii_letters < 5 else None)
            if not en:                       # mixed line: translate only the Japanese runs
                en = re.sub(r"[\u3040-\u30ff\u4e00-\u9fff\uff66-\uff9f\u3000-\u303f\uff01-\uff0f]+",
                            lambda m: (self.translate(m.group()) or m.group()).lstrip("▾").split("|")[0],
                            line)
            out.append(en.lstrip("▾").split("|")[0])
        return "\n".join(out) if any_jp else None

    def translate(self, raw, fuzzy=False):
        """-> English (may contain 'long|short' and a leading '▾' for drop-down controls) or None."""
        return self.translate_ex(raw, fuzzy)[0]

    def translate_ex(self, raw, fuzzy=False):
        """-> (english or None, quality 2=sure / 1=guessed, dictionary key used for a fuzzy match)."""
        s = norm(raw)
        if not s or not is_jp(s):
            return None, 0, None
        if s in self.exact:
            return (self.exact[s] or None), 2, None
        rc = rule_code(s)
        if rc:
            return rc, 2, None
        for rx, v in self.patterns:
            m = rx.match(s)
            if m:
                out, vals = v, list(m.groups())
                out = re.sub(r"%0?\d*[ds]", lambda _: vals.pop(0) if vals else "", out)
                return out, 2, None
        m = re.fullmatch(r"([東南西北])(\d)局(?:(\d+)本場)?", s)
        if m:
            wind = {"東": "East", "南": "South", "西": "West", "北": "North"}[m.group(1)]
            return f"{wind} {m.group(2)}" + (f", {m.group(3)} honba" if m.group(3) else ""), 2, None
        s2 = re.sub(r"(\d+)符", r" \1 fu ", s)
        s2 = re.sub(r"(\d+)[飜翻]", r" \1 han ", s2)
        s2 = re.sub(r"(\d+)点", r" \1 pts ", s2)
        if s2 != s:
            if not is_jp(s2):
                return " ".join(s2.split()), 2, None
            s = s2
        counts = re.findall(r"(\D{1,5}?)(\d+)人", s)
        if counts and "".join(a + b + "人" for a, b in counts) == s:
            parts = []
            for label, n in counts:
                best = max(COUNT_LABELS, key=lambda k: difflib.SequenceMatcher(None, label, k).ratio())
                if difflib.SequenceMatcher(None, label, best).ratio() < 0.5:
                    break
                parts.append(f"{COUNT_LABELS[best]} {n}")
            else:
                return "   ".join(parts), 2, None
        text, unknown, known = self._segment(s)
        if known and unknown == 0:
            return text, 2, None
        if fuzzy:
            best, score = None, 0.0
            for k in self.fuzzy_keys:
                if abs(len(k) - len(s)) > max(2, len(k) // 3):
                    continue
                r = difflib.SequenceMatcher(None, s, k).ratio()
                if r > score:
                    best, score = k, r
            if best and score >= (0.66 if len(s) <= 6 else 0.72):
                return self.exact[best], 1, best
        if known and unknown <= max(1, known // 4):
            return text, 1, None
        return None, 0, None


# =====================================================================================
# Windows: finding Tenhou, reading its controls
# =====================================================================================
EnumProc = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
_pid_names = {}


def proc_name(pid):
    if pid in _pid_names:
        return _pid_names[pid]
    name = ""
    h = k32.OpenProcess(0x1000, False, pid)
    if h:
        buf = ctypes.create_unicode_buffer(520)
        n = W.DWORD(520)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            name = os.path.basename(buf.value).lower()
        k32.CloseHandle(h)
    if len(_pid_names) > 500:
        _pid_names.clear()
    _pid_names[pid] = name
    return name


def hwnd_proc(h):
    pid = W.DWORD()
    user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return proc_name(pid.value)


def win_rect(h):
    r = W.RECT()
    user32.GetWindowRect(h, ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom)


def win_text(h):
    n = user32.GetWindowTextLengthW(h)
    if n <= 0:
        return ""
    b = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(h, b, n + 2)
    return b.value


def win_class(h):
    b = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(h, b, 128)
    return b.value


def patch_active():
    """The in-game English patch (msacm32.dll in the game folder) translates all Windows text itself."""
    h = ctypes.windll.kernel32.OpenMutexW(0x00100000, False, "TenhouEnglishPatchActive")
    if h:
        ctypes.windll.kernel32.CloseHandle(h)
        return True
    return False


def tenhou_windows():
    """Visible top-level Tenhou windows, in z-order (front first)."""
    tops = []

    def cb(h, _):
        if user32.IsWindowVisible(h) and not user32.IsIconic(h) and hwnd_proc(h) in TARGETS:
            r = win_rect(h)
            if r[2] - r[0] > 40 and r[3] - r[1] > 30:
                tops.append(h)
        return True

    user32.EnumWindows(EnumProc(cb), 0)
    return tops


def visible_chain(h, top):
    while h and h != top:
        if not user32.IsWindowVisible(h):
            return False
        h = user32.GetParent(h)
    return True


class TITLEBARINFO(ctypes.Structure):
    _fields_ = [("cbSize", W.DWORD), ("rcTitleBar", W.RECT), ("rgstate", W.DWORD * 6)]


def title_box(top, text):
    """Area of the caption text: right of the icon, between the visible frame top and the client area."""
    fr = W.RECT()
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(W.HWND(top), 9, ctypes.byref(fr), ctypes.sizeof(fr)):
        user32.GetWindowRect(top, ctypes.byref(fr))
    pt = W.POINT(0, 0)
    user32.ClientToScreen(top, ctypes.byref(pt))
    h = pt.y - fr.top
    if h < 14:
        return None
    x = fr.left + int(h * 0.95)                           # skip the window icon
    return (x, fr.top + 3, min(fr.right - 150, x + 9 * len(text) + 30), pt.y - 4)


user32.SendMessageW.restype = ctypes.c_void_p
user32.SendMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]


def menu_items(top):
    """Items of an open popup menu window (#32768): [(rect, japanese_text)]."""
    out = []
    hm = user32.SendMessageW(top, 0x01E1, 0, 0)                # MN_GETHMENU
    if not hm:
        return out
    hm = W.HMENU(hm)
    for i in range(max(0, user32.GetMenuItemCount(hm))):
        b = ctypes.create_unicode_buffer(256)
        user32.GetMenuStringW(hm, i, b, 256, 0x400)            # MF_BYPOSITION
        txt = degarble(b.value).split("\t")[0].replace("&", "").strip()
        if not txt or not is_jp(txt):
            continue
        r = W.RECT()
        if user32.GetMenuItemRect(None, hm, i, ctypes.byref(r)):
            out.append(((r.left, r.top, r.right, r.bottom), txt))
    return out


def tenhou_controls(tops, with_hwnd=False):
    """[(rect, japanese_text, toplevel_hwnd, kind)] for every visible Tenhou control / title with text."""
    out = []
    for top in tops:
        if win_class(top) == "#32768":
            out += [(r, t, top, "menu", None) for r, t in menu_items(top)]
            continue
        t = degarble(win_text(top))
        kids = []

        def cb(h, _):
            kids.append(h)
            return True

        user32.EnumChildWindows(top, EnumProc(cb), 0)
        for h in kids:
            if win_class(h) in SKIP_CLASSES or not visible_chain(h, top):
                continue
            raw_txt = win_text(h)
            if utf16_in_ansi(raw_txt):
                continue
            txt = degarble(raw_txt).strip()
            if txt and is_jp(txt):
                r = win_rect(h)
                if r[2] - r[0] > 4 and r[3] - r[1] > 4:
                    kind = "link" if win_class(h) == "WC_ITEM_ANCHOR" else "ctl"
                    if "\n" in txt:
                        kind = "multi"
                    elif "|" in txt:
                        kind = "tabs"
                    out.append((r, txt, top, kind, h))
        if t and is_jp(t):
            b = title_box(top, win_text(top))
            if b:
                out.append((b, t, top, "title", None))
    return out if with_hwnd else [o[:4] for o in out]


user32.WindowFromPoint.restype = W.HWND
user32.WindowFromPoint.argtypes = [W.POINT]
user32.IsChild.argtypes = [W.HWND, W.HWND]


def visible_controls(tops):
    """tenhou_controls(), minus controls that are covered (by another Tenhou window in front, or by a
    sibling such as the embedded browser panel). Checked with WindowFromPoint at the control's centre."""
    rects = [win_rect(h) for h in tops]               # tops is front-to-back
    out = []
    for r, t, top, kind, h in tenhou_controls(tops, with_hwnd=True):
        k = tops.index(top)
        if any(not (r[2] <= f[0] or r[0] >= f[2] or r[3] <= f[1] or r[1] >= f[3]) for f in rects[:k]):
            continue
        if h and kind in ("ctl", "link", "multi", "tabs"):
            hit = user32.WindowFromPoint(W.POINT(int((r[0] + r[2]) / 2), int((r[1] + r[3]) / 2)))
            if hit and hit != h and not user32.IsChild(h, hit) and not user32.IsChild(hit, h) \
                    and hwnd_proc(hit) in TARGETS:
                continue
        out.append((r, t, top, kind))
    return out


def tab_items(img, org, rect, text, dic):
    """A tab strip is one control whose text is 'label|label|...'. Find where each label is drawn
    (clusters of dark pixels) and return translated items, plus the selected tab's requirement text."""
    if img is None:
        return []
    labels = [l for l in text.split("|") if l.strip()]
    names = [l.split(";")[0] for l in labels]
    reqs = [l.split(";")[1] if ";" in l else "" for l in labels]
    x1, y1, x2, y2 = [int(v) for v in (rect[0] - org[0], rect[1] - org[1], rect[2] - org[0], rect[3] - org[1])]
    W_, H_ = img.size
    if x1 < 0 or y1 < 0 or x2 > W_ or y2 > H_:
        return []
    px = img.load()
    h = y2 - y1
    band = range(y1 + int(h * 0.12), y1 + int(h * 0.92))
    ink = [sum(1 for y in band if sum(px[x, y][:3]) < 300) >= 2 for x in range(x1, x2)]
    clusters, start, last = [], None, None
    for i, v in enumerate(ink):
        if v:
            if start is None:
                start = i
            elif i - last > 9:
                clusters.append((start, last))
                start = i
            last = i
    if start is not None:
        clusters.append((start, last))
    if len(clusters) < len(names):
        return []
    def border(ga, gb):
        """Columns of the grey tab border between two labels (relative x), or None."""
        xs = [x for x in range(ga + 2, gb - 1)
              if any(all(185 <= v <= 220 for v in px[x1 + x, y][:3])
                     for y in range(y1 + int(h * 0.35), y1 + int(h * 0.8)))]
        return (min(xs), max(xs)) if xs else None

    out = []
    tabs, extra = clusters[:len(names)], clusters[len(names):]
    sel = None
    for n, (a, b) in enumerate(tabs):
        prev_b = tabs[n - 1][1] if n else max(0, a - 14)
        next_a = tabs[n + 1][0] if n < len(tabs) - 1 else (extra[0][0] if extra else min(x2 - x1, b + 30))
        lb, rb = border(prev_b, a), border(b, next_a)
        lo = (lb[1] + 2) if lb else a - 3
        hi = (rb[0] - 2) if rb else b + 3
        lo, hi = min(lo, a - 3), max(hi, b + 4)
        cx = (a + b) / 2
        under = px[min(W_ - 1, x1 + int(cx)), y2 - 1]
        if sum(under[:3]) > 3 * 245:                  # no line under the selected tab
            sel = n
        en = dic.translate(names[n])
        if en:
            out.append({"box": (rect[0] + lo, rect[1] + 2, rect[0] + hi, rect[3] - 2),
                        "text": en, "kind": "tab", "lo": rect[0] + lo, "hi": rect[0] + hi})
    if out:                                          # one font size for the whole strip, small gaps kept
        sizes = []
        for it in out:
            opts = it["text"].lstrip("▾").split("|")
            t, p = fit(opts, 12, it["hi"] - it["lo"] - 1, 8)
            sizes.append(p if t else 8)
        for it in out:
            it["px_fixed"] = min(sizes)
    if extra:
        req = reqs[sel] if sel is not None and sel < len(reqs) else ""
        en = dic.translate(req) if req else None
        if en:
            a, b = extra[0][0], extra[-1][1]
            out.append({"box": (rect[0] + a - 2, rect[1] + 4, rect[0] + b + 3, rect[3] - 3), "text": en,
                        "kind": "tab", "lo": rect[0] + (tabs[-1][1] + a) / 2 + 3, "hi": rect[2] - 2,
                        "px_fixed": out[0].get("px_fixed", 12) if out else 12})
    return out


# =====================================================================================
# Screen capture + OCR
# =====================================================================================
class Ocr:
    def __init__(self):
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.globalization import Language
        self.engine = None
        for tag in ("ja-JP", "ja"):
            lang = Language(tag)
            if OcrEngine.is_language_supported(lang):
                self.engine = OcrEngine.try_create_from_language(lang)
                break
        self.maxdim = OcrEngine.max_image_dimension

    def read(self, img):
        """-> list of lines; each line = list of (text, (x1, y1, x2, y2)) in image pixels."""
        from winrt.windows.storage.streams import DataWriter
        from winrt.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat
        scale = 2 if max(img.size) * 2 <= self.maxdim else 1
        if scale != 1:
            img = img.resize((img.width * scale, img.height * scale))
        img = img.convert("RGBA")
        dw = DataWriter()
        dw.write_bytes(img.tobytes())
        sb = SoftwareBitmap.create_copy_from_buffer(dw.detach_buffer(), BitmapPixelFormat.RGBA8,
                                                    img.width, img.height)

        async def go():
            return await self.engine.recognize_async(sb)

        res = asyncio.run(go())
        lines = []
        for ln in res.lines:
            ws = []
            for w in ln.words:
                r = w.bounding_rect
                ws.append((w.text, (r.x / scale, r.y / scale, (r.x + r.width) / scale,
                                    (r.y + r.height) / scale)))
            if ws:
                lines.append(ws)
        return lines


def split_segments(words):
    """Split one OCR line into separate pieces where there is a wide horizontal gap."""
    if not words:
        return []
    h = max(1.0, sum(b[3] - b[1] for _, b in words) / len(words))
    segs, cur = [], [words[0]]
    for prev, w in zip(words, words[1:]):
        if w[1][0] - prev[1][2] > 1.1 * h:
            segs.append(cur)
            cur = []
        cur.append(w)
    segs.append(cur)
    return segs


def _fix_box(b, raw, key):
    """A fuzzy match may show that OCR missed characters at the start/end: widen the box for them."""
    if not key:
        return b
    s = norm(raw)
    if not s:
        return b
    cw = (b[2] - b[0]) / max(1, len(s))
    ops = difflib.SequenceMatcher(None, s, key).get_opcodes()
    lead = ops[0][4] - ops[0][3] if ops and ops[0][0] == "insert" else 0
    tail = ops[-1][4] - ops[-1][3] if ops and ops[-1][0] == "insert" else 0
    return (b[0] - lead * cw, b[1], b[2] + tail * cw, b[3])


def split_buttons(seg, dic):
    """A row of separate buttons (e.g. 自動和了 ツモ切り 鳴かない 自動理牌) can be read as one piece.
    If the piece splits at its wider gaps into parts that are each a known word, keep them apart."""
    whole = norm("".join(t for t, _ in seg))
    if len(seg) < 4 or whole in dic.exact:
        return [seg]
    h = max(1.0, sum(b[3] - b[1] for _, b in seg) / len(seg))
    for f in (0.55, 0.4, 0.3, 0.2):
        parts, cur = [], [seg[0]]
        for prev, w in zip(seg, seg[1:]):
            if w[1][0] - prev[1][2] > f * h:
                parts.append(cur)
                cur = []
            cur.append(w)
        parts.append(cur)
        if len(parts) < 2:
            continue
        keys = [norm("".join(t for t, _ in p)) for p in parts]
        if all(k in dic.exact and dic.exact[k] and len(k) >= 2 for k in keys):
            return parts
    return [seg]


def ocr_line_items(line, dic):
    """One OCR line -> ([(box, english, quality)], [(box, raw_unknown)]).
    Failing neighbours are retried joined together; neighbouring translated pieces are merged."""
    segs = []
    for seg in split_segments(line):
        segs += [["".join(t for t, _ in p), union([bb for _, bb in p])] for p in split_buttons(seg, dic)]
    done, unknown, i = [], [], 0
    while i < len(segs):
        raw, b = segs[i]
        en, q, key = dic.translate_ex(raw, fuzzy=True)
        if not en and i + 1 < len(segs):
            raw2, b2 = segs[i + 1]
            if b2[0] - b[2] < 2.5 * (b[3] - b[1]):
                en2, q2, key2 = dic.translate_ex(raw + raw2, fuzzy=True)
                if en2 and not dic.translate(raw2, fuzzy=True):
                    raw, b, en, q, key = raw + raw2, union([b, b2]), en2, q2, key2
                    i += 1
        i += 1
        if en:
            b = _fix_box(b, raw, key)
            h = b[3] - b[1]
            if done and done[-1][3] and b[0] - done[-1][0][2] < 1.6 * h and \
                    (b[0] - done[-1][0][2]) > -2 and len(done[-1][1]) + len(en) > 18:
                pb, pt, pq, _ = done.pop()
                done.append((union([pb, b]), pt.split("|")[0] + " " + en.lstrip("▾").split("|")[0],
                             min(pq, q), True))
                continue
            done.append((b, en, q, True))
        else:
            n = norm(raw)
            if is_jp(n) and len(n) >= 2:
                unknown.append((b, raw))
            done.append((b, None, 0, False))
    return [(b, t, q) for b, t, q, ok in done if ok], unknown


# ---- in-game action buttons (ポン, チー, パス, ...) -------------------------------------
# Windows OCR can't read some of these (e.g. チー), so the white label is compared by shape
# against the possible button words drawn in a Japanese system font.
BUTTON_WORDS = ["チー", "ポン", "カン", "ロン", "ツモ", "リーチ", "パス", "流局", "抜き", "キャンセル",
                "九種九牌", "和了"]
BUTTON_DECOYS = ["自動和了", "ツモ切り", "鳴かない", "自動理牌", "フリテン", "一般", "赤アリ", "東風"]
_BTN_REF = None
_BW, _BH = 60, 20


def _shape_vec(mask):
    from PIL import ImageFilter
    import math
    bb = mask.getbbox()
    if not bb or bb[3] - bb[1] < 2:
        return None
    m = mask.crop(bb).resize((_BW, _BH), 2).filter(ImageFilter.GaussianBlur(1.2))
    a = list(m.getdata())
    mu = sum(a) / len(a)
    a = [x - mu for x in a]
    n = math.sqrt(sum(x * x for x in a)) or 1.0
    return [x / n for x in a], (bb[2] - bb[0]) / (bb[3] - bb[1])


def _button_refs():
    global _BTN_REF
    if _BTN_REF is None:
        from PIL import Image, ImageDraw, ImageFont
        fonts = []
        for f in ("YuGothB.ttc", "msgothic.ttc", "YuGothM.ttc"):
            try:
                fonts.append(ImageFont.truetype(os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", f), 64))
            except Exception:
                pass
        ref = {}
        for w in BUTTON_WORDS + BUTTON_DECOYS:
            ref[w] = []
            for f in fonts:
                im = Image.new("L", (64 * len(w) + 40, 100), 0)
                ImageDraw.Draw(im).text((10, 10), w, font=f, fill=255)
                v = _shape_vec(im.point(lambda v: 255 if v > 128 else 0))
                if v:
                    ref[w].append(v)
        _BTN_REF = ref
    return _BTN_REF


def find_buttons(img, band=True):
    """White button labels on a dark background -> [(box, japanese_word)].
    band=True: img is the whole game window and only the area above your hand is searched."""
    import math
    from PIL import Image, ImageFilter, ImageChops
    L = img.convert("L")
    area = L.point(lambda v: 255 if v > 25 else 0).getbbox()      # skip the black borders
    if not area:
        return []
    if band:
        hh = area[3] - area[1]                                    # buttons sit above your hand
        area = (area[0], area[1] + int(hh * 0.45), area[2], area[1] + int(hh * 0.95))
    ax, ay = area[0], area[1]
    L = L.crop(area)
    bright = L.point(lambda v: 255 if v > 175 else 0)
    S = 4
    sw, sh = max(1, bright.width // S), max(1, bright.height // S)
    cover = bright.resize((sw, sh), Image.BOX)                     # share of white per 4x4 cell
    c8 = bright.resize((max(1, sw // 2), max(1, sh // 2)), Image.BOX)
    solid = c8.point(lambda v: 255 if v > 215 else 0)              # tile faces and other white areas
    solid = solid.resize((max(1, sw // 4), max(1, sh // 4)), Image.BOX).point(lambda v: 255 if v > 0 else 0) \
                 .resize((sw, sh), Image.NEAREST)                  # grow them a little
    small = ImageChops.subtract(cover.point(lambda v: 255 if v > 0 else 0), solid)
    small = small.resize((max(1, sw // 4), max(1, sh // 2)), Image.BOX).point(lambda v: 255 if v > 0 else 0) \
                 .resize((sw, sh), Image.NEAREST)                  # join the characters of one word
    w, h = small.size
    px = small.load()
    seen, comps = set(), []
    for y in range(h):
        for x in range(w):
            if px[x, y] and (x, y) not in seen:
                st = [(x, y)]
                seen.add((x, y))
                x1 = x2 = x
                y1 = y2 = y
                while st:
                    cx, cy = st.pop()
                    x1, x2, y1, y2 = min(x1, cx), max(x2, cx), min(y1, cy), max(y2, cy)
                    for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                        if 0 <= nx < w and 0 <= ny < h and px[nx, ny] and (nx, ny) not in seen:
                            seen.add((nx, ny))
                            st.append((nx, ny))
                comps.append((x1 * S, y1 * S, (x2 + 1) * S, (y2 + 1) * S))
    refs = _button_refs()
    out = []
    for b in comps:
        bw, bh = b[2] - b[0], b[3] - b[1]
        if not (18 <= bh <= 90 and bh * 0.9 <= bw <= bh * 7):
            continue
        ctx = L.crop((max(0, b[0] - 10), max(0, b[1] - 8), b[2] + 10, b[3] + 8))
        if sum(1 for v in ctx.getdata() if v < 110) / max(1, ctx.width * ctx.height) < 0.55:
            continue
        m = bright.crop(b)
        sv = _shape_vec(m)
        if not sv:
            continue
        v, ar = sv
        scores = sorted(((max(sum(p * q for p, q in zip(v, r)) - 0.25 * abs(math.log(ar / rar))
                              for r, rar in rs), word) for word, rs in refs.items() if rs), reverse=True)
        (s1, w1), (s2, _) = scores[0], scores[1]
        if s1 >= 0.62 and s1 - s2 >= 0.22 and w1 in BUTTON_WORDS:
            tb = m.getbbox() or (0, 0, bw, bh)
            out.append(((b[0] + tb[0] + ax, b[1] + tb[1] + ay, b[0] + tb[2] + ax, b[1] + tb[3] + ay), w1))
    return out


def ocr_variants(img, which=None):
    """The same picture prepared several ways; OCR reads different words correctly in each.
    which: None = all, otherwise the plain picture plus variant number `which` (1 or 2)."""
    from PIL import ImageOps
    g = img.convert("L")
    extra = [lambda: g.point(lambda v: 0 if v < 190 else 255).convert("RGB"),
             lambda: ImageOps.autocontrast(g, cutoff=2).convert("RGB")]
    if which is None:
        return [img] + [f() for f in extra]
    return [img, extra[(which - 1) % 2]()]


def merge_found(results):
    """Combine items from several OCR passes; for overlapping boxes keep the surest translation."""
    out = []
    for b, t, q in sorted(results, key=lambda r: -r[2]):
        clash = False
        for ob, ot, oq in out:
            ix = min(b[2], ob[2]) - max(b[0], ob[0])
            iy = min(b[3], ob[3]) - max(b[1], ob[1])
            if ix > 0 and iy > 0 and ix * iy > 0.3 * min((b[2] - b[0]) * (b[3] - b[1]),
                                                         (ob[2] - ob[0]) * (ob[3] - ob[1])):
                clash = True
                break
        if not clash:
            out.append((b, t, q))
    # pieces of one sentence that ended up separate: join them (same row, small gap, sentence-length)
    out.sort(key=lambda r: (round(r[0][1] / 4), r[0][0]))
    joined = []
    for b, t, q in out:
        if joined:
            pb, pt, pq = joined[-1]
            h = min(b[3] - b[1], pb[3] - pb[1])
            same_row = min(b[3], pb[3]) - max(b[1], pb[1]) > 0.6 * h
            gap = b[0] - pb[2]
            if same_row and -0.6 * h < gap < 1.5 * h and len(pt) + len(t) > 18:
                joined[-1] = (union([pb, b]), pt.split("|")[0] + " " + t.lstrip("▾").split("|")[0], min(pq, q))
                continue
        joined.append((b, t, q))
    return joined


def union(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


# =====================================================================================
# Layout: colours, font size, positions  (pure; used by the overlay and by preview.py)
# =====================================================================================
_fonts = {}


def font(px):
    from PIL import ImageFont
    if px not in _fonts:
        _fonts[px] = ImageFont.truetype(FONT_FILE, px)
    return _fonts[px]


def text_w(t, px):
    return font(px).getlength(t)


def sample_colours(img, box, ox, oy, inset=-2, skip_bottom=False):
    """Background = most common colour on a ring around the box (inset > 0: inside it, < 0: outside);
    ink = the most contrasting pixel inside."""
    if img is None:
        return (240, 240, 240), (20, 20, 20)
    x1, y1, x2, y2 = [int(round(v)) for v in (box[0] - ox, box[1] - oy, box[2] - ox, box[3] - oy)]
    W_, H_ = img.size
    x1, y1, x2, y2 = max(0, x1), max(0, y1), min(W_ - 1, x2), min(H_ - 1, y2)
    if x2 <= x1 or y2 <= y1:
        return (240, 240, 240), (20, 20, 20)
    px = img.load()
    rx1, ry1 = min(W_ - 1, max(0, x1 + inset)), min(H_ - 1, max(0, y1 + inset))
    rx2, ry2 = min(W_ - 1, max(0, x2 - inset)), min(H_ - 1, max(0, y2 - inset))
    ring = []
    for x in range(rx1, rx2 + 1, max(1, (rx2 - rx1) // 60)):
        ring += [px[x, ry1][:3]] + ([] if skip_bottom else [px[x, ry2][:3]])
    for y in range(ry1, ry2 + 1, max(1, (ry2 - ry1) // 20)):
        ring += [px[rx1, y][:3], px[rx2, y][:3]]
    counts = {}
    for c in ring:
        q = (c[0] // 6, c[1] // 6, c[2] // 6)
        counts.setdefault(q, []).append(c)
    best = max(counts.values(), key=len)
    bg = tuple(sorted(c[i] for c in best)[len(best) // 2] for i in range(3))
    inside = []
    for y in range(y1, y2 + 1, max(1, (y2 - y1) // 12)):
        for x in range(x1, x2 + 1, max(1, (x2 - x1) // 60)):
            inside.append(px[x, y][:3])
    d = lambda c: sum((c[i] - bg[i]) ** 2 for i in range(3))
    inside.sort(key=d)
    top = inside[int(len(inside) * 0.96):] or inside[-1:] or [(0, 0, 0)]
    ink = tuple(sum(c[i] for c in top) // len(top) for i in range(3))
    if max(ink) - min(ink) < 90:                       # neutral text: drop ClearType colour fringes
        l = int(0.299 * ink[0] + 0.587 * ink[1] + 0.114 * ink[2])
        ink = (l, l, l)
    lum = lambda c: 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]
    if abs(lum(ink) - lum(bg)) < 110:
        ink = (0, 0, 0) if lum(bg) > 128 else (255, 255, 255)
    return bg, ink


def hexc(c):
    return "#%02x%02x%02x" % tuple(int(v) for v in c[:3])


def layout(items, img, ox, oy):
    """items: dicts with box, text, kind ('ctl' or 'ocr'), limit (max right x).
    Adds: rect (drawn box), px (font size), bg, fg, anchor. Img = capture whose top-left is (ox, oy)."""
    placed = []
    base_img, base_org = img, (ox, oy)
    groups = {}                                            # menu items: share one text column
    for it in items:
        if it["kind"] == "menu":
            bg0, _ = sample_colours(it.get("img"), it["box"], *it.get("org", (0, 0)), 1)
            it["_tl"] = text_span(it.get("img"), it["box"], *it.get("org", (0, 0)), bg0)[0]
            groups.setdefault((it["box"][0], it["box"][2]), []).append(it["_tl"])
    for it in items:
        if it["kind"] == "menu":
            col = sorted(groups[(it["box"][0], it["box"][2])])
            it["_tl"] = max(set(col), key=col.count) if len(col) > 2 else col[len(col) // 2]
    for it in sorted(items, key=lambda i: (i["box"][1], i["box"][0])):
        img, (ox, oy) = (it["img"], it["org"]) if "img" in it else (base_img, base_org)
        x1, y1, x2, y2 = it["box"]
        w, h = x2 - x1, y2 - y1
        if it["kind"] == "tab":
            bg, _ = sample_colours(img, it["box"], ox, oy, 1)
            lum = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
            fg = (0, 0, 0) if lum > 140 else (255, 255, 255)
            opts = it["text"].lstrip("▾").split("|")
            px0 = it.get("px_fixed", 12)
            text, px = fit(opts, px0, it["hi"] - it["lo"] - 1, px0)
            if not text:
                text, px = opts[-1], px0
            text = text or opts[-1]
            tw = text_w(text, px)
            cx = min(max((x1 + x2) / 2, it["lo"] + tw / 2), it["hi"] - tw / 2)
            it.update(text=text, px=px, bg=bg, fg=fg,
                      rect=(max(it["lo"], min(x1, cx - tw / 2 - 1)), y1,
                            min(it["hi"], max(x2, cx + tw / 2 + 1)), y2))
            placed.append(it)
            continue
        if it["kind"] == "btn":
            bg = it.get("bg0") or sample_colours(img, it["box"], ox, oy, -3)[0]
            fg = (255, 255, 255)
            opts = it["text"].lstrip("▾").split("|")
            px0 = max(14, min(34, int(h * 1.05)))
            text, px = fit(opts[-1:], px0, w * 2.0, 11)
            text = text or opts[-1]
            tw = text_w(text, px)
            cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
            it.update(text=text, px=px, bg=bg, fg=fg, anchor="center",
                      rect=(min(x1 - 4, cx - tw / 2 - 4), y1 - 4, max(x2 + 4, cx + tw / 2 + 4), y2 + 4))
            if len(opts) > 1 and opts[0] != text:
                it["full"] = opts[0]
            placed.append(it)
            continue
        if it["kind"] == "menu":
            bg, fg = sample_colours(img, it["box"], ox, oy, 1)
            tl, tr = text_span(img, it["box"], ox, oy, bg)
            tl = it.get("_tl", tl)
            opts = it["text"].lstrip("▾").split("|")
            px0 = max(11, min(15, int(h * 0.6)))
            text, px = fit(opts, px0, x2 - 22 - tl, 9)
            text = text or opts[-1]
            tw = text_w(text, px)
            it.update(text=text, px=px, bg=bg, fg=fg, anchor="w",
                      rect=(tl - 2, y1 + 1, min(x2 - 20, max(tr, tl + tw) + 3), y2 - 1))
            placed.append(it)
            continue
        if it["kind"] == "link":
            x1, y1, x2, y2 = it["box"] = ink_extent(img, it["box"], ox, oy)
            w, h = x2 - x1, y2 - y1
        bg, fg = sample_colours(img, it["box"], ox, oy, {"ctl": 3, "multi": 1, "title": 1}.get(it["kind"], -2),
                                skip_bottom=it["kind"] == "ocr")
        raw = it["text"]
        arrow = raw.startswith("▾")
        options = raw.lstrip("▾").split("|")
        it["arrow"] = arrow
        if it["kind"] == "multi":
            lines = raw.split("\n")
            lh = h / max(1, len(lines))
            px = max(9, min(15, int(lh * 0.82)))
            room = max(w, it.get("limit", x2) - x1)
            while px > 9 and max(text_w(l, px) for l in lines) > room:
                px -= 1
            tw = max(text_w(l, px) for l in lines)
            it["rect"] = (x1 - 2, y1 - 2, max(x2, x1 + tw) + 2, y2 + 2)
            it["text"] = raw
            it["bg"], it["fg"] = bg, fg
            it["px"] = px
            placed.append(it)
            continue
        if it["kind"] == "link":
            text, px = fit(options, max(11, min(14, int(h * 0.9))), max(w, text_w(options[0], 11)), 10)
            text = text or options[-1]
            tw = text_w(text, px)
            cx = (x1 + x2) / 2
            it["text"] = text
            it["rect"] = (min(x1, cx - tw / 2 - 2), y1 - 1, max(x2, cx + tw / 2 + 2), y2 + 1)
        elif it["kind"] in ("ctl", "title"):
            lum = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
            if it["kind"] == "ctl":
                fg = (0, 0, 0) if lum > 140 else (255, 255, 255)
            inset = 2 if it["kind"] == "ctl" else 0
            room = w - 2 * inset - 4 - (11 if arrow else 0)
            px0 = max(10, min(15, int(h * 0.62)))
            text, px = fit(options, px0, room, 10)
            if text is None:
                text, px = fit(options[-1:], px0, room, 8)
                text = text or options[-1]
            it["text"] = text
            it["rect"] = (x1 + inset, y1 + inset, x2 - inset - (11 if arrow else 0), y2 - inset)
        else:
            px0 = max(11, min(18, int(round(h * 0.95))))
            limit = it.get("limit", x1 + 3 * w)
            left_limit = x1 - 3 * w
            right_aligned = False
            limit = min(limit, x1 + max(w * 1.6, w + 50)) if w <= 150 else limit
            for o in items:                              # don't run into a neighbour on the same row
                if o is it:
                    continue
                ob = o.get("rect") or o["box"]
                if ob[1] < y2 and ob[3] > y1:
                    if o["box"][0] >= x2 - 2:
                        limit = min(limit, ob[0] - 6)
                    elif o["box"][2] <= x1 + 2:
                        left_limit = max(left_limit, ob[2] + 6)
                elif o["kind"] == "ocr" and abs(o["box"][2] - x2) <= 4 and abs(o["box"][0] - x1) > 6 \
                        and abs(o["box"][1] - y1) < 4 * h:
                    right_aligned = True                 # a column of right-aligned labels
            if right_aligned:
                left_limit = max(left_limit, x2 - max(w * 1.6, w + 50))
            room = max(w, (x2 - left_limit) if right_aligned else (limit - x1))
            sentence = w > 150
            if sentence:
                room = w + 2 * min(w * 0.25, max(0, limit - x2))
            text, px = fit(options, px0, room, max(10, int(px0 * 0.85)))   # short form before tiny text
            if text is None:
                text, px = fit(options, px0, room, 10)
            if text is None:
                text, px = fit(options[-1:], px0, room, 8)
                text = text or options[-1]
            it["text"] = text
            tw = text_w(text, px)
            pad = max(2, h * 0.15)
            hpad = max(3, h * 0.35)
            if sentence:                                 # centred like the original sentence
                cx = (x1 + x2) / 2
                e = ink_extent(img, (x1, y1 + h * 0.25, x2, y2 - h * 0.25), ox, oy, 8)
                x1, x2 = min(x1, e[0]), max(x2, e[2])
                it["rect"] = (min(x1, cx - tw / 2) - hpad, y1 - pad, max(x2, cx + tw / 2) + hpad, y2 + pad)
                it["anchor"] = "center"
            elif right_aligned:
                it["rect"] = (min(x1, x2 - tw) - pad, y1 - pad, x2 + pad, y2 + 1)
                it["anchor"] = "e"
            else:
                it["rect"] = (x1 - pad, y1 - pad, max(x2, x1 + tw) + pad, y2 + 1)
                it["anchor"] = "w"
            if text != options[0] and len(options[0]) > len(text) + 3:
                it["full"] = options[0]
        it["bg"], it["fg"] = bg, fg
        it["px"] = px
        placed.append(it)
    return items


def ink_extent(img, box, ox, oy, grow=60):
    """Real extent of drawn text around a control (links draw outside their own rectangle)."""
    if img is None:
        return box
    px = img.load()
    W_, H_ = img.size
    x1, y1, x2, y2 = [int(v) for v in (box[0] - ox, box[1] - oy, box[2] - ox, box[3] - oy)]
    y1, y2 = max(0, y1 - 3), min(H_ - 1, y2 + 3)
    bg, _ = sample_colours(img, (box[0], box[1] - 4, box[2], box[1] - 2), ox, oy)
    inky = lambda x: any(sum(abs(px[x, y][i] - bg[i]) for i in range(3)) > 120 for y in range(y1, y2 + 1))
    gap, x = 0, x1
    while x > max(0, x1 - grow) and gap < 5:
        x -= 1
        gap = 0 if inky(x) else gap + 1
    left = x + gap
    gap, x = 0, x2
    while x < min(W_ - 1, x2 + grow) and gap < 5:
        x += 1
        gap = 0 if inky(x) else gap + 1
    right = x - gap
    top, bot = y1, y2
    while top < box[1] - oy and not any(sum(abs(px[xx, top][i] - bg[i]) for i in range(3)) > 120
                                        for xx in range(left, right + 1)):
        top += 1
    while bot > box[3] - oy and not any(sum(abs(px[xx, bot][i] - bg[i]) for i in range(3)) > 120
                                        for xx in range(left, right + 1)):
        bot -= 1
    return (min(box[0], left + ox), top + oy, max(box[2], right + ox), bot + oy + 1)


def text_span(img, box, ox, oy, bg):
    """Left and right x of the drawn text inside a menu item (skips the check column and the arrow)."""
    x1, y1, x2, y2 = [int(v) for v in (box[0] - ox, box[1] - oy, box[2] - ox, box[3] - oy)]
    if img is None or x2 - x1 < 40:
        return box[0] + 28, box[0] + 28
    px = img.load()
    W_, H_ = img.size
    ys = range(max(0, y1 + 2), min(H_, y2 - 2))
    inky = lambda x: any(sum(abs(px[x, y][i] - bg[i]) for i in range(3)) > 150 for y in ys)
    cols = [x for x in range(max(0, x1 + 4), min(W_, x2 - 22)) if inky(x)]
    if not cols:
        return box[0] + 28, box[0] + 28
    return cols[0] + ox, cols[-1] + ox + 1


def fit(options, px0, room, px_min):
    """First option (long form first) that fits in `room` pixels at a size >= px_min."""
    for t in options:
        px = px0
        while px > px_min and text_w(t, px) > room:
            px -= 1
        if text_w(t, px) <= room:
            return t, px
    return None, px_min


# =====================================================================================
# Overlay window (tkinter, click-through, excluded from screen capture)
# =====================================================================================
def hotkey_thread(q):
    MOD_CONTROL, MOD_NOREPEAT = 0x2, 0x4000
    keys = {1: (MOD_NOREPEAT, 0x71, "toggle"), 2: (MOD_NOREPEAT, 0x72, "unknown"),
            3: (MOD_CONTROL | MOD_NOREPEAT, 0x71, "quit")}
    for i, (mod, vk, name) in keys.items():
        if not user32.RegisterHotKey(None, i, mod, vk):
            q.put(("msg", f"Hotkey for '{name}' is already used by another program"))
    msg = W.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message == 0x0312 and msg.wParam in keys:
            q.put((keys[msg.wParam][2], None))


class App:
    def __init__(self):
        import tkinter as tk
        from tkinter import messagebox
        self.tk = tk
        self.root = tk.Tk()
        self.root.withdraw()
        try:
            self.ocr = Ocr()
        except Exception:
            log(traceback.format_exc())
            self.ocr = None
        if not self.ocr or not self.ocr.engine:
            messagebox.showerror(
                "Tenhou translator",
                "Windows Japanese text recognition (OCR) is not installed yet.\n\n"
                "Open PowerShell as administrator and run:\n\n"
                'Add-WindowsCapability -Online -Name "Language.OCR~~~ja-JP~0.0.1.0"\n\n'
                "Restart the PC, then start the translator again.")
            raise SystemExit
        self.dic = Dictionary(os.path.join(HERE, "woorden.txt"))
        self.on, self.show_unknown = True, False
        self.q = queue.Queue()
        self.busy = False
        self.ocr_items = []          # [(box relative to main window, text)]
        self.btn_ink = {}
        self.ocr_prev = []
        self.ocr_unknown = []
        self.img, self.img_org = None, (0, 0)
        self.main_org = None
        self.seen_unknown = set()
        self.last_sig = None
        self.toast_until = 0
        self.last_fg = 0.0

        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        self.vx, self.vy = vx, vy
        r = self.root
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        r.config(bg=KEY)
        r.attributes("-transparentcolor", KEY)
        self.cv = tk.Canvas(r, bg=KEY, highlightthickness=0, width=vw, height=vh)
        self.cv.pack(fill="both", expand=True)
        r.deiconify()
        r.update_idletasks()
        user32.GetParent.restype = W.HWND
        self.hwnd = user32.GetParent(r.winfo_id()) or r.winfo_id()
        GWL_EXSTYLE = -20
        ex = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, ex | 0x20 | 0x80000 | 0x80 | 0x08000000)
        user32.SetWindowPos(W.HWND(self.hwnd), W.HWND(-1), vx, vy, vw, vh, 0x0010)
        self.excluded = False
        if not os.environ.get("TENHOU_OVERLAY_VISIBLE_IN_CAPTURE"):   # debug: let screenshots see the overlay
            self.excluded = bool(user32.SetWindowDisplayAffinity(W.HWND(self.hwnd), 0x11))
        self.always = bool(os.environ.get("TENHOU_OVERLAY_ALWAYS"))     # debug: ignore which window is active
        log(f"start v2; capture-exclusion={'yes' if self.excluded else 'no'}; {len(self.dic)} entries")

        threading.Thread(target=hotkey_thread, args=(self.q,), daemon=True).start()
        self.btn_items, self.btn_area, self.btn_live = [], None, False
        threading.Thread(target=self.button_loop, daemon=True).start()
        self.toast("Tenhou translator ON  ·  F2 on/off  ·  F3 mark untranslated  ·  Ctrl+F2 quit")
        r.after(200, self.tick)
        r.mainloop()

    # ---------- small helpers ----------
    def toast(self, text, secs=4):
        self.cv.delete("toast")
        x = user32.GetSystemMetrics(0) - self.vx - 24
        y = 24 - self.vy
        t = self.cv.create_text(x, y, text=text, anchor="ne", fill="#ffffff",
                                font=(FONT_FAMILY, -15, "bold"), tags="toast")
        b = self.cv.bbox(t)
        rc = self.cv.create_rectangle(b[0] - 12, b[1] - 7, b[2] + 12, b[3] + 7,
                                      fill="#1d4e3c", outline="#f2c94c", width=2, tags="toast")
        self.cv.tag_lower(rc, t)
        self.toast_until = time.time() + secs

    def tenhou_active(self):
        if self.always:
            return True
        fg = user32.GetForegroundWindow()
        return bool(fg) and hwnd_proc(fg) in TARGETS

    def clear(self):
        self.btn_live = False
        self.cv.delete("lab")
        self.cv.delete("tip")
        self.tips, self.tip_shown = [], None
        self.last_sig = None

    # ---------- main loop (every 150 ms) ----------
    def tick(self):
        try:
            self.handle_queue()
            if self.toast_until and time.time() > self.toast_until:
                self.cv.delete("toast")
                self.toast_until = 0
            if self.on and self.tenhou_active():
                self.last_fg = time.time()
                tops = tenhou_windows()
                if tops:
                    if not self.busy:
                        self.start_scan(tops)
                    self.render(tops)
                    self.update_tip()
                else:
                    self.clear()
            elif time.time() - self.last_fg > 0.4:
                self.clear()
            user32.SetWindowPos(W.HWND(self.hwnd), W.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            log(traceback.format_exc())
        self.root.after(150, self.tick)

    def button_loop(self):
        """Fast loop just for the in-game action buttons (they need an answer within a second)."""
        from PIL import ImageGrab
        last = None
        while True:
            t0 = time.time()
            try:
                area = self.btn_area if self.btn_live else None
                found = []
                if area:
                    img = ImageGrab.grab(bbox=area, all_screens=True).convert("RGB")
                    for b, word in find_buttons(img, band=False):
                        en = self.dic.translate(word)
                        if en:
                            bg, _ = sample_colours(img, b, 0, 0, -3)
                            found.append(((b[0] + area[0], b[1] + area[1], b[2] + area[0], b[3] + area[1]), en, bg))
                key = tuple((tuple(int(v) for v in b), t) for b, t, _ in found)
                if key != last:
                    last = key
                    self.q.put(("btn", found))
            except Exception:
                log(traceback.format_exc())
                time.sleep(1)
            time.sleep(max(0.03, 0.12 - (time.time() - t0)))

    def button_still_there(self, box):
        """Action buttons vanish as soon as you click: check the screen there on every tick."""
        from PIL import ImageGrab
        key = tuple(int(v) for v in box)
        try:
            g = ImageGrab.grab(bbox=key, all_screens=True).convert("L")
        except Exception:
            return True
        n = sum(1 for v in g.getdata() if v > 175)
        if len(self.btn_ink) > 300:
            self.btn_ink.clear()
        ref = self.btn_ink.setdefault(key, n)
        return n > 0 and abs(n - ref) <= 0.35 * ref + 3

    def update_tip(self):
        """Hovering over a label that only shows its short form pops up the full explanation."""
        pt = W.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        hit = None
        for r, full in getattr(self, "tips", []):
            if r[0] <= pt.x <= r[2] and r[1] <= pt.y <= r[3]:
                hit = (r, full)
                break
        if hit == getattr(self, "tip_shown", None):
            return
        self.tip_shown = hit
        cv = self.cv
        cv.delete("tip")
        if not hit:
            return
        (x1, y1, x2, y2), full = hit
        px = 15
        tw = text_w(full, px) + 16
        cx = (x1 + x2) / 2 - self.vx
        ty = y1 - self.vy - 30 if y1 - self.vy > 40 else y2 - self.vy + 6
        tx = max(4, cx - tw / 2)
        cv.create_rectangle(tx, ty, tx + tw, ty + 24, fill="#202833", outline="#e0b84a", width=1, tags="tip")
        cv.create_text(tx + tw / 2, ty + 12, text=full, fill="#ffffff", font=(FONT_FAMILY, -px), tags="tip")
        cv.tag_raise("tip")

    def handle_queue(self):
        while True:
            try:
                kind, data = self.q.get_nowait()
            except queue.Empty:
                return
            if kind == "toggle":
                self.on = not self.on
                self.clear()
                self.toast("Tenhou translator " + ("ON" if self.on else "OFF") + "  (F2)", 2)
            elif kind == "unknown":
                self.show_unknown = not self.show_unknown
                self.last_sig = None
                self.toast("Untranslated text " + ("marked" if self.show_unknown else "hidden") + "  (F3)", 2)
            elif kind == "quit":
                self.root.destroy()
                raise SystemExit
            elif kind == "btn":
                self.btn_items = data
            elif kind == "msg":
                self.toast(data, 6)
            elif kind == "ocr":
                self.busy = False
                items, unknown, img, org, main_org = data
                self.scan_no = getattr(self, "scan_no", 0) + 1
                off = (main_org[0] - org[0], main_org[1] - org[1])

                def look(bx):                                # tiny fingerprint of what is drawn there
                    try:
                        c = img.crop((int(bx[0] + off[0]), int(bx[1] + off[1]),
                                      int(bx[2] + off[0]) + 1, int(bx[3] + off[1]) + 1))
                        return list(c.convert("L").resize((12, 3)).getdata())
                    except Exception:
                        return None

                keep = []
                for b, t, seen, fp in getattr(self, "ocr_mem", []):
                    if self.scan_no - seen > 4:
                        continue
                    if any(min(b[2], nb[2]) - max(b[0], nb[0]) > 0 and min(b[3], nb[3]) - max(b[1], nb[1]) > 0
                           for nb, _ in items):
                        continue
                    now = look(b)                            # screen changed there: drop the old label
                    if fp is None or now is None or sum(abs(x - y) for x, y in zip(fp, now)) / len(fp) > 12:
                        continue
                    keep.append((b, t, seen, fp))
                self.ocr_mem = keep + [(b, t, self.scan_no, look(b)) for b, t in items]
                self.ocr_prev, self.ocr_items = [], [(b, t) for b, t, _, _ in self.ocr_mem]
                self.ocr_unknown = unknown
                self.img, self.img_org = img, org

    # ---------- OCR scan in the background ----------
    def start_scan(self, tops):
        from PIL import ImageGrab, ImageDraw
        main = tops[-1]
        for h in tops:
            if win_class(h) == "WC_TENHOU_WIN_APP_MAIN":
                main = h
        box = tuple(int(v) for v in union([win_rect(h) for h in tops]))
        main_org = win_rect(main)[:2]
        if not self.excluded:
            self.cv.itemconfigure("lab", state="hidden")
            self.root.update_idletasks()
        try:
            img = ImageGrab.grab(bbox=box, all_screens=True).convert("RGB")
        finally:
            if not self.excluded:
                self.cv.itemconfigure("lab", state="normal")
        # paint over the real controls so OCR doesn't read their garbled text
        ocr_img = img.copy()
        d = ImageDraw.Draw(ocr_img)
        for r, _, _, kind in visible_controls(tops):
            if kind in ("ctl", "link", "multi", "menu", "tabs"):
                bg, _ = sample_colours(img, r, box[0], box[1])
                d.rectangle((r[0] - box[0], r[1] - box[1], r[2] - box[0], r[3] - box[1]), fill=bg)
        self.busy = True
        threading.Thread(target=self.scan, args=(img, ocr_img, box, main_org), daemon=True).start()

    def scan(self, img, ocr_img, box, main_org):
        items, unknown = [], []
        try:
            dx, dy = box[0] - main_org[0], box[1] - main_org[1]
            found_all, unk_all = [], []
            self.scan_n = getattr(self, "scan_n", 0) + 1
            for variant in ocr_variants(ocr_img, 1 + self.scan_n % 2):
                for line in self.ocr.read(variant):
                    found, unk = ocr_line_items(line, self.dic)
                    found_all += found
                    unk_all += unk
            for b, en, q in merge_found(found_all):
                items.append(((b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy), en))
            for b, raw in unk_all:
                if any(not (b[2] < f[0][0] or b[0] > f[0][2] or b[3] < f[0][1] or b[1] > f[0][3])
                       for f in found_all):
                    continue
                unknown.append(((b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy), raw))
                if raw not in self.seen_unknown:
                    self.seen_unknown.add(raw)
                    log("unknown (screen): " + raw)
        except Exception:
            log(traceback.format_exc())
        time.sleep(SCAN_PAUSE)
        self.q.put(("ocr", (items, unknown, img, (box[0], box[1]), main_org)))

    # ---------- drawing ----------
    def render(self, tops):
        main = None
        for h in tops:
            if win_class(h) == "WC_TENHOU_WIN_APP_MAIN":
                main = h
        if main is None:
            main = tops[-1]
        mr = win_rect(main)
        hh = mr[3] - mr[1]
        self.btn_area = (mr[0], mr[1] + int(hh * 0.45), mr[2], mr[1] + int(hh * 0.95))
        self.btn_live = True
        items, marks = [], []
        ctl_rects = []
        menu_shots = {}
        for r, jp, top, kind in ([] if patch_active() else visible_controls(tops)):
            if kind == "tabs":
                ctl_rects.append(r)
                items += tab_items(self.img, self.img_org, r, jp, self.dic)
                continue
            en = self.dic.translate_lines(jp) if kind == "multi" else self.dic.translate(jp)
            ctl_rects.append(r)
            if en:
                it = {"box": r, "text": en, "kind": kind, "limit": win_rect(top)[2] - 14}
                if kind == "menu":                  # menus change colour on hover: sample them live
                    if top not in menu_shots:
                        from PIL import ImageGrab
                        wr = win_rect(top)
                        try:
                            menu_shots[top] = (ImageGrab.grab(bbox=wr, all_screens=True).convert("RGB"), wr[:2])
                        except Exception:
                            menu_shots[top] = (None, (0, 0))
                    it["img"], it["org"] = menu_shots[top]
                    px = it["img"].load() if it["img"] else None
                    if px:
                        cx, cy = int(r[0] - it["org"][0] + 6), int((r[1] + r[3]) / 2 - it["org"][1])
                        it["hover"] = px[min(cx, it["img"].width - 1), min(cy, it["img"].height - 1)]
                items.append(it)
            else:
                if jp not in self.seen_unknown:
                    self.seen_unknown.add(jp)
                    log("unknown (control): " + jp)
                marks.append(r)
        # OCR results: current scan, plus items from the previous scan that vanished (anti-flicker)
        cur = list(self.ocr_items)
        for b, t in self.ocr_prev:
            if not any(abs(b[0] - c[0][0]) < 6 and abs(b[1] - c[0][1]) < 6 for c in cur):
                cur.append((b, t))
        popups = [win_rect(h) for h in tops if h != main]
        for b, t in cur:
            ab = (b[0] + mr[0], b[1] + mr[1], b[2] + mr[0], b[3] + mr[1])
            if any(not (ab[2] < c[0] or ab[0] > c[2] or ab[3] < c[1] or ab[1] > c[3]) for c in ctl_rects):
                continue
            if any(not (ab[2] < c[0] or ab[0] > c[2] or ab[3] < c[1] or ab[1] > c[3]) for c, _, _ in self.btn_items):
                continue
            items.append({"box": ab, "text": t, "kind": "ocr", "limit": mr[2] - 6})
        for ab, t, bg in self.btn_items:
            items.append({"box": ab, "text": t, "kind": "btn", "limit": mr[2] - 6, "bg0": bg})
        if self.show_unknown:
            for b, _ in self.ocr_unknown:
                marks.append((b[0] + mr[0], b[1] + mr[1], b[2] + mr[0], b[3] + mr[1]))
        sig = (tuple((tuple(int(v) for v in i["box"]), i["text"], i.get("hover")) for i in items),
               tuple(tuple(int(v) for v in m) for m in marks) if self.show_unknown else (), id(self.img))
        if sig == self.last_sig:
            return
        self.last_sig = sig
        layout(items, self.img, *self.img_org)
        cv = self.cv
        cv.delete("lab")
        for it in items:
            x1, y1, x2, y2 = it["rect"]
            x1, x2, y1, y2 = x1 - self.vx, x2 - self.vx, y1 - self.vy, y2 - self.vy
            bg, fg = hexc(it["bg"]), hexc(it["fg"])
            if bg.lower() == KEY:
                bg = "#010204"
            if it["kind"] in ("ctl", "tab"):
                cv.create_rectangle(x1, y1, x2, y2, fill=bg, outline="", tags="lab")
                cv.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=it["text"], fill=fg,
                               font=(FONT_FAMILY, -it["px"]), tags="lab")
            elif it["kind"] == "multi":
                cv.create_rectangle(x1, y1, x2, y2, fill=bg, outline="", tags="lab")
                lines = it["text"].split("\n")
                lh = (y2 - y1 - 4) / max(1, len(lines))
                for n, line in enumerate(lines):
                    cv.create_text(x1 + 2, y1 + 2 + lh * (n + 0.5), text=line, anchor="w", fill=fg,
                                   font=(FONT_FAMILY, -it["px"]), tags="lab")
            elif it["kind"] == "link":
                cv.create_rectangle(x1, y1, x2, y2, fill=bg, outline="", tags="lab")
                cv.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=it["text"], fill=fg,
                               font=(FONT_FAMILY, -it["px"], "underline"), tags="lab")
            elif it["kind"] in ("title", "menu"):
                cv.create_rectangle(x1, y1, x2, y2, fill=bg, outline="", tags="lab")
                cv.create_text(x1 + 2, (y1 + y2) / 2, text=it["text"], anchor="w", fill=fg,
                               font=(FONT_FAMILY, -it["px"]), tags="lab")
            else:
                cv.create_rectangle(x1, y1, x2, y2, fill=bg, outline="", tags="lab")
                if it.get("anchor") == "e":
                    pad = (it["rect"][3] - it["rect"][1] - (it["box"][3] - it["box"][1])) / 2
                    cv.create_text(x2 - pad, (y1 + y2) / 2, text=it["text"], anchor="e", fill=fg,
                                   font=(FONT_FAMILY, -it["px"]), tags="lab")
                elif it.get("anchor") == "center":
                    cv.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=it["text"], fill=fg,
                                   font=(FONT_FAMILY, -it["px"]), tags="lab")
                else:
                    pad = (it["rect"][3] - it["rect"][1] - (it["box"][3] - it["box"][1])) / 2
                    cv.create_text(x1 + pad, (y1 + y2) / 2, text=it["text"], anchor="w", fill=fg,
                                   font=(FONT_FAMILY, -it["px"]), tags="lab")
        self.tips = [(it["rect"], it["full"]) for it in items if it.get("full")]
        self.tip_shown = None
        if self.show_unknown:
            for m in marks:
                cv.create_rectangle(m[0] - self.vx - 2, m[1] - self.vy - 2, m[2] - self.vx + 2,
                                    m[3] - self.vy + 2, outline="#ff3b30", width=2, dash=(4, 2),
                                    tags="lab")
        cv.tag_raise("toast")


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        user32.SetProcessDPIAware()
    user32.GetForegroundWindow.restype = W.HWND
    k32.CreateMutexW(None, False, "TenhouTranslatorOverlay")
    if k32.GetLastError() == 183:
        raise SystemExit
    try:
        App()
    except SystemExit:
        pass
    except Exception:
        log(traceback.format_exc())
        raise
