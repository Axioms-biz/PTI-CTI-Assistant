import os
import subprocess
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parent
os.chdir(root)
name = "PTI CTI Assistant.exe"
assets = ["startup.frames", "instruments.frames", "pt-mint.png", "pt-ink.png"]

def snapshot():
    return {p: p.stat().st_mtime_ns for p in root.iterdir() if p.suffix in (".py", ".png", ".frames", ".ico", ".txt", ".pyw") and p.is_file()}

def build():
    command = [sys.executable, "-m", "PyInstaller", "--onefile", "--windowed", "--noconfirm", "--log-level", "WARN", "--icon", str(root / "PTI.ico"), "--name", name[:-4], "--specpath", "build", "--distpath", "build/dist"]
    for asset in assets:
        command.extend(["--add-data", str(root / asset) + os.pathsep + "."])
    subprocess.run(command + ["pti_cti_assistant.py"], check=True)
    for attempt in range(300):
        try:
            (root / "build" / "dist" / name).replace(root / name)
            print("Updated", name, flush=True)
            return
        except PermissionError:
            if not attempt:
                print("Waiting for the open application to close", flush=True)
            time.sleep(1)
    raise PermissionError(name)

watch = "--watch" in sys.argv
previous = None
while True:
    current = snapshot()
    if previous != current:
        time.sleep(.8)
        if current != snapshot():
            continue
        previous = current
        try:
            build()
        except (OSError, subprocess.CalledProcessError) as error:
            if not watch:
                raise
            print(error, flush=True)
    if not watch:
        break
    time.sleep(1)
