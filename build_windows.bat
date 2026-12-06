@echo off
python -m pip install -r requirements.txt
pyinstaller --noconfirm --clean --onefile --windowed --name LingoOverlay --collect-all PySide6 app.py
pause
