// tenhou_en: English translation patch for the Tenhou Windows client (tenhou.exe, 32-bit).
//
// Loaded as a proxy msacm32.dll from the game folder (see proxy_msacm32.c: every msacm32 export
// jumps to the real system DLL). On load it patches tenhou.exe's import table so the text
// functions below go through us first; each one swaps the Japanese text for English from
// tenhou_en.tsv (built by build_strings.py) and calls the real function.
//
// Files in the game folder:
//   tenhou_en.tsv              translations  (key <TAB> long <TAB> short, UTF-8, '#' = number)
//   tenhou_untranslated.log    every Japanese text without a translation (once each)
//   tenhou_en_trace.on         if present: log every text seen to tenhou_en_log.txt
//   tenhou_frames\*.bmp        F9 in game: the current table picture (to learn the table labels)
#define WIN32_LEAN_AND_MEAN
#define COBJMACROS
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>
#include <wctype.h>
#include <commctrl.h>
#include <prsht.h>
#include <oleauto.h>
#include <mshtml.h>

void proxy_init(void);

typedef int GpStatus;
typedef struct { float X, Y, Width, Height; } GpRectF;

static CRITICAL_SECTION g_cs;
static wchar_t g_dir[MAX_PATH];
static int g_trace;

// =====================================================================================
// small helpers
// =====================================================================================
static int is_jp(wchar_t c) {
    return (c >= 0x3040 && c <= 0x30ff) || (c >= 0x4e00 && c <= 0x9fff) || (c >= 0xff66 && c <= 0xff9f) ||
           (c >= 0x3400 && c <= 0x4dbf) || c == 0x3005;
}
static int has_jp(const wchar_t *s, int n) {
    for (int i = 0; i < n; i++) if (is_jp(s[i])) return 1;
    return 0;
}

#define SEEN_SIZE 32768
static unsigned g_seen[SEEN_SIZE];
static unsigned hash_w(const wchar_t *s, int n, unsigned salt) {
    unsigned h = 2166136261u ^ salt;
    for (int i = 0; i < n; i++) { h ^= s[i]; h *= 16777619u; }
    return h ? h : 1;
}
static int seen_add(unsigned h) {
    unsigned i = h % SEEN_SIZE;
    for (int k = 0; k < 64; k++, i = (i + 1) % SEEN_SIZE) {
        if (g_seen[i] == h) return 0;
        if (!g_seen[i]) { g_seen[i] = h; return 1; }
    }
    return 0;
}

static void append_line(const wchar_t *file, const char *tag, const wchar_t *s, int n) {
    wchar_t p[MAX_PATH];
    _snwprintf(p, MAX_PATH, L"%ls\\%ls", g_dir, file);
    p[MAX_PATH - 1] = 0;
    FILE *f = _wfopen(p, L"ab");
    if (!f) return;
    char buf[8192];
    int m = WideCharToMultiByte(CP_UTF8, 0, s, n, buf, sizeof(buf) - 1, NULL, NULL);
    buf[m > 0 ? m : 0] = 0;
    for (char *c = buf; *c; c++) if (*c == '\n') *c = '|'; else if (*c == '\r' || *c == '\t') *c = ' ';
    fprintf(f, "%s\t%s\n", tag, buf);
    fclose(f);
}

static void trace(const char *fn, const wchar_t *s, int n) {
    if (!g_trace || !s || IS_INTRESOURCE(s)) return;
    if (n < 0) n = (int)wcslen(s);
    if (!n) return;
    int non_ascii = 0;
    for (int i = 0; i < n; i++) if (s[i] > 0x7e) { non_ascii = 1; break; }
    if (!non_ascii) return;
    EnterCriticalSection(&g_cs);
    if (seen_add(hash_w(s, n, 0x51ed270bu ^ (unsigned)(size_t)fn))) append_line(L"tenhou_en_log.txt", fn, s, n);
    LeaveCriticalSection(&g_cs);
}

static void note_untranslated(const char *fn, const wchar_t *s, int n) {
    EnterCriticalSection(&g_cs);
    if (seen_add(hash_w(s, n, 0x9e3779b9u))) append_line(L"tenhou_untranslated.log", fn, s, n);
    LeaveCriticalSection(&g_cs);
}

// =====================================================================================
// normalization (same as norm() in overlay.py)
// =====================================================================================
typedef int (WINAPI *NormalizeString_t)(int, LPCWSTR, int, LPWSTR, int);
static NormalizeString_t p_norm;

static int normalize(int form, const wchar_t *in, int n, wchar_t *out, int cap) {
    int r = p_norm ? p_norm(form, in, n, out, cap) : 0;
    if (r <= 0) { if (n > cap) n = cap; memcpy(out, in, n * sizeof(wchar_t)); return n; }
    return r;
}

static int norm(const wchar_t *in, int n, wchar_t *out, int cap) {
    wchar_t a[1024], b[1024];
    if (n > 500) n = 500;
    if (n <= 0) return 0;
    int m = normalize(5 /*KC*/, in, n, a, 1024);
    m = normalize(2 /*D*/, a, m, b, 1024);
    int k = 0;
    for (int i = 0; i < m && k < 1023; i++) {
        wchar_t c = b[i];
        if (iswspace(c) || c == 0x3099 || c == 0x309a || c == 0x30fb || c == 0x30fc || c == 0x3002) continue;
        if (c == 0x301c || c == 0xff5e) c = L'~';
        else if (c == 0xff1f) c = L'?';
        else if (c == 0x3001) c = L',';
        a[k++] = c;
    }
    if (!k) return 0;
    return normalize(1 /*C*/, a, k, out, cap);
}

// =====================================================================================
// translation table
// =====================================================================================
typedef struct { wchar_t *key; wchar_t *lng; wchar_t *sht; int klen; } Entry;
#define TAB_SIZE 8192
static Entry g_tab[TAB_SIZE];
static int g_maxlen = 1, g_count;

static unsigned slot_of(const wchar_t *k, int n) { return hash_w(k, n, 7) % TAB_SIZE; }

static Entry *find(const wchar_t *k, int n) {
    unsigned i = slot_of(k, n);
    for (int t = 0; t < TAB_SIZE; t++, i = (i + 1) % TAB_SIZE) {
        Entry *e = &g_tab[i];
        if (!e->key) return NULL;
        if (e->klen == n && !wmemcmp(e->key, k, n)) return e;
    }
    return NULL;
}

static wchar_t *dupw(const char *s, int n) {
    int m = n > 0 ? MultiByteToWideChar(CP_UTF8, 0, s, n, NULL, 0) : 0;
    wchar_t *w = (wchar_t *)calloc(m + 1, sizeof(wchar_t));
    if (m) MultiByteToWideChar(CP_UTF8, 0, s, n, w, m);
    return w;
}

static void load_table(void) {
    wchar_t p[MAX_PATH];
    _snwprintf(p, MAX_PATH, L"%ls\\tenhou_en.tsv", g_dir);
    p[MAX_PATH - 1] = 0;
    FILE *f = _wfopen(p, L"rb");
    if (!f) return;
    char line[4096];
    while (fgets(line, sizeof(line), f) && g_count < TAB_SIZE * 3 / 4) {
        char *end = line + strlen(line);
        while (end > line && (end[-1] == '\n' || end[-1] == '\r')) *--end = 0;
        char *t1 = strchr(line, '\t');
        if (!t1) continue;
        char *t2 = strchr(t1 + 1, '\t');
        wchar_t *key = dupw(line, (int)(t1 - line));
        wchar_t *lng = dupw(t1 + 1, (int)((t2 ? t2 : end) - (t1 + 1)));
        wchar_t *sht = t2 ? dupw(t2 + 1, (int)(end - (t2 + 1))) : lng;
        int kn = (int)wcslen(key);
        if (!kn || find(key, kn)) continue;
        unsigned i = slot_of(key, kn);
        while (g_tab[i].key) i = (i + 1) % TAB_SIZE;
        g_tab[i].key = key; g_tab[i].lng = lng; g_tab[i].sht = sht; g_tab[i].klen = kn;
        g_count++;
        if (kn > g_maxlen) g_maxlen = kn;
    }
    fclose(f);
}

// '#'-template: numbers in the key become '#', and go back into the English in order
static int lookup_num(const wchar_t *k, int n, int shortf, wchar_t *out, int cap) {
    wchar_t tk[512];
    const wchar_t *nums[16];
    int nlen[16], nn = 0, m = 0;
    for (int i = 0; i < n && m < 511;) {
        if (iswdigit(k[i])) {
            int j = i;
            while (j < n && iswdigit(k[j])) j++;
            if (nn < 16) { nums[nn] = k + i; nlen[nn] = j - i; nn++; }
            tk[m++] = L'#';
            i = j;
        } else tk[m++] = k[i++];
    }
    if (!nn) return -1;
    Entry *e = find(tk, m);
    if (!e) return -1;
    const wchar_t *v = shortf ? e->sht : e->lng;
    int o = 0, u = 0;
    for (; *v && o < cap - 1; v++) {
        if (*v == L'#' && u < nn) {
            for (int q = 0; q < nlen[u] && o < cap - 1; q++) out[o++] = nums[u][q];
            u++;
        } else out[o++] = *v;
    }
    out[o] = 0;
    return o;
}

