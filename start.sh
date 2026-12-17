#!/bin/bash
# LOGIN_MODE=1 -> one-time sign-in window (noVNC). Otherwise the normal scout run.
if [ "${LOGIN_MODE:-}" = "1" ]; then
  exec python login_mode.py
fi
exec python scout.py
