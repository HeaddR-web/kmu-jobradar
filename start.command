#!/bin/bash
# =========================================================================
#  JobRadar: Starter für macOS (Doppelklick im Finder), Gegenstück zu start.bat
# =========================================================================
# Findet ein Python 3.12+, legt ein isoliertes venv an, installiert die
# Requirements, öffnet den Browser und startet den FastAPI-Server.
set -u

# In das Projekt-/Backend-Verzeichnis wechseln (Skript-Ort als Anker).
cd "$(dirname "$0")/backend" || { echo "backend/ nicht gefunden"; read -r _; exit 1; }

echo "========================================================================="
echo " JobRadar"
echo "========================================================================="
echo

echo "[1/4] Suche Python 3.12+ ..."

# Prüft, ob ein Python-Binary >= 3.12 ist.
py_ok() { "$1" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] >= (3,12) else 1)' >/dev/null 2>&1; }

PY=""
# Bestehendes venv bevorzugen, wenn es bereits modern genug ist.
if [ -x ".venv/bin/python" ] && py_ok ".venv/bin/python"; then
    PY=".venv/bin/python"
else
    for cand in python3.14 python3.13 python3.12 \
                /opt/homebrew/bin/python3.14 /opt/homebrew/bin/python3.13 \
                /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 python3; do
        if command -v "$cand" >/dev/null 2>&1 && py_ok "$cand"; then PYBASE="$cand"; break; fi
    done

    if [ -z "${PYBASE:-}" ]; then
        echo
        echo "FEHLER: Kein Python 3.12+ gefunden (Apples vorinstalliertes 3.9 reicht nicht)."
        echo "Installiere einmalig ein aktuelles Python, z. B. via Homebrew:"
        echo
        echo '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
        echo "  brew install python@3.12"
        echo
        echo "Oder lade den Installer von https://www.python.org/downloads/macos/"
        echo "Danach diese Datei erneut doppelklicken."
        echo
        read -r -p "Drücke Enter zum Schließen…" _
        exit 1
    fi

    # venv mit dem gefundenen Python (neu) anlegen, falls nicht modern genug.
    if [ ! -x ".venv/bin/python" ] || ! py_ok ".venv/bin/python"; then
        echo "      Lege virtuelles Environment (.venv) mit $PYBASE an ..."
        # Ein altes Environment nur beiseitelegen, es könnte eigene Pakete enthalten.
        if [ -e .venv ]; then
            ALT=".venv.alt-$(date +%Y%m%d-%H%M%S)"
            mv .venv "$ALT" || { echo "Altes .venv ließ sich nicht umbenennen"; read -r _; exit 1; }
            echo "      Das bisherige .venv liegt jetzt unter backend/$ALT"
        fi
        "$PYBASE" -m venv .venv || { echo "venv-Anlage fehlgeschlagen"; read -r _; exit 1; }
    fi
    PY=".venv/bin/python"
fi
echo "      Python: $("$PY" --version 2>&1)"

echo "[2/4] Installiere Abhängigkeiten (Requirements) ..."
"$PY" -m pip install --upgrade pip --quiet
"$PY" -m pip install -r requirements.txt --quiet || {
    echo "WARNUNG: Einige Pakete ließen sich nicht installieren."
    echo "Manuell:  $PY -m pip install -r backend/requirements.txt"
}

echo "[3/4] Öffne Web-Interface (http://localhost:8000) ..."
( sleep 4; open "http://localhost:8000" ) &

echo "[4/4] Starte FastAPI-Server ... (zum Beenden: Strg+C)"
echo
exec "$PY" main.py
