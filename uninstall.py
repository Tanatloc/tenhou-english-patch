"""Remove the English patch from the Tenhou game folder (python uninstall.py). Restart Tenhou afterwards."""
import glob
import os

GAME = os.path.join(os.environ["LOCALAPPDATA"], "C-EGG", "tenhou", "130")
FILES = ["msacm32.dll", "tenhou_en.tsv", "tenhou_en_trace.on", "_res2_en.dat"]


def main():
    for name in FILES + [os.path.basename(p) for p in glob.glob(os.path.join(GAME, "msacm32_prev*.dll"))]:
        p = os.path.join(GAME, name)
        if not os.path.exists(p):
            continue
        try:
            os.remove(p)
        except OSError:                                   # in use by the running game: move it aside
            os.replace(p, p + ".remove")
            print(f"{name} is in use; it stops working after Tenhou restarts ({name}.remove can be deleted then)")
    print("English patch removed. Logs (tenhou_*.log/txt) were kept.")


if __name__ == "__main__":
    main()
