"""Build tenhou_en.tsv for the in-game translation DLL from woorden.txt (+ every text the game was seen drawing).

Line format (UTF-8):  key <TAB> long <TAB> short
  key   = normalized Japanese (same norm() as overlay.py); '#' stands for a number
  long  = English; '#' is filled with the numbers in order
  short = short form for tight spaces (may equal long)
Run:  python build_strings.py   (writes tenhou_en.tsv next to this script and into the game folder)
"""
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import overlay as o  # noqa: E402

GAME = os.path.join(os.environ["LOCALAPPDATA"], "C-EGG", "tenhou", "130")
LOGS = sorted(set(__import__("glob").glob(os.path.join(GAME, "tenhou_en_log*.txt"))
                  + [os.path.join(GAME, "tenhou_untranslated.log")]
                  + __import__("glob").glob(os.path.join(HERE, "seen", "*.txt"))))

ASCII = {"■ ": "", "■": "", "·": "-", "¥": "JPY ", "→": "->", "β": "beta", "≥": ">=", "≤": "<=", "–": "-", "—": "-",
         "’": "'", "‘": "'", "“": '"', "”": '"', "…": "...", "×": "x", "%": "%"}


def ascii_en(s):
    s = s.lstrip("▾")
    for a, b in ASCII.items():
        s = s.replace(a, b)
    s = "".join(c if ord(c) < 128 else "?" for c in s)
    return " ".join(s.split(" ")) if s.strip() else s


def split_val(v):
    parts = v.lstrip("▾").split("|")
    return ascii_en(parts[0]).strip(), ascii_en(parts[-1]).strip()


def templ(key, val):
    """Replace numbers that appear (in the same order) in key and value by '#'."""
    nk = re.findall(r"\d+", key)
    nv = re.findall(r"\d+", val)
    if not nk or nk != nv[:len(nk)]:
        return None
    k2 = re.sub(r"\d+", "#", key)
    it = iter(nk)
    out, pos = [], 0
    for m in re.finditer(r"\d+", val):
        try:
            n = next(it)
        except StopIteration:
            break
        if m.group() != n:
            return None
        out.append(val[pos:m.start()] + "#")
        pos = m.end()
    out.append(val[pos:])
    return k2, "".join(out)


def main():
    d = o.Dictionary(os.path.join(HERE, "woorden.txt"))
    rows = {}

    def add(key, long, short):
        if "?" in long.replace("??", "") and "?" not in key:     # Japanese left in the English: skip
            return
        long, short = (re.sub(r" /(?=\S)", " / ", x).strip() for x in (long, short))
        if key and long is not None and key not in rows:
            rows[key] = (long, short)

    # 1) every dictionary entry
    for k, v in d.exact.items():
        if v:
            add(k, *split_val(v))
    # 2) %d patterns -> '#'
    for line in open(os.path.join(HERE, "woorden.txt"), encoding="utf-8"):
        if "=" not in line or line.lstrip().startswith("#") or "%" not in line.split("=", 1)[0]:
            continue
        jp, en = line.split("=", 1)
        if "%s" in jp or not en.strip():
            continue
        key = re.sub(r"%0?\d*d", "#", o.norm(jp))
        val = re.sub(r"%0?\d*d", "#", en.strip())
        add(key, *split_val(val))
    # 3) dynamic texts the Python translator builds with regexes
    for w, e in (("東", "East"), ("南", "South"), ("西", "West"), ("北", "North")):
        add(o.norm(w + "#局"), f"{e} #", f"{e} #")
        add(o.norm(w + "#局#本場"), f"{e} #, # honba", f"{e} #-#")
    add(o.norm("接続#人待機#人オーラス#人"), "Online: #   Waiting: #   In final hand: #",
        "Online # / Waiting # / Final #")
    add(o.norm("#符#飜"), "# fu # han", "# fu # han")
    add(o.norm("#符#翻"), "# fu # han", "# fu # han")
    add(o.norm("#点"), "# pts", "# pts")
    add(o.norm("有効期限:#/#/#"), "Expires: #/#/#", "Exp. #/#/#")
    # 4) everything the game was seen drawing: let the full Python translator do it
    seen = set()
    for path in LOGS:
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8", errors="replace"):
            if "\t" not in line or line.startswith("#"):
                continue
            t = o.degarble(line.rstrip("\n").split("\t", 1)[1])
            for part in re.split(r"[|;\n]", t):
                part = part.strip()
                if part and o.is_jp(part):
                    seen.add(part)
                    for tok in re.split(r"[\s/]+", part):      # words of composite labels
                        if tok and o.is_jp(tok):
                            seen.add(tok)
    unknown = []
    for t in sorted(seen):
        k = o.norm(t)
        if k in rows:
            continue
        en = d.translate(t)
        if not en or o.is_jp(en):
            unknown.append(t)
            continue
        lng, sht = split_val(en)
        if re.search(r"\d", k):           # dynamic texts (dates, counts): the DLL composes them itself
            continue
        add(k, lng, sht)
    out = os.path.join(HERE, "tenhou_en.tsv")
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        for k, (lng, sht) in sorted(rows.items()):
            if "\t" in k + lng + sht or "\n" in k + lng + sht:
                continue
            f.write(f"{k}\t{lng}\t{sht}\n")
    if os.path.isdir(GAME):
        shutil.copy(out, os.path.join(GAME, "tenhou_en.tsv"))
    print(f"{len(rows)} entries -> {out}")
    if unknown:
        print("no translation yet for:")
        for t in unknown:
            print("  ", t)


if __name__ == "__main__":
    main()
