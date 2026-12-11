"""Method of Loci — Persona Studio windowless desktop launcher (.pyw)."""

import os
import sys
import traceback

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)


def _launch() -> None:
    try:
        from adapters.persona_studio import main

        main(sys.argv[1:])
    except Exception:
        err_log = os.path.join(SCRIPT_DIR, "persona_studio_error.log")
        err_text = traceback.format_exc()
        try:
            with open(err_log, "w", encoding="utf-8") as f:
                f.write(err_text)
        except Exception:
            pass
        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                "Persona Studio 오류",
                f"실행 중 오류가 발생했습니다.\npersona_studio_error.log를 확인하십시오.\n\n{err_text[-400:]}",
            )
            root.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    _launch()