static int lookup(const wchar_t *k, int n, int shortf, wchar_t *out, int cap) {
    if (n <= 0) return -1;
    Entry *e = find(k, n);
    if (e) {
        const wchar_t *v = shortf ? e->sht : e->lng;
        int m = (int)wcslen(v);
        if (m >= cap) m = cap - 1;
        wmemcpy(out, v, m);
        out[m] = 0;
        return m;
    }
    return lookup_num(k, n, shortf, out, cap);
}

// greedy longest-match over the normalized text (like Dictionary._segment in overlay.py)
static int segment(const wchar_t *k, int n, int shortf, wchar_t *out, int cap) {
    int o = 0, i = 0, last_t = 0;
    while (i < n) {
        int hit = 0;
        for (int L = (g_maxlen < n - i ? g_maxlen : n - i); L >= 1; L--) {
            Entry *e = find(k + i, L);
            if (!e) continue;
            const wchar_t *v = shortf ? e->sht : e->lng;
            if (*v) {
                if (o && out[o - 1] != L' ' && out[o - 1] != L'(' && out[o - 1] != L'/') {
                    if (last_t && o < cap - 4) { out[o++] = L' '; out[o++] = L'-'; out[o++] = L' '; }
                    else if (o < cap - 1) out[o++] = L' ';
                }
                for (; *v && o < cap - 1; v++) out[o++] = *v;
            }
            i += L;
            hit = 1;
            last_t = 1;
            break;
        }
        if (!hit) {
            if (is_jp(k[i])) return -1;
            if (last_t && o && o < cap - 1 && !wcschr(L")],.:;!?%", k[i])) out[o++] = L' ';
            if (o < cap - 1) out[o++] = k[i];
            i++;
            last_t = 0;
        }
    }
    out[o] = 0;
    return o;
}

// Tenhou room/rule codes ("琥東", "三喰赤祝5", "般東サンマ喰赤"), keys normalized like norm()
static const struct { const wchar_t *k; const wchar_t *v; } RULES[] = {
    {L"喰断ナシ", L"No kuitan"}, {L"喰断アリ", L"Kuitan"}, {L"喰アリ", L"Kuitan"}, {L"喰ナシ", L"No kuitan"},
    {L"赤アリ", L"Red"}, {L"赤ナシ", L"No red"}, {L"サンマ", L"3P"},
    {L"祝0", L"No chips"}, {L"祝2", L"Chips 2k"}, {L"祝5", L"Chips 5k"},
    {L"四", L"4P"}, {L"三", L"3P"}, {L"般", L"General"}, {L"上", L"Upper"}, {L"特", L"Expert"},
    {L"鳳", L"Phoenix"}, {L"若", L"Beginner"}, {L"銀", L"Silver"}, {L"琥", L"Amber"}, {L"孔", L"Peacock"},
    {L"東", L"East"}, {L"南", L"South"}, {L"喰", L"Kuitan"}, {L"赤", L"Red"}, {L"速", L"Fast"},
    {L"技", L"Skill"}, {L"暗", L"Hidden"}, {L"戦", L""},
};
static int rule_code(const wchar_t *k, int n, wchar_t *out, int cap) {
    int o = 0, i = 0, cnt = 0;
    while (i < n) {
        int hit = 0;
        for (unsigned r = 0; r < sizeof(RULES) / sizeof(RULES[0]); r++) {
            int L = (int)wcslen(RULES[r].k);
            if (L > n - i || wmemcmp(k + i, RULES[r].k, L)) continue;
            const wchar_t *v = RULES[r].v;
            if (*v) {
                if (o && o < cap - 1) out[o++] = L' ';
                for (; *v && o < cap - 1; v++) out[o++] = *v;
            }
            i += L; cnt++; hit = 1;
            break;
        }
        if (!hit) return -1;
    }
    if (cnt < 2) return -1;
    out[o] = 0;
    return o;
}

// one piece of text (no separators): exact, number-template, word by word, or segmented
static int translate_piece(const wchar_t *s, int n, int shortf, wchar_t *out, int cap) {
    while (n && iswspace(s[0])) { s++; n--; }
    while (n && iswspace(s[n - 1])) n--;
    if (!n || !has_jp(s, n)) return -1;
    wchar_t k[1024];
    int kn = norm(s, n, k, 1024);
    int r = lookup(k, kn, shortf, out, cap);
    if (r >= 0) return r;
    r = rule_code(k, kn, out, cap);
    if (r >= 0) return r;
    // composite label ("■月間 / 上東 喰ｱﾘ赤"): translate each word, keep spaces and '/'
    int o = 0, ok_any = 0, i = 0, fail = 0, prev_tr = 0;
    while (i < n && !fail) {
        int j = i;
        while (j < n && !iswspace(s[j]) && s[j] != 0x3000 &&
               !(s[j] == L'/' && ((j > 0 && iswspace(s[j - 1])) || (j + 1 < n && iswspace(s[j + 1]))))) j++;
        if (j > i) {
            if (has_jp(s + i, j - i)) {
                wchar_t w[512], kw[512];
                int kwn = norm(s + i, j - i, kw, 512);
                int wn = lookup(kw, kwn, shortf, w, 512);
                if (wn < 0) wn = rule_code(kw, kwn, w, 512);
                if (wn < 0) wn = segment(kw, kwn, shortf, w, 512);
                if (wn < 0) { fail = 1; break; }
                ok_any = 1;
                if (prev_tr && o && out[o - 1] == L' ' && o < cap - 3) { out[o++] = L'-'; out[o++] = L' '; }
                for (int q = 0; q < wn && o < cap - 1; q++) out[o++] = w[q];
                prev_tr = 1;
            } else {
                for (int q = i; q < j && o < cap - 1; q++) out[o++] = s[q];
                prev_tr = 0;
            }
        }
        if (j < n) {
            if (s[j] == L'/') {
                prev_tr = 0;
                if (o && out[o - 1] != L' ' && o < cap - 1) out[o++] = L' ';
                if (o < cap - 2) { out[o++] = L'/'; out[o++] = L' '; }
            } else if (o && out[o - 1] != L' ' && o < cap - 1) out[o++] = L' ';
            j++;
            while (j < n && (iswspace(s[j]) || s[j] == 0x3000)) j++;
        }
        i = j;
    }
    if (!fail && ok_any && o > 0) {
        while (o && out[o - 1] == L' ') o--;
        out[o] = 0;
        return o;
    }
    return segment(k, kn, shortf, out, cap);
}

// Full text: split on line breaks and the game's own separators ('|' tabs, ';' tab notes).
// Returns length of the English text, or -1 if nothing could be translated.
// Shift-JIS bytes that were decoded as cp1252 ("ˆê”Ê" = 一般): undo that
static int degarble(const wchar_t *s, int n, wchar_t *out, int cap) {
    int hi = 0;
    for (int i = 0; i < n; i++) {
        if (s[i] >= 0x80) hi = 1;
        if (is_jp(s[i])) return -1;
    }
    if (!hi || n > 1500) return -1;
    char b[3072];
    BOOL bad = FALSE;
    int m = WideCharToMultiByte(1252, WC_NO_BEST_FIT_CHARS, s, n, b, sizeof(b), NULL, &bad);
    if (m <= 0 || bad) return -1;
    int w = MultiByteToWideChar(932, MB_ERR_INVALID_CHARS, b, m, out, cap - 1);
    if (w <= 0 || !has_jp(out, w)) return -1;
    out[w] = 0;
    return w;
}

static int translate(const char *fn, const wchar_t *s, int n, int shortf, wchar_t *out, int cap) {
    if (!s || IS_INTRESOURCE(s) || !g_count) return -1;
    if (n < 0) n = (int)wcslen(s);
    if (!n || n > 3000) return -1;
    wchar_t dg[1600];
    if (!has_jp(s, n)) {
        int dn = degarble(s, n, dg, 1600);
        if (dn < 0) return -1;
        s = dg; n = dn;
    }
    int o = 0, any = 0, i = 0;
    for (;;) {
        int j = i;
        while (j < n && s[j] != L'\n' && s[j] != L'\r' && s[j] != L'|' && s[j] != L';') j++;
        wchar_t piece[2048];
        int pn = -1;
        if (j > i && has_jp(s + i, j - i)) {
            pn = translate_piece(s + i, j - i, shortf, piece, 2048);
            if (pn < 0) note_untranslated(fn, s + i, j - i);
            else any = 1;
        }
        if (pn >= 0) { for (int q = 0; q < pn && o < cap - 1; q++) out[o++] = piece[q]; }
        else { for (int q = i; q < j && o < cap - 1; q++) out[o++] = s[q]; }
        if (j >= n) break;
        if (o < cap - 1) out[o++] = s[j];
        i = j + 1;
    }
    out[o] = 0;
    return any ? o : -1;
}

