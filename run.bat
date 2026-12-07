@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo Failed to create .venv - is Python installed and on PATH?
        pause
        exit /b 1
    )
)

call ".venv\Scripts\activate.bat"

echo Installing/updating requirements ...
python -m pip install --upgrade pip --quiet
python -m pip install -r requirements.txt --quiet
if errorlevel 1 (
    echo Failed to install requirements.
    pause
    exit /b 1
)

echo.
echo Checking the Fyers token ...
python fyers_auth.py --check
if errorlevel 1 (
    echo.
    echo Token missing/expired - logging in now.
    python fyers_auth.py
    if errorlevel 1 (
        echo Login failed - see the message above. Not starting the dashboard.
        pause
        exit /b 1
    )
)

echo.
echo Starting the dashboard ...
streamlit run app.py

pause
