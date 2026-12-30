"""Keep the MCP connection private to the server.

The protocol travels over stdin/stdout. A child process (ffmpeg, melt, node) that
inherits stdin reads the client's next requests as its own input, and a stray
``print`` puts text in the middle of a reply. Both look like a random hang from
the outside. The server therefore takes private copies of the two descriptors
and leaves the public ones pointing at harmless places, so no present or future
subprocess call can break the session.
"""
from __future__ import annotations

import os
import sys
from io import TextIOWrapper


def isolate_stdio():
    """Return ``(stdin, stdout)`` text streams for the protocol; fd 0 and 1 become safe."""
    sys.stdout.flush()
    private_in, private_out = os.dup(0), os.dup(1)  # os.dup results are not inherited by children
    with open(os.devnull, "rb") as nothing:
        os.dup2(nothing.fileno(), 0)
    os.dup2(2, 1)  # anything printed by accident goes to the log
    return (
        TextIOWrapper(os.fdopen(private_in, "rb"), encoding="utf-8", errors="replace"),
        TextIOWrapper(os.fdopen(private_out, "wb"), encoding="utf-8", newline="\n"),
    )
