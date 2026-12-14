@echo off
title JobRadar Launching System...
echo =========================================================================
echo  JOBRADAR - PREMIUM DEEP-RESEARCH JOB-SUCHMASCHINE
echo =========================================================================
echo.
echo [1/3] Pruefe Python-Installation...
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo ERROR: Python wurde auf diesem System nicht gefunden!
    echo Bitte installiere Python 3.10 oder neuer und stelle sicher, 
    echo dass es zur Systemvariable PATH hinzugefuegt wurde.
    echo.
    pause
    exit /b 1
)

echo [2/3] Installiere Python-Abhaengigkeiten (Requirements)...
cd /d "%~dp0backend"
python -m pip install -r requirements.txt --quiet
if %errorlevel% neq 0 (
    echo.
    echo WARNING: Einige Pakete konnten nicht installiert werden. 
    echo Versuche es manuell mit: pip install -r backend/requirements.txt
    echo.
)

echo [3/3] Starte FastAPI-Server & oeffne Web-Interface...
echo.
echo JobRadar wird auf http://localhost:8000 gestartet...
echo.

:: Oeffnet den Standardbrowser mit der URL nach 3 Sekunden Wartezeit, damit der Server starten kann
start "" "http://localhost:8000"

:: Startet den FastAPI Server
python main.py

pause
