#!/bin/bash
# LOGIN_MODE=1 -> one-time sign-in window (noVNC, login_mode.py). Off by default.
# Otherwise -> the on-demand scout web service (server.py). scout.py is the old cron script, kept for reference.
if [ "${LOGIN_MODE:-}" = "1" ]; then
  exec python login_mode.py
fi
exec python server.py
