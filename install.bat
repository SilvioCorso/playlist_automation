@echo off
title Serato Playlist Automation - Installazione
echo ======================================
echo   Serato Playlist Automation - Installazione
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
echo [1/5] Creazione ambiente virtuale...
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
echo [2/5] Attivazione ambiente virtuale...
call venv\Scripts\activate.bat
echo [OK] Ambiente virtuale attivato.
echo.

:: Install core dependencies (Playwright is now CORE: needed for Spotify
:: >100-track pagination fallback AND Amazon Music import)
echo [3/5] Installazione dipendenze core (PySide6, mutagen, Playwright)...
python -m pip install --upgrade pip --quiet 2>nul
pip install -r requirements.txt
if errorlevel 1 (
    echo [ERRORE] Si e verificato un errore durante l'installazione.
    echo Prova a eseguire manualmente:
    echo   venv\Scripts\activate
    echo   pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)
echo.

:: Install Chromium browser binary for Playwright (~150 MB).
:: Required for: Spotify playlists with >100 tracks (pagination fallback)
:: AND Amazon Music import. Non-fatal if it fails — YouTube + Spotify
:: <=100 tracks still work via urllib.
echo [4/5] Installazione browser Chromium per Playwright (~150 MB)...
python -m playwright install chromium
if errorlevel 1 (
    echo [AVVISO] Installazione di Chromium non riuscita.
    echo L'import da YouTube e le playlist Spotify <=100 brani continuera a funzionare.
    echo Per riprovare: venv\Scripts\activate ^&^& playwright install chromium
) else (
    echo [OK] Chromium installato — Spotify >100 brani e Amazon Music abilitati.
)
echo.

:: Verify everything imports
echo [5/5] Verifica installazione...
python -c "import PySide6, rapidfuzz, mutagen, send2trash, playwright; print('[OK] Tutte le dipendenze sono installate.')" 2>nul
if errorlevel 1 (
    echo [AVVISO] Alcune dipendenze non risultano importabili. Controlla i messaggi sopra.
)
echo.

echo ======================================
echo   Installazione completata!
echo ======================================
echo.
echo Per avviare l'applicazione:
echo   1. Doppio click su "run.bat"
echo   Oppure:
echo   2. venv\Scripts\activate.bat
echo      python main.py
echo.
pause
