import sys

from PyQt6.QtCore import QProcess

from app.ui.single_instance import RESTARTED


def restart_app():
    """Start a fresh copy of the app (used after staging a restore)."""
    frozen = getattr(sys, "frozen", False)
    args = [a for a in sys.argv[1:] if a != RESTARTED] + [RESTARTED]   # waits for this copy
    if not frozen:
        args.insert(0, sys.argv[0])
    QProcess.startDetached(sys.executable, args)