static int sjis_to_w(const char *s, wchar_t *buf, int cap) {
    if (!s || IS_INTRESOURCE(s)) return -1;
    int n = MultiByteToWideChar(932, 0, s, -1, buf, cap);
    if (n <= 0) return -1;
    buf[n - 1] = 0;
    return n - 1;
}
static char *w_to_sjis(const wchar_t *s, char *buf, int cap) {
    int n = WideCharToMultiByte(932, 0, s, -1, buf, cap, NULL, NULL);
    if (n <= 0) buf[0] = 0;
    buf[cap - 1] = 0;
    return buf;
}

static int is_edit(HWND h) {
    char c[32];
    if (!h || !GetClassNameA(h, c, sizeof(c))) return 0;
    return !_stricmp(c, "Edit");
}

// =====================================================================================
// originals
// =====================================================================================
static GpStatus (WINAPI *o_GdipDrawString)(void *, const wchar_t *, int, void *, const GpRectF *, void *, void *);
static GpStatus (WINAPI *o_GdipAddPathString)(void *, const wchar_t *, int, void *, int, float, const GpRectF *, void *);
static GpStatus (WINAPI *o_GdipMeasureString)(void *, const wchar_t *, int, void *, const GpRectF *, void *, GpRectF *, int *, int *);
static BOOL (WINAPI *o_TextOutW)(HDC, int, int, LPCWSTR, int);
static int (WINAPI *o_DrawTextW)(HDC, LPCWSTR, int, LPRECT, UINT);
static BOOL (WINAPI *o_GetTextExtentPoint32W)(HDC, LPCWSTR, int, LPSIZE);
static BOOL (WINAPI *o_SetWindowTextA)(HWND, LPCSTR);
static HWND (WINAPI *o_CreateWindowExA)(DWORD, LPCSTR, LPCSTR, DWORD, int, int, int, int, HWND, HMENU, HINSTANCE, LPVOID);
static BOOL (WINAPI *o_SetDlgItemTextA)(HWND, int, LPCSTR);
static BOOL (WINAPI *o_SetDlgItemTextW)(HWND, int, LPCWSTR);
static BOOL (WINAPI *o_AppendMenuA)(HMENU, UINT, UINT_PTR, LPCSTR);
static BOOL (WINAPI *o_AppendMenuW)(HMENU, UINT, UINT_PTR, LPCWSTR);
static int (WINAPI *o_MessageBoxA)(HWND, LPCSTR, LPCSTR, UINT);
static int (WINAPI *o_MessageBoxW)(HWND, LPCWSTR, LPCWSTR, UINT);
static INT_PTR (WINAPI *o_DialogBoxParamA)(HINSTANCE, LPCSTR, HWND, DLGPROC, LPARAM);
static HWND (WINAPI *o_CreateDialogParamA)(HINSTANCE, LPCSTR, HWND, DLGPROC, LPARAM);
static BOOL (WINAPI *o_TrackPopupMenuEx)(HMENU, UINT, int, int, HWND, LPTPMPARAMS);
static BOOL (WINAPI *o_BitBlt)(HDC, int, int, int, int, HDC, int, int, DWORD);
static BOOL (WINAPI *o_SetWindowTextW)(HWND, LPCWSTR);
static HANDLE (WINAPI *o_CreateFileA)(LPCSTR, DWORD, DWORD, LPSECURITY_ATTRIBUTES, DWORD, DWORD, HANDLE);
static INT_PTR (WINAPI *o_PropertySheetW)(LPCPROPSHEETHEADERW);
static LRESULT (WINAPI *o_SendMessageA)(HWND, UINT, WPARAM, LPARAM);
static LRESULT (WINAPI *o_SendMessageW)(HWND, UINT, WPARAM, LPARAM);
static LRESULT (WINAPI *o_SendDlgItemMessageA)(HWND, int, UINT, WPARAM, LPARAM);
static LRESULT (WINAPI *o_SendDlgItemMessageW)(HWND, int, UINT, WPARAM, LPARAM);
static BSTR (WINAPI *o_SysAllocString)(const OLECHAR *);

// =====================================================================================
// hooks: drawing
// =====================================================================================
#define TBUF 4096

static GpStatus WINAPI h_GdipDrawString(void *g, const wchar_t *s, int n, void *f, const GpRectF *r, void *fmt, void *b) {
    trace("GdipDrawString", s, n);
    wchar_t t[TBUF];
    int m = translate("GdipDrawString", s, n, 0, t, TBUF);
    return m >= 0 ? o_GdipDrawString(g, t, m, f, r, fmt, b) : o_GdipDrawString(g, s, n, f, r, fmt, b);
}
static GpStatus WINAPI h_GdipAddPathString(void *p, const wchar_t *s, int n, void *fam, int st, float em, const GpRectF *r, void *fmt) {
    trace("GdipAddPathString", s, n);
    wchar_t t[TBUF];
    int m = translate("GdipAddPathString", s, n, 0, t, TBUF);
    return m >= 0 ? o_GdipAddPathString(p, t, m, fam, st, em, r, fmt) : o_GdipAddPathString(p, s, n, fam, st, em, r, fmt);
}
static GpStatus WINAPI h_GdipMeasureString(void *g, const wchar_t *s, int n, void *f, const GpRectF *r, void *fmt, GpRectF *bb, int *cp, int *ln) {
    trace("GdipMeasureString", s, n);
    wchar_t t[TBUF];
    int m = translate("GdipMeasureString", s, n, 0, t, TBUF);
    return m >= 0 ? o_GdipMeasureString(g, t, m, f, r, fmt, bb, cp, ln) : o_GdipMeasureString(g, s, n, f, r, fmt, bb, cp, ln);
}
static BOOL WINAPI h_TextOutW(HDC dc, int x, int y, LPCWSTR s, int n) {
    trace("TextOutW", s, n);
    wchar_t t[TBUF];
    int m = translate("TextOutW", s, n, 0, t, TBUF);
    return m >= 0 ? o_TextOutW(dc, x, y, t, m) : o_TextOutW(dc, x, y, s, n);
}
static BOOL WINAPI h_GetTextExtentPoint32W(HDC dc, LPCWSTR s, int n, LPSIZE sz) {
    trace("GetTextExtentPoint32W", s, n);
    wchar_t t[TBUF];
    int m = translate("GetTextExtentPoint32W", s, n, 0, t, TBUF);
    return m >= 0 ? o_GetTextExtentPoint32W(dc, t, m, sz) : o_GetTextExtentPoint32W(dc, s, n, sz);
}
static int WINAPI h_DrawTextW(HDC dc, LPCWSTR s, int n, LPRECT r, UINT f) {
    trace("DrawTextW", s, n);
    wchar_t t[TBUF];
    int m = translate("DrawTextW", s, n, 0, t, TBUF);
    if (m < 0) return o_DrawTextW(dc, s, n, r, f);
    if (r && !(f & (DT_CALCRECT | DT_WORDBREAK)) && !wcschr(t, L'\n')) {     // too wide for its box: short form
        SIZE sz;
        if (o_GetTextExtentPoint32W(dc, t, m, &sz) && sz.cx > r->right - r->left) {
            wchar_t t2[TBUF];
            int m2 = translate("DrawTextW", s, n, 1, t2, TBUF);
            if (m2 >= 0) return o_DrawTextW(dc, t2, m2, r, f);
        }
    }
    return o_DrawTextW(dc, t, m, r, f);
}

