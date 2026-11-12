#!/usr/bin/env python3
"""Regenerate docs/*.png from `ccon --demo` (made-up agents, no real sessions).

Needs tmux, google-chrome (or chromium) and ImageMagick's `convert`.
Runs ccon in a hidden tmux session, captures the screen with colors, renders it as HTML
and screenshots that with headless Chrome.
"""
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs")
COLS, ROWS = 116, 30

SHOTS = [
    # (file, keys to send after start, title)
    ("ccon-main.png", [], "ccon"),
    ("ccon-terminal-agent.png", ["j"] * 6 + ["m"], "ccon"),
]

FG, BG = "#d4d8e0", "#11141b"
PALETTE = ["#2a2f3a", "#f07178", "#a6da95", "#eed49f", "#82aaff", "#c792ea", "#7dcfff", "#e6e9ef"]

CSS = f"""
html, body {{ margin: 0; background: transparent; }}
.win {{ display: inline-block; margin: 28px; border-radius: 12px; background: {BG};
        box-shadow: 0 18px 50px rgba(0,0,0,.35), 0 0 0 1px rgba(255,255,255,.06); overflow: hidden; }}
.bar {{ height: 34px; display: flex; align-items: center; padding: 0 14px; gap: 8px;
        background: #1a1e27; color: #8a93a6; font: 13px system-ui, sans-serif; }}
.dot {{ width: 12px; height: 12px; border-radius: 50%; background: #3a4150; }}
.title {{ flex: 1; text-align: center; margin-right: 52px; }}
pre {{ margin: 0; padding: 14px 16px 16px; color: {FG};
       font: 14px/1.38 "JetBrains Mono", "DejaVu Sans Mono", monospace; }}
.b {{ font-weight: bold; }} .d {{ opacity: .55; }}
"""


def run(*a, **kw):
    return subprocess.run(a, check=True, capture_output=True, text=True, **kw).stdout


def capture(keys):
    sess = f"ccon-shot-{os.getpid()}"
    ccon = os.path.join(ROOT, "ccon.py")
    run("tmux", "new-session", "-d", "-s", sess, "-x", str(COLS), "-y", str(ROWS),
        f"sleep 0.3; {sys.executable} {ccon} --demo; sleep 30")
    try:
        run("tmux", "resize-window", "-t", sess, "-x", str(COLS), "-y", str(ROWS))
        time.sleep(1.5)
        for k in keys:
            run("tmux", "send-keys", "-t", sess, k)
            time.sleep(0.15)
        time.sleep(0.6)
        return run("tmux", "capture-pane", "-p", "-e", "-N", "-t", sess)
    finally:
        subprocess.run(["tmux", "kill-session", "-t", sess], capture_output=True)


def ansi_to_html(text):
    out = []
    st = dict(fg=None, bg=None, b=False, d=False, rev=False)
    for line in text.rstrip("\n").split("\n")[:ROWS]:
        row = []
        for tok in re.split(r"(\x1b\[[0-9;]*m)", line):
            m = re.fullmatch(r"\x1b\[([0-9;]*)m", tok)
            if m:
                codes = [int(c) if c else 0 for c in m.group(1).split(";")]
                i = 0
                while i < len(codes):
                    c = codes[i]
                    if c == 0:
                        st = dict(fg=None, bg=None, b=False, d=False, rev=False)
                    elif c == 1:
                        st["b"] = True
                    elif c == 2:
                        st["d"] = True
                    elif c == 22:
                        st["b"] = st["d"] = False
                    elif c == 7:
                        st["rev"] = True
                    elif c == 27:
                        st["rev"] = False
                    elif 30 <= c <= 37:
                        st["fg"] = PALETTE[c - 30]
                    elif 90 <= c <= 97:
                        st["fg"] = PALETTE[c - 90]
                    elif c == 39:
                        st["fg"] = None
                    elif 40 <= c <= 47:
                        st["bg"] = PALETTE[c - 40]
                    elif c == 49:
                        st["bg"] = None
                    elif c in (38, 48) and i + 2 < len(codes) and codes[i + 1] == 5:
                        n = codes[i + 2]
                        st["fg" if c == 38 else "bg"] = PALETTE[n % 8] if n < 16 else None
                        i += 2
                    i += 1
                continue
            if not tok:
                continue
            fg, bg = st["fg"] or FG, st["bg"]
            if st["rev"]:
                fg, bg = (bg or BG), fg
            style = f"color:{fg};" + (f"background:{bg};" if bg else "")
            cls = " ".join(c for c in ("b" if st["b"] else "", "d" if st["d"] else "") if c)
            row.append(f'<span class="{cls}" style="{style}">{html.escape(tok)}</span>')
        out.append("".join(row))
    out += [""] * (ROWS - len(out))
    return "\n".join(out)


def render(ansi, title, png):
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not chrome:
        sys.exit("need google-chrome or chromium")
    with tempfile.TemporaryDirectory() as tmp:
        page = os.path.join(tmp, "shot.html")
        with open(page, "w") as f:
            f.write(f"<!doctype html><meta charset=utf-8><style>{CSS}</style>"
                    f'<div class=win><div class=bar><span class=dot></span><span class=dot></span>'
                    f'<span class=dot></span><span class=title>{html.escape(title)}</span></div>'
                    f"<pre>{ansi_to_html(ansi)}</pre></div>")
        raw = os.path.join(tmp, "raw.png")
        subprocess.run([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                        f"--user-data-dir={os.path.join(tmp, 'profile')}",
                        "--force-device-scale-factor=2", "--default-background-color=00000000",
                        "--window-size=1200,760", f"--screenshot={raw}", f"file://{page}"],
                       check=True, capture_output=True)
        run("convert", raw, "-trim", "+repage", "-bordercolor", "none", "-border", "40", png)


def main():
    os.makedirs(OUT, exist_ok=True)
    for name, keys, title in SHOTS:
        png = os.path.join(OUT, name)
        render(capture(keys), title, png)
        print("wrote", os.path.relpath(png, ROOT))


if __name__ == "__main__":
    main()
