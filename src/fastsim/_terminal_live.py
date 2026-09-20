"""CLI-only live rendering, including native backend output coordination."""
from contextlib import contextmanager
import os
import sys
import threading


@contextmanager
def terminal_status(console, label):
    """Serialize terminal-bound native writes through Rich above its live row.

    Duplication preserves the real terminal for Rich; pipes catch C/C++ writes
    which Python's redirect_stdout cannot intercept. Redirected stdout (JSON or
    files) is left alone. No simulation tick hooks are involved.
    """
    from rich.console import Console
    from rich.text import Text

    saved = []
    readers = []
    for stream in (sys.stdout, sys.stderr):
        stream.flush()
    terminal = os.fdopen(os.dup(2), 'w', buffering=1, encoding='utf-8')
    output = Console(file=terminal, force_terminal=True, width=console.width)

    def forward(fd):
        with os.fdopen(fd, 'r', encoding='utf-8', errors='replace') as source:
            for line in source:
                output.print(Text(line.rstrip('\n')), highlight=False, soft_wrap=True)

    try:
        for fd, stream in ((1, sys.stdout), (2, sys.stderr)):
            # A Python-level quiet stream must not be turned back on by Rich.
            if not stream.isatty() or not os.isatty(fd):
                continue
            original = os.dup(fd)
            read_fd, write_fd = os.pipe()
            os.dup2(write_fd, fd)
            os.close(write_fd)
            saved.append((fd, original))
            reader = threading.Thread(target=forward, args=(read_fd,), daemon=True,
                                      name='fastsim-terminal-output')
            reader.start()
            readers.append(reader)
        with output.status(label, spinner='dots', refresh_per_second=10) as status:
            try:
                yield status
            finally:
                for stream in (sys.stdout, sys.stderr):
                    stream.flush()
                for fd, original in reversed(saved):
                    os.dup2(original, fd)
                    os.close(original)
                saved.clear()
                for reader in readers:
                    reader.join(timeout=2)
    finally:
        for fd, original in reversed(saved):
            os.dup2(original, fd)
            os.close(original)
        terminal.close()