// =====================================================================================
// hooks: Win32 windows, menus, message boxes (the game passes Shift-JIS bytes)
// =====================================================================================
static HWND WINAPI h_CreateWindowExA(DWORD ex, LPCSTR cls, LPCSTR name, DWORD st, int x, int y, int w, int hh,
                                     HWND par, HMENU m, HINSTANCE inst, LPVOID lp) {
    wchar_t b[TBUF], t[TBUF];
    char a[TBUF * 2];
    int bn = sjis_to_w(name, b, TBUF);
    if (bn > 0) trace("CreateWindowExA", b, bn);
    int edit = cls && !IS_INTRESOURCE(cls) && !_stricmp(cls, "Edit");
    if (bn > 0 && !edit) {
        int tn = translate("CreateWindowExA", b, bn, 0, t, TBUF);
        if (tn >= 0) {
            if ((st & WS_CHILD) || (w > 0 && w != (int)CW_USEDEFAULT && tn * 6 > w - 6)) {   // controls: short form
                wchar_t t2[TBUF];
                if (translate("CreateWindowExA", b, bn, 1, t2, TBUF) >= 0) wcscpy(t, t2);
            }
            return o_CreateWindowExA(ex, cls, w_to_sjis(t, a, sizeof(a)), st, x, y, w, hh, par, m, inst, lp);
        }
    }
    return o_CreateWindowExA(ex, cls, name, st, x, y, w, hh, par, m, inst, lp);
}
static BOOL WINAPI h_SetWindowTextA(HWND h, LPCSTR s) {
    wchar_t b[TBUF], t[TBUF];
    char a[TBUF * 2];
    int bn = sjis_to_w(s, b, TBUF);
    if (bn > 0) trace("SetWindowTextA", b, bn);
    int child = (GetWindowLongA(h, GWL_STYLE) & WS_CHILD) != 0;
    if (bn > 0 && !is_edit(h) && translate("SetWindowTextA", b, bn, child, t, TBUF) >= 0)
        return o_SetWindowTextA(h, w_to_sjis(t, a, sizeof(a)));
    return o_SetWindowTextA(h, s);
}
static BOOL WINAPI h_SetDlgItemTextA(HWND h, int id, LPCSTR s) {
    wchar_t b[TBUF], t[TBUF];
    char a[TBUF * 2];
    int bn = sjis_to_w(s, b, TBUF);
    if (bn > 0) trace("SetDlgItemTextA", b, bn);
    int shortf = 1;                                                  // controls: short form
    if (bn > 0 && !is_edit(GetDlgItem(h, id)) && translate("SetDlgItemTextA", b, bn, shortf, t, TBUF) >= 0)
        return o_SetDlgItemTextA(h, id, w_to_sjis(t, a, sizeof(a)));
    return o_SetDlgItemTextA(h, id, s);
}
static BOOL WINAPI h_SetDlgItemTextW(HWND h, int id, LPCWSTR s) {
    trace("SetDlgItemTextW", s, -1);
    wchar_t t[TBUF];
    if (!is_edit(GetDlgItem(h, id)) && translate("SetDlgItemTextW", s, -1, 1, t, TBUF) >= 0)
        return o_SetDlgItemTextW(h, id, t);
    return o_SetDlgItemTextW(h, id, s);
}
static BOOL WINAPI h_AppendMenuA(HMENU m, UINT f, UINT_PTR id, LPCSTR s) {
    wchar_t b[TBUF], t[TBUF];
    if (!(f & (MF_BITMAP | MF_OWNERDRAW | MF_SEPARATOR)) && sjis_to_w(s, b, TBUF) > 0) {
        trace("AppendMenuA", b, -1);
        if (translate("AppendMenuA", b, -1, 0, t, TBUF) >= 0) return o_AppendMenuW(m, f, id, t);
        return o_AppendMenuW(m, f, id, b);                         // at least readable, not garbled
    }
    return o_AppendMenuA(m, f, id, s);
}
static BOOL WINAPI h_AppendMenuW(HMENU m, UINT f, UINT_PTR id, LPCWSTR s) {
    wchar_t t[TBUF];
    if (!(f & (MF_BITMAP | MF_OWNERDRAW | MF_SEPARATOR)) && s && !IS_INTRESOURCE(s)) {
        trace("AppendMenuW", s, -1);
        if (translate("AppendMenuW", s, -1, 0, t, TBUF) >= 0) return o_AppendMenuW(m, f, id, t);
    }
    return o_AppendMenuW(m, f, id, s);
}

// menus from the resources (main Menu): translate every item just before it pops up
static void translate_menu(HMENU m, int depth) {
    int n = GetMenuItemCount(m);
    for (int i = 0; i < n; i++) {
        wchar_t b[512], t[512];
        MENUITEMINFOW mi;
        memset(&mi, 0, sizeof(mi));
        mi.cbSize = sizeof(mi);
        mi.fMask = MIIM_FTYPE | MIIM_SUBMENU | MIIM_STRING;
        mi.dwTypeData = b;
        mi.cch = 511;
        if (!GetMenuItemInfoW(m, i, TRUE, &mi)) continue;
        if (!(mi.fType & (MFT_BITMAP | MFT_OWNERDRAW | MFT_SEPARATOR)) && mi.cch) {
            b[511] = 0;
            trace("Menu", b, -1);
            if (translate("Menu", b, -1, 0, t, 512) >= 0) {
                MENUITEMINFOW si;
                memset(&si, 0, sizeof(si));
                si.cbSize = sizeof(si);
                si.fMask = MIIM_STRING;
                si.dwTypeData = t;
                SetMenuItemInfoW(m, i, TRUE, &si);
            }
        }
        if (mi.hSubMenu && depth < 6) translate_menu(mi.hSubMenu, depth + 1);
    }
}
static BOOL WINAPI h_TrackPopupMenuEx(HMENU m, UINT f, int x, int y, HWND w, LPTPMPARAMS p) {
    translate_menu(m, 0);
    return o_TrackPopupMenuEx(m, f, x, y, w, p);
}

static int WINAPI h_MessageBoxA(HWND h, LPCSTR txt, LPCSTR cap, UINT f) {
    wchar_t b[TBUF], c[512], t[TBUF], tc[512];
    if (sjis_to_w(txt, b, TBUF) < 0) b[0] = 0;
    if (sjis_to_w(cap, c, 512) < 0) c[0] = 0;
    trace("MessageBoxA", b, -1);
    trace("MessageBoxA.caption", c, -1);
    const wchar_t *T = translate("MessageBoxA", b, -1, 0, t, TBUF) >= 0 ? t : b;
    const wchar_t *C = translate("MessageBoxA", c, -1, 0, tc, 512) >= 0 ? tc : c;
    return o_MessageBoxW(h, T, cap ? C : NULL, f);
}
static int WINAPI h_MessageBoxW(HWND h, LPCWSTR txt, LPCWSTR cap, UINT f) {
    wchar_t t[TBUF], tc[512];
    trace("MessageBoxW", txt, -1);
    const wchar_t *T = translate("MessageBoxW", txt, -1, 0, t, TBUF) >= 0 ? t : txt;
    const wchar_t *C = translate("MessageBoxW", cap, -1, 0, tc, 512) >= 0 ? tc : cap;
    return o_MessageBoxW(h, T, C, f);
}

// =====================================================================================
// dialogs: the templates are Unicode resources, but the game makes ANSI dialogs from them,
// which turns the Japanese into '?'. So read the template ourselves and set English per control.
// =====================================================================================
typedef struct { WORD id; const wchar_t *text; int index; } DlgItem;

static const WORD *skip_sz_or_ord(const WORD *p) {
    if (*p == 0xffff) return p + 2;
    while (*p) p++;
    return p + 1;
}
static const WORD *align4(const WORD *p) { return (const WORD *)(((ULONG_PTR)p + 3) & ~(ULONG_PTR)3); }

static int parse_dialog(const void *res, const wchar_t **caption, DlgItem *items, int maxn) {
    const WORD *p = (const WORD *)res;
    int ex = p[0] == 1 && p[1] == 0xffff;
    int n;
    DWORD style;
    if (ex) { style = *(const DWORD *)(p + 6); n = p[8]; p += 13; }
    else { style = *(const DWORD *)p; n = p[4]; p += 9; }
    p = skip_sz_or_ord(p);                      // menu
    p = skip_sz_or_ord(p);                      // class
    *caption = (const wchar_t *)p;              // title
    while (*p) p++;
    p++;
    if (style & DS_SETFONT) {
        p += ex ? 3 : 1;
        while (*p) p++;
        p++;
    }
    int k = 0;
    for (int i = 0; i < n; i++) {
        p = align4(p);
        WORD id;
        if (ex) { id = (WORD)*(const DWORD *)(p + 10); p += 12; }
        else { id = p[8]; p += 9; }
        p = skip_sz_or_ord(p);                  // class
        const wchar_t *txt = (const wchar_t *)p;
        int is_ord = *p == 0xffff;
        p = skip_sz_or_ord(p);                  // text
        WORD extra = *p++;
        p = (const WORD *)((const BYTE *)p + extra);
        if (!is_ord && k < maxn && *txt) { items[k].id = id; items[k].text = txt; items[k].index = i; k++; }
    }
    return k;
}

// does the window still show the template text (possibly squashed to '?' by an ANSI window)?
static int shows_template(HWND h, const wchar_t *tmpl) {
    wchar_t cur[1024], rt[1024];
    char a[2048];
    GetWindowTextW(h, cur, 1024);
    if (!wcscmp(cur, tmpl)) return 1;
    WideCharToMultiByte(CP_ACP, 0, tmpl, -1, a, sizeof(a), NULL, NULL);
    MultiByteToWideChar(CP_ACP, 0, a, -1, rt, 1024);
    return !wcscmp(cur, rt);
}

static const void *dialog_res(HINSTANCE inst, LPCWSTR tmpl, int wide) {
    HRSRC r = wide ? FindResourceW(inst, tmpl, (LPCWSTR)RT_DIALOG) : FindResourceA(inst, (LPCSTR)tmpl, (LPCSTR)RT_DIALOG);
    if (!r) return NULL;
    HGLOBAL g = LoadResource(inst, r);
    return g ? LockResource(g) : NULL;
}

