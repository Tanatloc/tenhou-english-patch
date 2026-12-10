// Test harness: runs the DLL's translation engine on texts from a file (UTF-8, one per line)
// and prints "input => output". Build: zig cc -target x86-windows-gnu -DTENHOU_EN_TEST test_translate.c
#define TENHOU_EN_TEST
#include "tenhou_en.c"
void proxy_init(void) {}

int main(int argc, char **argv) {
    if (argc < 3) return 1;
    MultiByteToWideChar(CP_UTF8, 0, argv[1], -1, g_dir, MAX_PATH);   // folder with tenhou_en.tsv
    setup(NULL);
    MultiByteToWideChar(CP_UTF8, 0, argv[1], -1, g_dir, MAX_PATH);
    FILE *f = fopen(argv[2], "rb");
    if (!f) return 2;
    printf("%d entries, norm=%p\n", g_count, (void *)p_norm);
    char line[4096];
    while (fgets(line, sizeof(line), f)) {
        line[strcspn(line, "\r\n")] = 0;
        if (!*line) continue;
        wchar_t w[4096], t[4096];
        MultiByteToWideChar(CP_UTF8, 0, line, -1, w, 4096);
        for (wchar_t *c = w; *c; c++) if (*c == L'\\' && c[1] == L'n') { c[0] = L'\r'; c[1] = L'\n'; }
        int shortf = line[0] == '!';
        int m = translate("test", w + shortf, -1, shortf, t, 4096);
        char o[8192];
        WideCharToMultiByte(CP_UTF8, 0, m >= 0 ? t : L"(none)", -1, o, sizeof(o), NULL, NULL);
        printf("%s => %s\n", line, o);
    }
    return 0;
}
