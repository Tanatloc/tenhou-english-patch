"""Make _res2_en.dat: Tenhou's in-game picture archive (_res2.dat) with every Japanese text picture
(call buttons, toggles, round/wind marks, yaku names, table rule labels, ...) redrawn in English.

The patch DLL makes the game open _res2_en.dat instead of _res2.dat, so the original stays untouched.
Run:  python make_res2_en.py            (writes _res2_en.dat into the game folder)
      python make_res2_en.py --preview  (also writes res2_preview.png: original | English)
"""
import gzip
import os
import struct
import sys
import zlib

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

GAME = os.path.join(os.environ["LOCALAPPDATA"], "C-EGG", "tenhou", "130")
FONTS = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
SERIF_B = os.path.join(FONTS, "georgiab.ttf")
SERIF = os.path.join(FONTS, "georgia.ttf")

# id -> English. None = keep the original picture. "" = empty picture.
EN = {
    # round / seat marks
    403: None, 404: None, 405: None, 406: None,                       # 1 2 3 4
    407: "E", 408: "S", 409: "W", 410: "N", 411: "",                  # small winds, 局 (dropped: "E 1")
    412: "E", 413: "S", 414: "W", 415: "N",
    416: "E", 417: "S", 418: "W", 419: "N",
    420: "E", 421: "S", 422: "W", 423: "N",
    # bottom-right toggles (two states)
    424: "Auto-sort", 425: "No calls", 426: "Tsumogiri", 427: "Auto-win", 428: "Tenpai",
    429: "Auto-sort", 430: "No calls", 431: "Tsumogiri", 432: "Auto-win", 433: "Tenpai",
    # hand value
    435: "Mangan", 436: "Haneman", 437: "Baiman", 438: "Sanbaiman", 439: "Yakuman",
    # call buttons (highlighted, then normal)
    441: "Pon", 442: "Kan", 443: "Chii", 444: "Ron", 445: "Tsumo", 446: "Riichi", 447: "Abort", 448: "Kita",
    449: "Pass", 450: "Pon", 451: "Kan", 452: "Chii", 453: "Ron", 454: "Tsumo", 455: "Riichi",
    456: "Abort", 457: "Kita", 458: "Pass",
    459: "Chii (choose)",
    # big messages
    460: "Ruled", 461: "Draw", 462: "Game over", 463: "Start", 464: "Resume", 465: "Spectate",
    467: "Nine terminals", 468: "Four riichi", 469: "Triple ron", 470: "Four kans",
    471: "Four winds", 472: "Nagashi mangan",
    # call announcements
    473: "Pon", 474: "Kan", 475: "Chii", 476: "Ron", 477: "Tsumo", 478: "Riichi", 479: "Pao", 480: "Kita",
    # yaku
    481: "Menzen tsumo", 482: "Riichi", 483: "Ippatsu", 484: "Chankan", 485: "Rinshan",
    486: "Haitei", 487: "Houtei", 488: "Pinfu", 489: "Tanyao", 490: "Iipeikou",
    491: "Seat wind E", 492: "Seat wind S", 493: "Seat wind W", 494: "Seat wind N",
    495: "Round wind E", 496: "Round wind S", 497: "Round wind W", 498: "Round wind N",
    499: "Haku", 500: "Hatsu", 501: "Chun", 502: "Dbl riichi", 503: "Chiitoitsu",
    504: "Chanta", 505: "Ittsu", 506: "Sanshoku", 507: "Doukou", 508: "Sankantsu",
    509: "Toitoi", 510: "Sanankou", 511: "Shousangen", 512: "Honroutou", 513: "Ryanpeikou",
    514: "Junchan", 515: "Honitsu", 516: "Chinitsu", 517: "Renhou", 518: "Tenhou", 519: "Chiihou",
    520: "Daisangen", 521: "Suuankou", 522: "Suuankou tanki", 523: "Tsuuiisou", 524: "Ryuuiisou",
    525: "Chinroutou", 526: "Chuuren poutou", 527: "Pure chuuren", 528: "Kokushi musou",
    529: "Kokushi 13-wait", 530: "Daisuushii", 531: "Shousuushii", 532: "Suukantsu",
    533: "Dora", 534: "Ura dora", 535: "Red dora", 536: "Oya", 537: "Closed", 538: "Ron",
    539: "Honba", 540: "Minkan", 541: "Ankan", 542: "5", 543: "Gari", 544: "Set",
    545: "Karasu", 546: "Zen-gari", 547: "Banban", 548: "Open riichi", 549: "4-tile chiitoi",
    550: "All-star", 551: "Daisharin",
    # units
    562: "han", 563: "fu", 564: "pts", 565: "x",
    # table rule labels (top right)
    566: "General", 567: "Upper", 568: "Expert", 569: "Phoenix", 570: "East", 571: "Fast East",
    572: "Hanchan", 573: "Fast Hanchan", 574: "Kuitan on", 575: "Kuitan off", 576: "Red fives",
    577: "No red", 578: "All-last", 579: "Beginner", 580: "Silver", 581: "Amber", 582: "Peacock",
    583: "No chips", 584: "Chips 2000", 585: "Chips 5000", 586: "Honba 300", 587: "Honba 1500",
    588: "Toutenkou",
    590: "Furiten",
}
STRIPS = set(range(566, 589)) | {459}          # text on a drawn background: erase, then redraw