static void translate_dialog_res(HWND dlg, const void *res, int caption) {
    if (!res) return;
    const wchar_t *cap;
    DlgItem items[256];
    int n = parse_dialog(res, &cap, items, 256);
    wchar_t t[TBUF];
    if (caption && cap && *cap && shows_template(dlg, cap)) {
        trace("Dialog.caption", cap, -1);
        if (translate("Dialog", cap, -1, 0, t, TBUF) >= 0) o_SetWindowTextW(dlg, t);
    }
    // controls are created in template order, so pair them by position (many share IDC_STATIC)
    HWND kids[256];
    int nk = 0;
    for (HWND c = GetWindow(dlg, GW_CHILD); c && nk < 256; c = GetWindow(c, GW_HWNDNEXT)) kids[nk++] = c;
    for (int i = 0; i < n; i++) {
        HWND c = items[i].index < nk ? kids[items[i].index] : NULL;
        if (!c || !shows_template(c, items[i].text)) c = GetDlgItem(dlg, items[i].id);
        if (!c || is_edit(c) || !shows_template(c, items[i].text)) continue;
        trace("Dialog", items[i].text, -1);
        if (translate("Dialog", items[i].text, -1, 0, t, TBUF) < 0) continue;
        // too wide for the control? use the short form
        RECT rc;
        GetClientRect(c, &rc);
        HDC dc = GetDC(c);
        HFONT f = (HFONT)SendMessageW(c, WM_GETFONT, 0, 0), of = f ? (HFONT)SelectObject(dc, f) : NULL;
        SIZE sz = {0, 0};
        o_GetTextExtentPoint32W(dc, t, (int)wcslen(t), &sz);
        LONG style = GetWindowLongW(c, GWL_STYLE);
        int extra = ((style & 0x0F) == BS_CHECKBOX || (style & 0x0F) == BS_AUTOCHECKBOX ||
                     (style & 0x0F) == BS_RADIOBUTTON || (style & 0x0F) == BS_AUTORADIOBUTTON) ? 18 : 2;
        char cls[16];
        GetClassNameA(c, cls, sizeof(cls));
        if (!_stricmp(cls, "Button") && (style & 0x0F) <= BS_DEFPUSHBUTTON) extra = 8;
        if (sz.cx + extra > rc.right - rc.left) {
            wchar_t t2[TBUF];
            if (translate("Dialog", items[i].text, -1, 1, t2, TBUF) >= 0) wcscpy(t, t2);
        }
        if (of) SelectObject(dc, of);
        ReleaseDC(c, dc);
        o_SetWindowTextW(c, t);
    }
}
static void translate_dialog(HWND dlg, HINSTANCE inst, LPCSTR tmpl) {
    translate_dialog_res(dlg, dialog_res(inst, (LPCWSTR)tmpl, 0), 1);
}

// ---- settings window: a property sheet; its pages are made by comctl32, so wrap each page's proc
#define MAXPAGES 16
static DLGPROC g_page_proc[MAXPAGES];
static const void *g_page_res[MAXPAGES];
static INT_PTR page_proc(int i, HWND h, UINT m, WPARAM w, LPARAM l) {
    INT_PTR r = g_page_proc[i] ? g_page_proc[i](h, m, w, l) : FALSE;
    if (m == WM_INITDIALOG) translate_dialog_res(h, g_page_res[i], 0);
    // list views that ask their owner for the text (LPSTR_TEXTCALLBACK): translate the answer
    if (m == WM_NOTIFY && l) {
        NMHDR *nh = (NMHDR *)l;
        if (nh->code == LVN_GETDISPINFOW) {
            LVITEMW *it = &((NMLVDISPINFOW *)l)->item;
            if ((it->mask & LVIF_TEXT) && it->pszText && it->cchTextMax > 1 && *it->pszText) {
                wchar_t t[TBUF];
                trace("ListView", it->pszText, -1);
                if (translate("ListView", it->pszText, -1, 0, t, TBUF) >= 0) lstrcpynW(it->pszText, t, it->cchTextMax);
            }
        } else if (nh->code == LVN_GETDISPINFOA) {
            LVITEMA *it = &((NMLVDISPINFOA *)l)->item;
            if ((it->mask & LVIF_TEXT) && it->pszText && it->cchTextMax > 1 && *it->pszText) {
                wchar_t src[TBUF], t[TBUF];
                if (MultiByteToWideChar(932, 0, it->pszText, -1, src, TBUF) > 0) {
                    trace("ListView", src, -1);
                    if (translate("ListView", src, -1, 0, t, TBUF) >= 0)
                        WideCharToMultiByte(932, 0, t, -1, it->pszText, it->cchTextMax, NULL, NULL);
                }
            }
        }
    }
    return r;
}
#define PP(i) static INT_PTR CALLBACK pp##i(HWND h, UINT m, WPARAM w, LPARAM l) { return page_proc(i, h, m, w, l); }
PP(0) PP(1) PP(2) PP(3) PP(4) PP(5) PP(6) PP(7) PP(8) PP(9) PP(10) PP(11) PP(12) PP(13) PP(14) PP(15)
static DLGPROC g_pp[MAXPAGES] = {pp0, pp1, pp2, pp3, pp4, pp5, pp6, pp7, pp8, pp9, pp10, pp11, pp12, pp13, pp14, pp15};

static wchar_t g_ps_text[MAXPAGES + 1][128];
static INT_PTR WINAPI h_PropertySheetW(LPCPROPSHEETHEADERW hdr) {
    if (!hdr || !(hdr->dwFlags & PSH_PROPSHEETPAGE) || hdr->nPages > MAXPAGES || !hdr->ppsp)
        return o_PropertySheetW(hdr);
    PROPSHEETHEADERW H;
    DWORD hs = hdr->dwSize < sizeof(H) ? hdr->dwSize : sizeof(H);
    memset(&H, 0, sizeof(H));
    memcpy(&H, hdr, hs);
    if (H.pszCaption && !IS_INTRESOURCE(H.pszCaption)) {
        trace("PropertySheet", H.pszCaption, -1);
        if (translate("PropertySheet", H.pszCaption, -1, 0, g_ps_text[MAXPAGES], 128) >= 0) H.pszCaption = g_ps_text[MAXPAGES];
    }
    static BYTE pages[MAXPAGES][256];
    const BYTE *src = (const BYTE *)hdr->ppsp;
    for (UINT i = 0; i < hdr->nPages; i++) {
        const PROPSHEETPAGEW *sp = (const PROPSHEETPAGEW *)src;
        DWORD ps = sp->dwSize;
        if (ps < PROPSHEETPAGEW_V1_SIZE || ps > 256) return o_PropertySheetW(hdr);
        memcpy(pages[i], src, ps);
        PROPSHEETPAGEW *p = (PROPSHEETPAGEW *)pages[i];
        const void *res = (p->dwFlags & PSP_DLGINDIRECT) ? (const void *)p->pResource
                                                          : dialog_res(p->hInstance, p->pszTemplate, 1);
        g_page_res[i] = res;
        g_page_proc[i] = p->pfnDlgProc;
        p->pfnDlgProc = g_pp[i];
        const wchar_t *title = NULL;
        if ((p->dwFlags & PSP_USETITLE) && p->pszTitle && !IS_INTRESOURCE(p->pszTitle)) title = p->pszTitle;
        else if (res) { DlgItem it[1]; parse_dialog(res, &title, it, 0); }
        if (title && *title) {
            trace("PropertySheet.page", title, -1);
            if (translate("PropertySheet", title, -1, 1, g_ps_text[i], 128) >= 0) {
                p->pszTitle = g_ps_text[i];
                p->dwFlags |= PSP_USETITLE;
            }
        }
        src += ps;
    }
    H.ppsp = (LPCPROPSHEETPAGEW)pages[0];
    // pages must stay contiguous with their own dwSize stride
    if (hdr->nPages > 1) {
        static BYTE packed[MAXPAGES * 256];
        BYTE *q = packed;
        for (UINT i = 0; i < hdr->nPages; i++) {
            DWORD ps = ((PROPSHEETPAGEW *)pages[i])->dwSize;
            memcpy(q, pages[i], ps);
            q += ps;
        }
        H.ppsp = (LPCPROPSHEETPAGEW)packed;
    }
    return o_PropertySheetW(&H);
}

// ---- lists, combo boxes, tabs, list views filled with SendMessage
static int has_strings(HWND h, UINT msg) {
    char c[32];
    if (!h || !GetClassNameA(h, c, sizeof(c))) return 0;
    LONG st = GetWindowLongA(h, GWL_STYLE);
    if (msg == CB_ADDSTRING || msg == CB_INSERTSTRING)
        return !(st & (CBS_OWNERDRAWFIXED | CBS_OWNERDRAWVARIABLE)) || (st & CBS_HASSTRINGS);
    if (msg == LB_ADDSTRING || msg == LB_INSERTSTRING)
        return !(st & (LBS_OWNERDRAWFIXED | LBS_OWNERDRAWVARIABLE)) || (st & LBS_HASSTRINGS);
    if (msg == WM_SETTEXT) return _stricmp(c, "Edit") != 0;
    return 1;
}

