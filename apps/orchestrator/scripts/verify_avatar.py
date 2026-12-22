"""Photograph a game's player avatar on a connected Quest, pose by pose.

    python apps/orchestrator/scripts/verify_avatar.py <project_id> [--no-install] [--only id,id]

Installs the project's APK, runs it with ``debug.ptv.verify_avatar`` and takes a
Quest screenshot at every pose the engine announces: palms down / thumb-up / up,
every stage of a finger curl, each button on its own, reaching, a held weapon,
walking, running and tracking lost (see engine/runtime/src/core/AvatarVerifier.h).
Nobody has to wear the headset or hold the controllers.

Shots, a contact sheet and the log land in
``projects/<id>/logs/runtime/avatar_<time>/``. Costs nothing.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "apps" / "orchestrator"))

from ptv_orchestrator.quest_ids import quest_package_name  # noqa: E402
from ptv_orchestrator.settings import get_settings  # noqa: E402
from ptv_orchestrator.storage import ProjectStore  # noqa: E402

SHOTS = "/sdcard/Oculus/Screenshots/"
PROPS = ("verify", "verify_flow", "verify_weapons", "verify_textures", "verify_interactions",
         "verify_avatar")
POSE = re.compile(r"avatar: pose id=(\S+) index=(\d+) of=(\d+)(.*)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("project_id")
    ap.add_argument("--no-install", action="store_true", help="the APK is already on the headset")
    ap.add_argument("--only", default="", help="comma-separated pose ids to photograph")
    args = ap.parse_args()
    only = {p for p in args.only.split(",") if p}

    s = get_settings()
    store = ProjectStore(s.projects_dir)
    state = store.load_state(args.project_id)
    package = quest_package_name(s.android_package_prefix, args.project_id)
    adb_path = s.adb_path or "adb"

    def adb(*cmd: str, timeout: float = 60) -> str:
        p = subprocess.run([str(adb_path), *cmd], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return (p.stdout or "") + (p.stderr or "")

    if "\tdevice" not in adb("devices"):
        print("no Quest is connected")
        return 1
    out = store.dir_for(args.project_id) / "logs" / "runtime" / f"avatar_{time.strftime('%Y%m%d-%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)

    if not args.no_install:
        apk = Path(state.latest_build_apk or "")
        if not apk.is_file():
            print("this project has no APK; build it first")
            return 1
        result = adb("install", "-r", str(apk), timeout=600)
        if "Success" not in result:
            print(result.strip()[-400:])
            return 1

    guardian = adb("shell", "getprop", "debug.oculus.guardian_pause").strip() or "0"
    log_path = out / "avatar.log"
    taken: list[tuple[str, Path]] = []
    logcat = None
    try:
        adb("shell", "setprop", "debug.oculus.guardian_pause", "1")
        adb("shell", "am", "broadcast", "-a", "com.oculus.vrpowermanager.prox_close")
        for p in PROPS:
            adb("shell", "setprop", f"debug.ptv.{p}", "1" if p in ("verify", "verify_avatar") else "0")
        adb("shell", "am", "force-stop", package)
        adb("logcat", "-c")
        log = log_path.open("w", encoding="utf-8")
        logcat = subprocess.Popen([str(adb_path), "logcat", "-v", "time", "-s", "ptv:*"],
                                  stdout=log, stderr=subprocess.DEVNULL)
        for attempt in range(4):
            time.sleep(4)
            adb("shell", "am", "start", "-n", f"{package}/android.app.NativeActivity")
            time.sleep(6)
            if adb("shell", "pidof", package).strip():
                break
        else:
            print("the game did not start")
            return 1

        seen: set[str] = set()
        deadline = time.time() + 420
        while time.time() < deadline:
            time.sleep(0.3)
            text = log_path.read_text(encoding="utf-8", errors="replace")
            for m in POSE.finditer(text):
                name = m.group(1)
                if name in seen:
                    continue
                seen.add(name)
                print(f"{int(m.group(2)) + 1:2d}/{m.group(3)} {name}{m.group(4).rstrip()}", flush=True)
                if only and name not in only:
                    continue
                before = set(adb("shell", "ls", SHOTS).split())
                adb("shell", "am", "startservice", "-n",
                    "com.oculus.metacam/.capture.CaptureService", "-a", "TAKE_SCREENSHOT")
                for _ in range(12):
                    time.sleep(0.4)
                    fresh = [f for f in adb("shell", "ls", SHOTS).split()
                             if f not in before and package in f]
                    if fresh:
                        local = out / f"{len(taken):02d}_{name}.jpg"
                        adb("pull", SHOTS + sorted(fresh)[-1], str(local))
                        adb("shell", "rm", SHOTS + sorted(fresh)[-1])
                        if local.is_file():
                            taken.append((name, local))
                        break
                else:
                    print(f"      (no screenshot for {name})")
            if "avatar: done" in text:
                break
            if not adb("shell", "pidof", package).strip():
                print("the game exited")
                break
    finally:
        if logcat is not None:
            logcat.terminate()
        for p in PROPS:
            adb("shell", "setprop", f"debug.ptv.{p}", "0")
        adb("shell", "am", "force-stop", package)
        adb("shell", "am", "broadcast", "-a", "com.oculus.vrpowermanager.automation_disable")
        adb("shell", "setprop", "debug.oculus.guardian_pause", guardian)

    problems = [ln for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if "[error]" in ln or "jumped" in ln or "[critical]" in ln]
    for ln in problems[:10]:
        print("LOG", ln[-200:])
    sheet = contact_sheet(taken, out / "sheet.jpg")
    print(f"{len(taken)} screenshot(s) in {out}" + (f"; contact sheet {sheet}" if sheet else ""))
    return 0 if taken else 1


def contact_sheet(taken: list[tuple[str, Path]], path: Path, columns: int = 7) -> Path | None:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    if not taken:
        return None
    w, h = 360, 360
    rows = (len(taken) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * w, rows * h))
    for i, (name, file) in enumerate(taken):
        img = Image.open(file).convert("RGB")
        img.thumbnail((w, h))
        x, y = (i % columns) * w, (i // columns) * h
        sheet.paste(img, (x + (w - img.width) // 2, y + (h - img.height) // 2))
        ImageDraw.Draw(sheet).text((x + 6, y + 4), name, fill=(255, 40, 40))
    sheet.save(path, quality=90)
    return path


if __name__ == "__main__":
    raise SystemExit(main())
