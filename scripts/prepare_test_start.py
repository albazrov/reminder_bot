#!/usr/bin/env python3
"""Safely clear a stale PID file before starting the Debian test service."""

import os
import sys
from pathlib import Path

PROJECT = Path("/srv/reminder_bot/test")
RUNTIME = Path("/run/reminderbot-test")


def main():
    sys.path.insert(0, str(PROJECT))
    from bot.backup import BOT_PID_FILENAME, application_instance_lock, assert_bot_stopped
    from bot.secure_fs import open_private_directory

    with application_instance_lock(RUNTIME):
        assert_bot_stopped(PROJECT, RUNTIME)
        directory = open_private_directory(RUNTIME)
        try:
            os.unlink(BOT_PID_FILENAME, dir_fd=directory)
        except FileNotFoundError:
            pass
        finally:
            os.close(directory)


if __name__ == "__main__":
    main()
