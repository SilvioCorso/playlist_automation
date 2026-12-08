@echo off
title Serato Playlist Automation
:: Read version dynamically from branding.py so this banner never drifts
for /f "delims=" %%v in ('python -c "from serato_automation.branding import APP_VERSION; print(APP_VERSION)" 2^>nul') do set APPVER=%%v
if "%APPVER%"=="" set APPVER=4.5
echo ======================================
echo   Serato Playlist Automation v%APPVER%
echo   Installazione + Avvio automatico
echo ======================================
echo.

:: Check Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERRORE] Python non trovato!
    echo.
    echo Python 3.10 o superiore e richiesto.
    echo Scaricalo da: https://www.python.org/downloads/
    echo.
    echo IMPORTANTE: Durante l'installazione, spunta
    echo "Add Python to PATH" alla fine dell'installer.
    echo.
    pause
    exit /b 1
)

echo [OK] Python trovato:
python --version
echo.

:: Create virtual environment
echo [1/4] Creazione ambiente virtuale...
if not exist "venv" (
    python -m venv venv
    if errorlevel 1 (
        echo [ERRORE] Impossibile creare l'ambiente virtuale.
        pause
        exit /b 1
    )
    echo [OK] Ambiente virtuale creato.
) else (
    echo [OK] Ambiente virtuale gia esistente.
)
echo.

:: Activate virtual environment
echo [2/4] Attivazione ambiente virtuale...
call venv\Scripts\activate.bat
echo [OK] Ambiente virtuale attivato.
echo.

:: Install/upgrade dependencies (includes Playwright — core dep)
echo [3/4] Installazione dipendenze (PySide6, mutagen, Playwright)...
python -m pip install --upgrade pip --quiet 2>nul
pip install -r requirements.txt --quiet 2>nul
echo [OK] Dipendenze installate.
echo.

:: Install Chromium binary for Playwright if missing (Spotify >100 + Amazon)
echo [4/4] Verifica browser Chromium per Playwright...
python -c "from playwright.sync_api import sync_playwright; p=sync_playwright().start(); b=p.chromium.launch(headless=True); b.close(); p.stop()" 2>nul
if errorlevel 1 (
    echo Installazione Chromium (~150 MB)...
    python -m playwright install chromium 2>nul
    if errorlevel 1 (
        echo [AVVISO] Chromium non installato. Spotify >100 brani e Amazon non disponibili.
    ) else (
        echo [OK] Chromium installato.
    )
) else (
    echo [OK] Chromium gia disponibile.
)
echo.

echo ======================================
echo   Avvio applicazione v%APPVER%...
echo ======================================
echo.

:: Run the application
python main.py

:: If Python crashes, show the error and pause
if errorlevel 1 (
    echo.
    echo ======================================
    echo   ERRORE! L'applicazione si e chiusa in modo imprevisto.
    echo ======================================
    echo.
    echo Controlla sopra per i messaggi di errore.
    echo Se il problema persiste, elimina la cartella "venv"
    echo e riavvia questo file per reinstallare tutto.
    echo.
)

pause
