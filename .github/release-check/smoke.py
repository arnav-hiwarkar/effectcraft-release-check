#!/usr/bin/env python3
"""Release smoke test: drive a packaged EffectCraft over its control channel.

Usage: smoke.py <work-dir> <launch-prefix...> -- <effectcraft executable>

Launch, create a comp, add a solid, apply two effects, render a frame, save, close, reopen,
check the effects and pixels survived, export a PNG sequence and an MP4, screenshot, quit.
Writes <work-dir>/report.json and a Markdown table to $GITHUB_STEP_SUMMARY. Exits 1 on any
failed step, a crash, or a panic in the app's output or session log.
"""

import hashlib
import json
import os
import pathlib
import socket
import subprocess
import sys
import time

PORT = 9877
FRAMES = 24


class Failed(Exception):
    pass


class Control:
    def __init__(self, proc, timeout):
        deadline = time.time() + timeout
        while True:
            if proc.poll() is not None:
                raise Failed(f"app exited with {proc.returncode} before the control port opened")
            try:
                self.sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
                break
            except OSError:
                if time.time() > deadline:
                    raise Failed(f"control port {PORT} did not open within {timeout}s")
                time.sleep(1)
        self.sock.settimeout(170)
        self.stream = self.sock.makefile("rwb")
        self.next_id = 0

    def call(self, method, params=None):
        self.next_id += 1
        request = {"id": self.next_id, "method": method, "params": params or {}}
        self.stream.write((json.dumps(request) + "\n").encode())
        self.stream.flush()
        line = self.stream.readline()
        if not line:
            raise Failed(f"{method}: connection closed (did the app crash?)")
        reply = json.loads(line)
        if not reply.get("ok"):
            raise Failed(f"{method} {json.dumps(params)}: {reply.get('error')}")
        return reply.get("result")

    def run(self, command, params=None):
        return self.call("engine.execute", {"command": command, "params": params or {}})


def isolated_env(home):
    env = dict(os.environ)
    for key in ("HOME", "USERPROFILE"):
        env[key] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_DATA_HOME"] = str(home / ".local/share")
    env["XDG_CACHE_HOME"] = str(home / ".cache")
    env["APPDATA"] = str(home / "AppData/Roaming")
    env["LOCALAPPDATA"] = str(home / "AppData/Local")
    env["RUST_BACKTRACE"] = "1"
    return env


def sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def main():
    args = sys.argv[1:]
    split = args.index("--")
    work = pathlib.Path(args[0]).resolve()
    prefix, exe = args[1:split], args[split + 1]
    work.mkdir(parents=True, exist_ok=True)
    home = work / "home"
    for sub in ("home/.config", "home/.local/share", "home/.cache", "home/AppData/Roaming", "home/AppData/Local", "out"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    env = isolated_env(home)
    steps = []
    state = {}

    def step(name, fn):
        started = time.time()
        try:
            detail = fn()
            steps.append({"step": name, "ok": True, "detail": detail or "", "seconds": round(time.time() - started, 1)})
            return True
        except Exception as e:
            steps.append({"step": name, "ok": False, "detail": f"{type(e).__name__}: {e}", "seconds": round(time.time() - started, 1)})
            return False

    version = subprocess.run([exe, "--version"], capture_output=True, text=True, env=env, timeout=60)
    steps.append({"step": "--version", "ok": version.returncode == 0, "detail": (version.stdout + version.stderr).strip()[:300], "seconds": 0})

    stdout = open(work / "app-stdout.txt", "wb")
    stderr = open(work / "app-stderr.txt", "wb")
    proc = subprocess.Popen(prefix + [exe, "--control", str(PORT), "--empty"], stdout=stdout, stderr=stderr, env=env, cwd=work)
    project = work / "smoke.ecproj"

    def launch():
        state["c"] = Control(proc, 240)
        caps = state["c"].run("app.capabilities")
        return f"version {caps.get('version') if isinstance(caps, dict) else caps}"

    def create():
        c = state["c"]
        comp = c.run("comp.new", {"name": "Main", "width": 320, "height": 180, "frameRate": 24, "duration": 1})
        solid = c.run("layer.newSolid", {"name": "Box", "color": "#2040ff", "width": 120, "height": 120})
        return f"comp {comp.get('comp')}, layer {solid.get('layer')}"

    def effects():
        c = state["c"]
        for name in ("Gaussian Blur", "Glow"):
            c.run("effect.apply", {"effect": name, "layers": ["Box"]})
        tree = json.dumps(c.run("layer.tree", {"layer": "Box", "comp": "Main", "depth": 3}))
        missing = [n for n in ("Gaussian Blur", "Glow") if n not in tree]
        if missing:
            raise Failed(f"effects not in the layer tree: {missing}")
        return "Gaussian Blur + Glow on Box"

    def render_before():
        r = state["c"].call("render.frame", {"comp": "Main", "time": 0.5, "path": str(work / "before.png")})
        return f"{r.get('width')}x{r.get('height')}"

    def save():
        r = state["c"].run("file.saveAs", {"path": str(project)})
        size = project.stat().st_size
        if size == 0:
            raise Failed("saved project is empty")
        return f"{size} bytes, result {json.dumps(r)[:120]}"

    def close():
        c = state["c"]
        c.run("file.closeProject")
        summary = c.run("project.summary")
        return json.dumps(summary)[:160]

    def reopen():
        c = state["c"]
        c.run("file.open", {"path": str(project)})
        tree = json.dumps(c.run("layer.tree", {"layer": "Box", "comp": "Main", "depth": 3}))
        missing = [n for n in ("Gaussian Blur", "Glow") if n not in tree]
        if missing:
            raise Failed(f"effects lost after reopen: {missing}")
        return "Box and both effects back"

    def render_after():
        state["c"].call("render.frame", {"comp": "Main", "time": 0.5, "path": str(work / "after.png")})
        if sha(work / "before.png") != sha(work / "after.png"):
            raise Failed("the reopened project renders different pixels (PNG bytes differ)")
        return "identical PNG"

    def export_png():
        c = state["c"]
        c.run("renderQueue.add", {"comp": "Main", "output": str(work / "out/main_[##].png")})
        done = c.run("renderQueue.render", {"wait": True})
        frames = sorted((work / "out").glob("main_*.png"))
        if len(frames) != FRAMES:
            raise Failed(f"{len(frames)} PNG frames, expected {FRAMES}: {json.dumps(done)[:300]}")
        return f"{len(frames)} frames"

    def export_mp4():
        c = state["c"]
        out = work / "out/main.mp4"
        c.run("renderQueue.add", {"comp": "Main", "output": str(out)})
        done = c.run("renderQueue.render", {"wait": True})
        if not out.exists() or out.stat().st_size == 0:
            raise Failed(f"no MP4 written: {json.dumps(done)[:300]}")
        return f"{out.stat().st_size} bytes"

    def screenshot():
        r = state["c"].call("ui.screenshot", {"path": str(work / "window.png")})
        return f"{r.get('width')}x{r.get('height')}"

    def quit_app():
        state["c"].call("app.quit", {"force": True})
        try:
            code = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            raise Failed("app did not exit within 60s of app.quit")
        if code != 0:
            raise Failed(f"exit status {code}")
        return "exit 0"

    if step("launch + control channel", launch):
        for name, fn in (
            ("new comp + solid", create),
            ("apply effects", effects),
            ("render frame", render_before),
            ("save project", save),
            ("close project", close),
            ("reopen project", reopen),
            ("reopened pixels match", render_after),
            ("export PNG sequence", export_png),
            ("export MP4", export_mp4),
            ("screenshot", screenshot),
            ("quit", quit_app),
        ):
            step(name, fn)
            if proc.poll() is not None and name != "quit":
                steps.append({"step": "app alive", "ok": False, "detail": f"app exited with {proc.returncode} after '{name}'", "seconds": 0})
                break

    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=30)
    stdout.close()
    stderr.close()

    logs = [work / "app-stdout.txt", work / "app-stderr.txt"] + [p for p in home.rglob("*") if p.is_file() and (p.suffix in (".log", ".txt"))]
    panics = []
    for log in logs:
        text = log.read_text(errors="replace")
        for line in text.splitlines():
            if "panicked" in line:
                panics.append(f"{log.name}: {line.strip()[:200]}")
    steps.append({"step": "no panics in output or logs", "ok": not panics, "detail": "; ".join(panics[:5]) or f"scanned {len(logs)} files", "seconds": 0})

    (work / "report.json").write_text(json.dumps(steps, indent=2))
    table = ["| step | result | detail |", "|---|---|---|"]
    for s in steps:
        table.append(f"| {s['step']} | {'PASS' if s['ok'] else 'FAIL'} | {s['detail'].replace('|', '/')[:250]} |")
    summary = "\n".join([f"### Smoke test: {os.environ.get('SMOKE_LABEL', exe)}", ""] + table) + "\n"
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(summary)
    sys.exit(0 if all(s["ok"] for s in steps) else 1)


if __name__ == "__main__":
    main()
