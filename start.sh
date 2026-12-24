#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────
#  EAIR Launcher
#  Usage: ./start.sh
#
#  Optional env vars (can be set before running):
#    USE_PLAYWRIGHT_LOGIN=true   — install Playwright for auto-login
# ──────────────────────────────────────────────────────────

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$SCRIPT_DIR/backend"
FRONTEND_DIR="$SCRIPT_DIR/frontend"
ENV_FILE="$BACKEND_DIR/.env"
VENV_DIR="$BACKEND_DIR/.venv"

# ── 1. Create .env if it doesn't exist ───────────────────
if [ ! -f "$ENV_FILE" ]; then
    cp "$SCRIPT_DIR/.env.example" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    echo "  [+] Created backend/.env from example (credentials can be entered in the UI)"
fi

# ── 2. Create or refresh virtual environment ─────────────
#
#  Guard: if an existing .venv was built with a different Python version
#  (e.g., a stale python3.9 tree left after a system upgrade) it will
#  contain the wrong interpreter and the wrong native extension binaries.
#  Leaving it causes silent import failures and wastes ~500 MB of disk.
#  We detect the mismatch by comparing the venv's pyvenv.cfg Python
#  version against the current system python3, and nuke + rebuild on drift.
#
CURRENT_PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"

if [ -d "$VENV_DIR" ]; then
    VENV_PY_VER="$(grep -E '^version\s*=' "$VENV_DIR/pyvenv.cfg" 2>/dev/null \
                   | awk -F'.' '{print $1"."$2}' \
                   | tr -d ' =')"
    if [ "$VENV_PY_VER" != "$CURRENT_PY_VER" ]; then
        echo "  [!] Stale venv detected (Python $VENV_PY_VER → current $CURRENT_PY_VER)."
        echo "      Removing $VENV_DIR and rebuilding..."
        rm -rf "$VENV_DIR"
    fi
fi

if [ ! -d "$VENV_DIR" ]; then
    echo "  [+] Creating virtual environment (Python $CURRENT_PY_VER)..."
    python3 -m venv "$VENV_DIR"
fi

# ── 3. Activate venv ─────────────────────────────────────
source "$VENV_DIR/bin/activate"

# ── 4. Install / upgrade core dependencies ───────────────
echo "  [+] Installing dependencies..."
pip install -q -r "$BACKEND_DIR/requirements.txt"

# ── 4a. Optional: Playwright for auto-login ──────────────
#
#  Playwright is NOT installed by default because it pulls in ~100 MB of
#  browser binaries and is only needed when USE_PLAYWRIGHT_LOGIN=true.
#  Set that variable (in your shell or in backend/.env) to opt in.
#
USE_PLAYWRIGHT_LOGIN="${USE_PLAYWRIGHT_LOGIN:-$(grep -E '^USE_PLAYWRIGHT_LOGIN\s*=' "$ENV_FILE" 2>/dev/null | cut -d= -f2 | tr -d ' ' || echo 'false')}"

if [ "$USE_PLAYWRIGHT_LOGIN" = "true" ]; then
    echo "  [+] Installing Playwright (USE_PLAYWRIGHT_LOGIN=true)..."
    pip install -q -r "$BACKEND_DIR/requirements-autologin.txt"
    # Install only the Chromium browser binary (smallest footprint)
    python3 -m playwright install chromium 2>/dev/null || true
fi

# ── 5. Build frontend (Vite) ─────────────────────────────
if [ -d "$FRONTEND_DIR" ]; then
    echo "  [+] Building frontend..."
    cd "$FRONTEND_DIR"
    if ! command -v node &>/dev/null; then
        echo "  [!] node not found — skipping frontend build (pre-built static assets will be used)"
    else
        npm ci --silent
        npm run build
        echo "  [+] Frontend built successfully"
    fi
    cd "$SCRIPT_DIR"
fi

# ── 6. Launch backend ────────────────────────────────────
echo ""
echo "  ╔══════════════════════════════════════╗"
echo "  ║             EAIR  v1.0               ║"
echo "  ║  Open http://localhost:8000           ║"
echo "  ╚══════════════════════════════════════╝"
echo ""

cd "$BACKEND_DIR"
python main.py
