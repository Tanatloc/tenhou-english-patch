"""Install the English patch into the Tenhou Windows client (python install.py).

Copies patch\\msacm32.dll and tenhou_en.tsv next to tenhou.exe and generates English table
pictures (_res2_en.dat) from your own copy of the game's _res2.dat.
Use --rebuild to regenerate tenhou_en.tsv from woorden.txt first (developers only).
Works while the game runs: the new DLL is used on the next start."""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GAME = os.path.join(os.environ["LOCALAPPDATA"], "C-EGG", "tenhou", "130")


def main():
    if not os.path.exists(os.path.join(GAME, "tenhou.exe")):
        sys.exit(f"tenhou.exe not found in {GAME}. Install and start Tenhou once first.")
    if "--rebuild" in sys.argv:
        subprocess.check_call([sys.executable, os.path.join(HERE, "build_strings.py")])
    shutil.copy(os.path.join(HERE, "tenhou_en.tsv"), os.path.join(GAME, "tenhou_en.tsv"))
    try:
        subprocess.check_call([sys.executable, os.path.join(HERE, "make_res2_en.py")])  # English table pictures
    except Exception as e:  # menus and dialogs still work without them
        print(f"Could not make the English table pictures ({e}); run: pip install numpy pillow")
    dst = os.path.join(GAME, "msacm32.dll")
    if os.path.exists(dst):
        old = os.path.join(GAME, "msacm32_prev.dll")
        try:
            if os.path.exists(old):
                os.remove(old)
        except OSError:
            old = os.path.join(GAME, f"msacm32_prev{os.getpid()}.dll")
        os.replace(dst, old)
    shutil.copy(os.path.join(HERE, "patch", "msacm32.dll"), dst)
    print("English patch installed. Restart Tenhou to use it.")


if __name__ == "__main__":
    main()