// where a message keeps its text: 0 = lParam is the string, else byte offset of pszText in the struct
static int text_slot(UINT m, LPARAM l, int *flagbit) {
    *flagbit = 0;
    switch (m) {
    case WM_SETTEXT: case CB_ADDSTRING: case CB_INSERTSTRING: case LB_ADDSTRING: case LB_INSERTSTRING: return 0;
    case LVM_INSERTITEMA: case LVM_SETITEMA: case LVM_INSERTITEMW: case LVM_SETITEMW: *flagbit = LVIF_TEXT; return 20;
    case LVM_SETITEMTEXTA: case LVM_SETITEMTEXTW: return 20;
    case LVM_INSERTCOLUMNA: case LVM_SETCOLUMNA: case LVM_INSERTCOLUMNW: case LVM_SETCOLUMNW: *flagbit = LVCF_TEXT; return 12;
    case TCM_INSERTITEMA: case TCM_SETITEMA: case TCM_INSERTITEMW: case TCM_SETITEMW: *flagbit = TCIF_TEXT; return 12;
    }
    (void)l;
    return -1;
}
static int is_wide_msg(UINT m) {
    return m == LVM_INSERTITEMW || m == LVM_SETITEMW || m == LVM_SETITEMTEXTW || m == LVM_INSERTCOLUMNW ||
           m == LVM_SETCOLUMNW || m == TCM_INSERTITEMW || m == TCM_SETITEMW;
}

// translate the text of message m; returns the new lParam (or the old one)
static LPARAM msg_text(HWND h, UINT m, LPARAM l, int wide_api, BYTE *copy, wchar_t *tw, char *ta) {
    int flag, slot = text_slot(m, l, &flag);
    if (slot < 0 || !l || !has_strings(h, m)) return l;
    int wide = wide_api || is_wide_msg(m);
    void *txt = slot ? *(void **)((BYTE *)l + slot) : (void *)l;
    if (slot && flag && !(*(UINT *)l & flag)) return l;
    if (!txt || txt == (void *)LPSTR_TEXTCALLBACKA) return l;
    wchar_t b[TBUF];
    const wchar_t *sw = (const wchar_t *)txt;
    if (!wide) { if (sjis_to_w((const char *)txt, b, TBUF) <= 0) return l; sw = b; }
    trace("SendMessage", sw, -1);
    if (translate("SendMessage", sw, -1, slot != 0 || m != WM_SETTEXT, tw, TBUF) < 0) return l;
    void *nt = tw;
    if (!wide) nt = w_to_sjis(tw, ta, TBUF * 2);
    if (!slot) return (LPARAM)nt;
    memcpy(copy, (void *)l, 64);
    *(void **)(copy + slot) = nt;
    return (LPARAM)copy;
}

static LRESULT WINAPI h_SendMessageA(HWND h, UINT m, WPARAM w, LPARAM l) {
    BYTE copy[64]; wchar_t tw[TBUF]; char ta[TBUF * 2];
    return o_SendMessageA(h, m, w, msg_text(h, m, l, 0, copy, tw, ta));
}
static LRESULT WINAPI h_SendMessageW(HWND h, UINT m, WPARAM w, LPARAM l) {
    BYTE copy[64]; wchar_t tw[TBUF]; char ta[TBUF * 2];
    return o_SendMessageW(h, m, w, msg_text(h, m, l, 1, copy, tw, ta));
}
static LRESULT WINAPI h_SendDlgItemMessageA(HWND d, int id, UINT m, WPARAM w, LPARAM l) {
    BYTE copy[64]; wchar_t tw[TBUF]; char ta[TBUF * 2];
    return o_SendDlgItemMessageA(d, id, m, w, msg_text(GetDlgItem(d, id), m, l, 0, copy, tw, ta));
}
static LRESULT WINAPI h_SendDlgItemMessageW(HWND d, int id, UINT m, WPARAM w, LPARAM l) {
    BYTE copy[64]; wchar_t tw[TBUF]; char ta[TBUF * 2];
    return o_SendDlgItemMessageW(d, id, m, w, msg_text(GetDlgItem(d, id), m, l, 1, copy, tw, ta));
}

// ---- the lobby's left panel is an embedded Internet Explorer; the game writes HTML into it
static BSTR WINAPI h_SysAllocString(const OLECHAR *s) {
    if (!s || !wcschr(s, L'<')) return o_SysAllocString(s);
    int n = (int)wcslen(s);
    if (n > 200000 || !has_jp(s, n)) return o_SysAllocString(s);
    int cap = n * 3 + 1024;
    wchar_t *out = (wchar_t *)malloc(cap * sizeof(wchar_t));
    if (!out) return o_SysAllocString(s);
    int o = 0, i = 0, any = 0;
    while (i < n) {
        if (s[i] == L'<') {                                          // tag (and script/style bodies stay as is)
            int j = i;
            while (j < n && s[j] != L'>') j++;
            if (j < n) j++;
            if (o + (j - i) >= cap) break;
            wmemcpy(out + o, s + i, j - i); o += j - i;
            i = j;
            continue;
        }
        int j = i;
        while (j < n && s[j] != L'<') j++;
        wchar_t t[TBUF];
        int tn = -1;
        if (has_jp(s + i, j - i) && j - i < 1500) {
            trace("HTML", s + i, j - i);
            tn = translate("HTML", s + i, j - i, 0, t, TBUF);
        }
        if (tn >= 0 && o + tn < cap) { wmemcpy(out + o, t, tn); o += tn; any = 1; }
        else if (o + (j - i) < cap) { wmemcpy(out + o, s + i, j - i); o += j - i; }
        i = j;
    }
    out[o] = 0;
    BSTR r = any && i >= n ? o_SysAllocString(out) : o_SysAllocString(s);
    free(out);
    return r;
}

static __thread HINSTANCE t_dlg_inst;
static __thread LPCSTR t_dlg_tmpl;
static __thread HHOOK t_cbt;
static __thread HWND t_dlg_done;

static LRESULT CALLBACK cbt_proc(int code, WPARAM wp, LPARAM lp) {
    if (code == HCBT_ACTIVATE && t_dlg_tmpl && (HWND)wp != t_dlg_done) {
        char cls[16];
        if (GetClassNameA((HWND)wp, cls, sizeof(cls)) && !strcmp(cls, "#32770")) {
            t_dlg_done = (HWND)wp;
            translate_dialog((HWND)wp, t_dlg_inst, t_dlg_tmpl);
        }
    }
    return CallNextHookEx(t_cbt, code, wp, lp);
}

static INT_PTR WINAPI h_DialogBoxParamA(HINSTANCE inst, LPCSTR tmpl, HWND par, DLGPROC proc, LPARAM lp) {
    HINSTANCE pi = t_dlg_inst; LPCSTR pt = t_dlg_tmpl; HHOOK ph = t_cbt; HWND pd = t_dlg_done;
    t_dlg_inst = inst; t_dlg_tmpl = tmpl; t_dlg_done = NULL;
    t_cbt = SetWindowsHookExA(WH_CBT, cbt_proc, NULL, GetCurrentThreadId());
    INT_PTR r = o_DialogBoxParamA(inst, tmpl, par, proc, lp);
    if (t_cbt) UnhookWindowsHookEx(t_cbt);
    t_dlg_inst = pi; t_dlg_tmpl = pt; t_cbt = ph; t_dlg_done = pd;
    return r;
}
static HWND WINAPI h_CreateDialogParamA(HINSTANCE inst, LPCSTR tmpl, HWND par, DLGPROC proc, LPARAM lp) {
    HWND h = o_CreateDialogParamA(inst, tmpl, par, proc, lp);
    if (h) translate_dialog(h, inst, tmpl);
    return h;
}

// =====================================================================================
// web panels (Internet Explorer_Server): pages come from tenhou.net, so translate their DOM
// text nodes after they load. Runs on the UI thread, from the game's own GetMessage loop.
// =====================================================================================
static const IID IID_IHTMLDocument2_ = {0x332c4425, 0x26cb, 0x11d0, {0xb4, 0x83, 0x00, 0xc0, 0x4f, 0xd9, 0x01, 0x19}};
static const IID IID_IHTMLDOMNode_ = {0x3050f5da, 0x98b5, 0x11cf, {0xbb, 0x82, 0x00, 0xaa, 0x00, 0xbd, 0xce, 0x0b}};
static const IID IID_IHTMLDOMChildrenCollection_ = {0x3050f5ab, 0x98b5, 0x11cf, {0xbb, 0x82, 0x00, 0xaa, 0x00, 0xbd, 0xce, 0x0b}};
typedef HRESULT (WINAPI *ObjectFromLresult_t)(LRESULT, REFIID, WPARAM, void **);
static ObjectFromLresult_t p_ObjectFromLresult;
static UINT g_html_msg;
static BOOL (WINAPI *o_GetMessageA)(LPMSG, HWND, UINT, UINT);

