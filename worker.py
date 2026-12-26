"""Does nothing any more, on purpose.

The server (app/main.py) watches the sky and answers Telegram itself. Installations from before that have a second
service, aircraft-worker, which starts this file. It used to ask Telegram for the same messages as the server, and
Telegram then refuses both. It waits here instead of ending, because systemd would start it again every few seconds.
"""
from __future__ import annotations

import logging
import threading

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s")
    logging.warning("worker.py is no longer needed: the server does its work. Remove it: systemctl disable --now aircraft-worker")
    threading.Event().wait()
