"""Vioran: GPU server monitoring, task queue and notifications.

The modules live in this package; the project directory (database, runtime/,
static/, systemd/) is its parent. The services are started by the thin entry
scripts there (monitor.py, webui.py, agent_api.py).
"""

import os

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
