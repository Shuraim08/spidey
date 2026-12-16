#!/usr/bin/env python3
"""Separate-process X11 clipboard target used only by poc/12_x11_native.py."""

from __future__ import annotations

import os
from pathlib import Path
import tkinter as tk


def main() -> None:
    token = os.environ["SPIDEY_X11_POC_TOKEN"]
    result = Path(os.environ["SPIDEY_X11_POC_RESULT"])
    root = tk.Tk()
    root.title(token)
    root.geometry("480x300+900+250")
    editor = tk.Text(root, wrap="word")
    editor.pack(fill="both", expand=True)
    editor.focus_set()

    def save_text(_event=None) -> None:
        content = editor.get("1.0", "end-1c")
        result.write_text(content, encoding="utf-8")

    editor.bind("<<Paste>>", lambda event: root.after(100, save_text), add="+")
    root.mainloop()


if __name__ == "__main__":
    main()
