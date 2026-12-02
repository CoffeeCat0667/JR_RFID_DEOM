@echo off
setlocal
cd /d "%~dp0"

set APP_NAME=RFID_EPC_Uploader_V2.1

python -m pip install -r requirements.txt || goto :error

python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name %APP_NAME% --paths . app\main.py || goto :error

echo.
echo Build OK: dist\%APP_NAME%.exe
exit /b 0

:error
echo.
echo Build FAILED.
exit /b 1
