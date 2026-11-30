#!/bin/sh

usable_python() {
    [ -n "$1" ] && [ -x "$1" ] || return 1
    if [ "$1" = /usr/bin/python3 ] && [ "$(uname -s)" = Darwin ]; then
        xcode-select -p >/dev/null 2>&1 || return 1
    fi
    "$@" -E -s -B -c 'import sqlite3, sys; sys.exit(sys.version_info < (3, 9))' </dev/null >/dev/null 2>&1
}

# MCP uses python3 directly. A hook running through a fallback can still save
# Git context and flush the outbox, but should not ask Claude to call the tool.
python3_path=$(command -v python3 2>/dev/null)
if usable_python "$python3_path"; then
    exec "$python3_path" -E -s -B "${CLAUDE_PLUGIN_ROOT}/scripts/vantage.py" hook
fi

export VANTAGE_MCP_UNAVAILABLE=1
for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    "$(command -v python 2>/dev/null)"; do
    if usable_python "$candidate"; then
        exec "$candidate" -E -s -B "${CLAUDE_PLUGIN_ROOT}/scripts/vantage.py" hook
    fi
done
launcher=$(command -v py 2>/dev/null)
if usable_python "$launcher" -3; then
    exec "$launcher" -3 -E -s -B "${CLAUDE_PLUGIN_ROOT}/scripts/vantage.py" hook
fi
exit 0