def read_archive(path):
    d = gzip.decompress(open(path, "rb").read())
    assert d[:4] == b"res2", "not a res2 archive"
    recs, p = [], 4
    while p + 12 <= len(d):
        i, w, h, sz = struct.unpack_from("<IHHI", d, p)
        recs.append([i, w, h, d[p + 12:p + 12 + sz]])
        p += 12 + sz
    return recs


def to_image(w, h, data):
    raw = zlib.decompress(data) if data[:1] == b"x" else data
    if len(raw) != w * h * 4:
        return None
    return Image.frombytes("RGBA", (w, h), raw, "raw", "BGRA")


def from_image(im, compressed):
    raw = im.tobytes("raw", "BGRA")
    return zlib.compress(raw, 9) if compressed else raw


def ink_box(a, thr=60):
    ys, xs = np.nonzero(a > thr)
    if not len(xs):
        return None
    return xs.min(), ys.min(), xs.max() + 1, ys.max() + 1


def style_of(arr):
    """Fill colour, shadow colour and shadow strength of a text picture on transparency."""
    a = arr[..., 3].astype(float)
    rgb = arr[..., :3].astype(float)
    lum = rgb @ [0.299, 0.587, 0.114]
    solid = a >= 200
    if solid.sum() < 5:
        solid = a >= a.max() * 0.8
    fill = np.median(rgb[solid], axis=0)
    flum = fill @ [0.299, 0.587, 0.114]
    soft = (a > 15) & ~solid & (np.abs(lum - flum) > 60)
    if soft.sum() > 5:
        shadow = np.median(rgb[soft], axis=0)
        salpha = float(np.percentile(a[soft], 90)) / 255
    else:
        shadow, salpha = (np.array([0, 0, 0]) if flum > 128 else np.array([255, 255, 255])), 0.0
    return tuple(int(c) for c in fill), tuple(int(c) for c in shadow), salpha


def fit_font(text, box_w, box_h, bold=True):
    """Font + horizontal squeeze so text fits box_w x box_h (ink)."""
    path = SERIF_B if bold else SERIF
    size = max(6, int(box_h * 1.25))
    while size > 6:
        f = ImageFont.truetype(path, size)
        x0, y0, x1, y1 = f.getbbox(text)
        ink_h = f.getbbox("Hg")[3] - f.getbbox("Hg")[1]
        if ink_h <= box_h * 1.02:
            sq = min(1.0, box_w / max(1, x1 - x0))
            if sq >= 0.72:
                return f, sq
        size -= 1
    return ImageFont.truetype(path, 6), min(1.0, box_w / max(1, ImageFont.truetype(path, 6).getbbox(text)[2]))


def render_text(text, size, box, align, fill, shadow, salpha, bold=True):
    """Text picture (RGBA) of the given size; box = (x0, y0, x1, y1) of the original ink."""
    W, H = size
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    room = {"c": W - 6, "l": W - x0 - 3, "r": x1 - 3}[align]       # use the free space of the picture
    f, sq = fit_font(text, max(bw, room), bh, bold)
    S = 4                                                  # supersample
    fs = ImageFont.truetype(f.path, f.size * S)
    tx0, ty0, tx1, ty1 = fs.getbbox(text)
    gy0, gy1 = fs.getbbox("Hg")[1], fs.getbbox("Hg")[3]
    tw = tx1 - tx0
    mask = Image.new("L", (tw + 8 * S, gy1 - gy0 + 8 * S), 0)
    ImageDraw.Draw(mask).text((4 * S - tx0, 4 * S - gy0), text, font=fs, fill=255)
    mw = max(1, int(round(mask.width * sq / S)))
    mask = mask.resize((mw, max(1, round(mask.height / S))), Image.LANCZOS)
    tw_px, th_px = mw - 8 * sq, mask.height - 8
    cy = (y0 + y1) / 2
    if align == "c":
        left = (W - tw_px) / 2
    elif align == "l":
        left = x0
    else:
        left = x1 - tw_px
    ox, oy = int(round(left - 4 * sq)), int(round(cy - th_px / 2 - 4))
    full = Image.new("L", (W, H), 0)
    full.paste(mask, (ox, oy))
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if salpha > 0.05:
        r = max(1.0, H / 28)
        glow = full.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(r))
        glow = glow.point(lambda v: min(255, int(v * salpha * 1.6)))
        sh = Image.new("RGBA", (W, H), shadow + (0,))
        sh.putalpha(glow)
        d = max(1, int(H / 30))
        out.alpha_composite(sh, (d, d))
    fg = Image.new("RGBA", (W, H), fill + (0,))
    fg.putalpha(full)
    out.alpha_composite(fg)
    return out