static int dom_walk(IHTMLDOMNode *node, int depth) {
    int changed = 0;
    long type = 0;
    if (depth > 60) return 0;
    if (FAILED(IHTMLDOMNode_get_nodeType(node, &type))) return 0;
    if (type == 3) {
        VARIANT v;
        VariantInit(&v);
        if (SUCCEEDED(IHTMLDOMNode_get_nodeValue(node, &v)) && v.vt == VT_BSTR && v.bstrVal) {
            int n = SysStringLen(v.bstrVal);
            if (n && n < 1500 && has_jp(v.bstrVal, n)) {
                wchar_t t[TBUF];
                trace("Web", v.bstrVal, n);
                int m = translate("Web", v.bstrVal, n, 0, t, TBUF);
                if (m >= 0) {
                    VARIANT nv;
                    nv.vt = VT_BSTR;
                    nv.bstrVal = SysAllocStringLen(t, m);
                    if (SUCCEEDED(IHTMLDOMNode_put_nodeValue(node, nv))) changed++;
                    SysFreeString(nv.bstrVal);
                }
            }
        }
        VariantClear(&v);
        return changed;
    }
    if (type != 1) return 0;
    IDispatch *kd = NULL;
    if (FAILED(IHTMLDOMNode_get_childNodes(node, &kd)) || !kd) return 0;
    IHTMLDOMChildrenCollection *kids = NULL;
    if (SUCCEEDED(IDispatch_QueryInterface(kd, &IID_IHTMLDOMChildrenCollection_, (void **)&kids)) && kids) {
        long n = 0;
        IHTMLDOMChildrenCollection_get_length(kids, &n);
        for (long i = 0; i < n && i < 5000; i++) {
            IDispatch *cd = NULL;
            if (FAILED(IHTMLDOMChildrenCollection_item(kids, i, &cd)) || !cd) continue;
            IHTMLDOMNode *c = NULL;
            if (SUCCEEDED(IDispatch_QueryInterface(cd, &IID_IHTMLDOMNode_, (void **)&c)) && c) {
                changed += dom_walk(c, depth + 1);
                IHTMLDOMNode_Release(c);
            }
            IDispatch_Release(cd);
        }
        IHTMLDOMChildrenCollection_Release(kids);
    }
    IDispatch_Release(kd);
    return changed;
}

static void translate_web(HWND ie) {
    DWORD_PTR lr = 0;
    if (!SendMessageTimeoutW(ie, g_html_msg, 0, 0, SMTO_ABORTIFHUNG, 500, &lr) || !lr) return;
    IHTMLDocument2 *doc = NULL;
    if (FAILED(p_ObjectFromLresult((LRESULT)lr, &IID_IHTMLDocument2_, 0, (void **)&doc)) || !doc) return;
    BSTR rs = NULL;
    IHTMLDocument2_get_readyState(doc, &rs);
    int ready = rs && (!wcscmp(rs, L"complete") || !wcscmp(rs, L"interactive"));
    if (rs) SysFreeString(rs);
    IHTMLElement *body = NULL;
    if (ready && SUCCEEDED(IHTMLDocument2_get_body(doc, &body)) && body) {
        IHTMLDOMNode *bn = NULL;
        if (SUCCEEDED(IHTMLElement_QueryInterface(body, &IID_IHTMLDOMNode_, (void **)&bn)) && bn) {
            dom_walk(bn, 0);
            IHTMLDOMNode_Release(bn);
        }
        IHTMLElement_Release(body);
    }
    IHTMLDocument2_Release(doc);
}

static BOOL CALLBACK find_ie(HWND h, LPARAM lp) {
    char c[64];
    (void)lp;
    if (GetClassNameA(h, c, sizeof(c)) && !strcmp(c, "Internet Explorer_Server") && IsWindowVisible(h)) translate_web(h);
    return TRUE;
}
static BOOL CALLBACK find_tops(HWND h, LPARAM lp) {
    DWORD pid = 0;
    GetWindowThreadProcessId(h, &pid);
    if (pid == GetCurrentProcessId() && IsWindowVisible(h)) EnumChildWindows(h, find_ie, lp);
    return TRUE;
}

static BOOL WINAPI h_GetMessageA(LPMSG m, HWND h, UINT a, UINT b) {
    BOOL r = o_GetMessageA(m, h, a, b);
    static DWORD last;
    DWORD now = GetTickCount();
    if (now - last > 700) {
        last = now;
        if (!p_ObjectFromLresult) {
            HMODULE acc = LoadLibraryA("oleacc.dll");
            p_ObjectFromLresult = acc ? (ObjectFromLresult_t)GetProcAddress(acc, "ObjectFromLresult") : NULL;
            g_html_msg = RegisterWindowMessageA("WM_HTML_GETOBJECT");
        }
        if (p_ObjectFromLresult) EnumWindows(find_tops, 0);
    }
    return r;
}

// =====================================================================================
// table pictures: the call buttons, toggles, yaku names and rule labels are pictures in
// _res2.dat; make_res2_en.py writes _res2_en.dat with English pictures, and the game reads that.
// =====================================================================================
static HANDLE WINAPI h_CreateFileA(LPCSTR name, DWORD acc, DWORD share, LPSECURITY_ATTRIBUTES sa, DWORD disp,
                                   DWORD flags, HANDLE tmpl) {
    if (name && !(acc & GENERIC_WRITE) && disp == OPEN_EXISTING) {
        const char *b = strrchr(name, '\\');
        const char *b2 = strrchr(name, '/');
        if (b2 > b) b = b2;
        b = b ? b + 1 : name;
        if (g_trace && strstr(name, ".dat")) {
            wchar_t info[400];
            _snwprintf(info, 400, L"%hs acc=%lx share=%lx disp=%lu flags=%lx caller=%p \u00b7", name, acc, share, disp,
                       flags, __builtin_return_address(0));
            info[399] = 0;
            EnterCriticalSection(&g_cs);
            append_line(L"tenhou_en_log.txt", "CreateFileA", info, -1);
            LeaveCriticalSection(&g_cs);
        }
        // the update check hashes the file (opened with share=READ); the loader reads it through the
        // C runtime (share=READ|WRITE): only the loader gets the English pictures, so the md5 still matches
        if (!_stricmp(b, "_res2.dat") && (share & FILE_SHARE_WRITE)) {
            char en[MAX_PATH * 2];
            int n = (int)(b - name);
            if (n < MAX_PATH) {
                memcpy(en, name, n);
                strcpy(en + n, "_res2_en.dat");
                if (GetFileAttributesA(en) != INVALID_FILE_ATTRIBUTES) {
                    HANDLE h = o_CreateFileA(en, acc, share, sa, disp, flags, tmpl);
                    if (h != INVALID_HANDLE_VALUE) return h;
                }
            }
        }
    }
    return o_CreateFileA(name, acc, share, sa, disp, flags, tmpl);
}

// =====================================================================================
// table picture: F9 saves the frame the game is about to show (to learn the table labels)
// =====================================================================================
static int g_frame_no;
static int g_f9_down;

static void dump_dc_bitmap(HDC src, int w, int h) {
    HBITMAP bmp = (HBITMAP)GetCurrentObject(src, OBJ_BITMAP);
    if (!bmp || w <= 0 || h <= 0 || w > 8000 || h > 8000) return;
    BITMAPINFO bi;
    memset(&bi, 0, sizeof(bi));
    bi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bi.bmiHeader.biWidth = w;
    bi.bmiHeader.biHeight = h;
    bi.bmiHeader.biPlanes = 1;
    bi.bmiHeader.biBitCount = 24;
    int stride = ((w * 3) + 3) & ~3;
    BYTE *bits = (BYTE *)malloc((size_t)stride * h);
    if (!bits) return;
    if (GetDIBits(src, bmp, 0, h, bits, &bi, DIB_RGB_COLORS)) {
        wchar_t dir[MAX_PATH], p[MAX_PATH];
        _snwprintf(dir, MAX_PATH, L"%ls\\tenhou_frames", g_dir);
        dir[MAX_PATH - 1] = 0;
        CreateDirectoryW(dir, NULL);
        _snwprintf(p, MAX_PATH, L"%ls\\frame_%03d.bmp", dir, ++g_frame_no);
        p[MAX_PATH - 1] = 0;
        FILE *f = _wfopen(p, L"wb");
        if (f) {
            BITMAPFILEHEADER fh;
            memset(&fh, 0, sizeof(fh));
            fh.bfType = 0x4d42;
            fh.bfOffBits = sizeof(fh) + sizeof(BITMAPINFOHEADER);
            fh.bfSize = fh.bfOffBits + stride * h;
            fwrite(&fh, sizeof(fh), 1, f);
            fwrite(&bi.bmiHeader, sizeof(BITMAPINFOHEADER), 1, f);
            fwrite(bits, (size_t)stride * h, 1, f);
            fclose(f);
        }
    }
    free(bits);
}