def align_of(box, W):
    l, r = box[0], W - box[2]
    if abs(l - r) <= max(3, W * 0.06):
        return "c"
    return "l" if l < r else "r"


def redraw_plain(im, text):
    arr = np.array(im)
    if text == "":
        return Image.new("RGBA", im.size, (0, 0, 0, 0))
    box = ink_box(arr[..., 3])
    if box is None:
        return im
    fill, shadow, salpha = style_of(arr)
    solid_box = ink_box(arr[..., 3], 200) or box
    return render_text(text, im.size, solid_box, align_of(solid_box, im.width), fill, shadow, salpha)


def redraw_strip(im, text):
    """White text on a translucent dark strip: rub out the text along each row, draw English."""
    arr = np.array(im).astype(float)
    rgb, a = arr[..., :3], arr[..., 3]
    lum = rgb @ [0.299, 0.587, 0.114]
    txt = (lum > 140) & (a > 60)
    # keep long horizontal lines (the strip's underline / box border)
    for y in range(txt.shape[0]):
        if txt[y].mean() > 0.5:
            txt[y] = False
    for x in range(txt.shape[1]):
        if txt[:, x].mean() > 0.5:
            txt[:, x] = False
    box = ink_box(np.where(txt, 255, 0))
    if box is None:
        return im
    fill = tuple(int(c) for c in np.median(rgb[txt], axis=0))
    m = np.array(Image.fromarray((txt * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(5))) > 0
    for y in range(arr.shape[0]):                          # fill each erased run from its two ends
        row, mm = arr[y], m[y]
        x = 0
        while x < len(mm):
            if not mm[x]:
                x += 1
                continue
            s = x
            while x < len(mm) and mm[x]:
                x += 1
            L = row[s - 1] if s > 0 else (row[x] if x < len(mm) else row[s])
            R = row[x] if x < len(mm) else L
            for k in range(s, x):
                t = (k - s + 1) / (x - s + 1)
                row[k] = L * (1 - t) + R * t
    bg = Image.fromarray(arr.clip(0, 255).astype(np.uint8), "RGBA")
    W = im.width
    txt_img = render_text(text, im.size, box, align_of(box, W) if text != "Chii (choose)" else "c",
                          fill, (0, 0, 0), 0.5)
    bg.alpha_composite(txt_img)
    return bg


def gzip_like_original(data, orig_header):
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    body = co.compress(data) + co.flush()
    return orig_header + body + struct.pack("<II", zlib.crc32(data) & 0xffffffff, len(data) & 0xffffffff)


def main():
    src = os.path.join(GAME, "_res2.dat")
    orig = open(src, "rb").read()
    recs = read_archive(src)
    pairs = []
    for rec in recs:
        i, w, h, data = rec
        if data[:4] == b"RIFF" or EN.get(i, None) is None:
            continue
        im = to_image(w, h, data)
        if im is None:
            continue
        new = redraw_strip(im, EN[i]) if i in STRIPS else redraw_plain(im, EN[i])
        assert new.size == (w, h)
        rec[3] = from_image(new, data[:1] == b"x")
        pairs.append((i, im, new))
    out = bytearray(b"res2")
    for i, w, h, data in recs:
        out += struct.pack("<IHHI", i, w, h, len(data)) + data
    dst = os.path.join(GAME, "_res2_en.dat")
    open(dst, "wb").write(gzip_like_original(bytes(out), orig[:10]))
    print(f"{len(pairs)} pictures in English -> {dst}")
    if "--preview" in sys.argv:
        rows = [(i, a, b) for i, a, b in pairs]
        Wd = max(a.width for _, a, _ in rows) * 2 + 60
        Ht = sum(max(a.height, 12) + 4 for _, a, _ in rows)
        cols = 3
        per = (len(rows) + cols - 1) // cols
        colh = [sum(max(a.height, 12) + 4 for _, a, _ in rows[c * per:(c + 1) * per]) for c in range(cols)]
        P = Image.new("RGB", (Wd * cols, max(colh)), (30, 60, 110))
        dr = ImageDraw.Draw(P)
        for c in range(cols):
            y = 0
            for i, a, b in rows[c * per:(c + 1) * per]:
                x = c * Wd
                dr.text((x, y), str(i), fill=(255, 90, 90))
                P.paste(a, (x + 30, y), a)
                P.paste(b, (x + 40 + a.width, y), b)
                y += max(a.height, 12) + 4
        P.save(os.path.join(os.path.dirname(os.path.abspath(__file__)), "res2_preview.png"))


if __name__ == "__main__":
    main()