static BOOL WINAPI h_BitBlt(HDC d, int x, int y, int w, int h, HDC s, int x1, int y1, DWORD rop) {
    if (s && w * h > 300000) {
        int down = (GetAsyncKeyState(VK_F9) & 0x8000) != 0;
        if (down && !g_f9_down) dump_dc_bitmap(s, x1 + w, y1 + h);
        g_f9_down = down;
    }
    return o_BitBlt(d, x, y, w, h, s, x1, y1, rop);
}

// =====================================================================================
// import table patching
// =====================================================================================
typedef struct { const char *dll; const char *name; void *hook; void **orig; } Hook;
static Hook g_hooks[] = {
    {"gdiplus.dll", "GdipDrawString", h_GdipDrawString, (void **)&o_GdipDrawString},
    {"gdiplus.dll", "GdipAddPathString", h_GdipAddPathString, (void **)&o_GdipAddPathString},
    {"gdiplus.dll", "GdipMeasureString", h_GdipMeasureString, (void **)&o_GdipMeasureString},
    {"gdi32.dll", "TextOutW", h_TextOutW, (void **)&o_TextOutW},
    {"gdi32.dll", "GetTextExtentPoint32W", h_GetTextExtentPoint32W, (void **)&o_GetTextExtentPoint32W},
    {"gdi32.dll", "BitBlt", h_BitBlt, (void **)&o_BitBlt},
    {"user32.dll", "DrawTextW", h_DrawTextW, (void **)&o_DrawTextW},
    {"user32.dll", "SetWindowTextA", h_SetWindowTextA, (void **)&o_SetWindowTextA},
    {"user32.dll", "CreateWindowExA", h_CreateWindowExA, (void **)&o_CreateWindowExA},
    {"user32.dll", "SetDlgItemTextA", h_SetDlgItemTextA, (void **)&o_SetDlgItemTextA},
    {"user32.dll", "SetDlgItemTextW", h_SetDlgItemTextW, (void **)&o_SetDlgItemTextW},
    {"user32.dll", "AppendMenuA", h_AppendMenuA, (void **)&o_AppendMenuA},
    {"user32.dll", "AppendMenuW", h_AppendMenuW, (void **)&o_AppendMenuW},
    {"user32.dll", "TrackPopupMenuEx", h_TrackPopupMenuEx, (void **)&o_TrackPopupMenuEx},
    {"user32.dll", "MessageBoxA", h_MessageBoxA, (void **)&o_MessageBoxA},
    {"user32.dll", "MessageBoxW", h_MessageBoxW, (void **)&o_MessageBoxW},
    {"user32.dll", "DialogBoxParamA", h_DialogBoxParamA, (void **)&o_DialogBoxParamA},
    {"user32.dll", "CreateDialogParamA", h_CreateDialogParamA, (void **)&o_CreateDialogParamA},
    {"user32.dll", "SendMessageA", h_SendMessageA, (void **)&o_SendMessageA},
    {"kernel32.dll", "CreateFileA", h_CreateFileA, (void **)&o_CreateFileA},
    {"user32.dll", "GetMessageA", h_GetMessageA, (void **)&o_GetMessageA},
    {"user32.dll", "SendMessageW", h_SendMessageW, (void **)&o_SendMessageW},
    {"user32.dll", "SendDlgItemMessageA", h_SendDlgItemMessageA, (void **)&o_SendDlgItemMessageA},
    {"user32.dll", "SendDlgItemMessageW", h_SendDlgItemMessageW, (void **)&o_SendDlgItemMessageW},
    {"comctl32.dll", "PropertySheetW", h_PropertySheetW, (void **)&o_PropertySheetW},
    {"oleaut32.dll", "#2", h_SysAllocString, (void **)&o_SysAllocString},
    {"oleaut32.dll", "SysAllocString", h_SysAllocString, (void **)&o_SysAllocString},
};
#define NHOOKS (sizeof(g_hooks) / sizeof(g_hooks[0]))

static int patch_module(HMODULE mod) {
    BYTE *base = (BYTE *)mod;
    IMAGE_DOS_HEADER *dos = (IMAGE_DOS_HEADER *)base;
    IMAGE_NT_HEADERS *nt = (IMAGE_NT_HEADERS *)(base + dos->e_lfanew);
    IMAGE_DATA_DIRECTORY dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!dir.VirtualAddress) return 0;
    int patched = 0;
    for (IMAGE_IMPORT_DESCRIPTOR *d = (IMAGE_IMPORT_DESCRIPTOR *)(base + dir.VirtualAddress); d->Name; d++) {
        const char *dll = (const char *)(base + d->Name);
        if (!d->OriginalFirstThunk) continue;
        IMAGE_THUNK_DATA *names = (IMAGE_THUNK_DATA *)(base + d->OriginalFirstThunk);
        IMAGE_THUNK_DATA *iat = (IMAGE_THUNK_DATA *)(base + d->FirstThunk);
        for (; names->u1.AddressOfData; names++, iat++) {
            char ordname[16];
            const char *fn;
            if (IMAGE_SNAP_BY_ORDINAL(names->u1.Ordinal)) {
                wsprintfA(ordname, "#%u", (unsigned)IMAGE_ORDINAL(names->u1.Ordinal));
                fn = ordname;
            } else fn = (const char *)((IMAGE_IMPORT_BY_NAME *)(base + names->u1.AddressOfData))->Name;
            for (unsigned k = 0; k < NHOOKS; k++) {
                if (_stricmp(dll, g_hooks[k].dll) || strcmp(fn, g_hooks[k].name)) continue;
                void *cur = (void *)iat->u1.Function;
                if (cur == g_hooks[k].hook) break;
                if (!*g_hooks[k].orig) *g_hooks[k].orig = cur;
                DWORD old;
                if (VirtualProtect(&iat->u1.Function, sizeof(void *), PAGE_READWRITE, &old)) {
                    iat->u1.Function = (ULONG_PTR)g_hooks[k].hook;
                    VirtualProtect(&iat->u1.Function, sizeof(void *), old, &old);
                    patched++;
                }
                break;
            }
        }
    }
    return patched;
}

static void fill_missing_originals(void) {
    // hooks call these even when the game itself doesn't import them
    HMODULE u = GetModuleHandleA("user32.dll"), g = GetModuleHandleA("gdi32.dll");
    if (!o_AppendMenuW) o_AppendMenuW = (void *)GetProcAddress(u, "AppendMenuW");
    if (!o_MessageBoxW) o_MessageBoxW = (void *)GetProcAddress(u, "MessageBoxW");
    if (!o_SetWindowTextA) o_SetWindowTextA = (void *)GetProcAddress(u, "SetWindowTextA");
    if (!o_SetWindowTextW) o_SetWindowTextW = (void *)GetProcAddress(u, "SetWindowTextW");
    if (!o_GetTextExtentPoint32W) o_GetTextExtentPoint32W = (void *)GetProcAddress(g, "GetTextExtentPoint32W");
}

static void setup(HINSTANCE inst) {
    InitializeCriticalSection(&g_cs);
    if (inst) {
        GetModuleFileNameW(inst, g_dir, MAX_PATH);
        wchar_t *sl = wcsrchr(g_dir, L'\\');
        if (sl) *sl = 0;
    }
    wchar_t p[MAX_PATH], ev[8];
    g_trace = GetEnvironmentVariableW(L"TENHOU_EN_TRACE", ev, 8) > 0;
    _snwprintf(p, MAX_PATH, L"%ls\\tenhou_en_trace.on", g_dir);   // the launcher doesn't pass our env along
    p[MAX_PATH - 1] = 0;
    if (GetFileAttributesW(p) != INVALID_FILE_ATTRIBUTES) g_trace = 1;
    p_norm = (NormalizeString_t)GetProcAddress(GetModuleHandleA("kernel32.dll"), "NormalizeString");
    load_table();
}

#ifndef TENHOU_EN_TEST
BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID res) {
    (void)res;
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(inst);
        proxy_init();
        wchar_t exe[MAX_PATH];
        GetModuleFileNameW(NULL, exe, MAX_PATH);
        const wchar_t *bn = wcsrchr(exe, L'\\');
        bn = bn ? bn + 1 : exe;
        if (_wcsicmp(bn, L"tenhou.exe") == 0) {
            setup(inst);
            patch_module(GetModuleHandleW(NULL));
            fill_missing_originals();
            CreateMutexA(NULL, FALSE, "TenhouEnglishPatchActive");
        }
    }
    return TRUE;
}
#endif
