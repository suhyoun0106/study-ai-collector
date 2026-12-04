@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0\.."

echo [1/2] Building Windows standalone executable (PyInstaller)...
python -m PyInstaller ^
  --noconfirm ^
  --clean ^
  --noconsole ^
  --onefile ^
  --name "StudyAICollector-Windows" ^
  --paths "src\collector" ^
  --add-data "src\collector\collector_config.json;." ^
  --collect-data "certifi" ^
  --hidden-import "certifi" ^
  --hidden-import "pystray" ^
  --hidden-import "PIL" ^
  --hidden-import "psutil" ^
  --hidden-import "win_context_telemetry" ^
  --hidden-import "win_input_engine" ^
  --hidden-import "post_session_extractor" ^
  --hidden-import "session_survey_ui" ^
  --hidden-import "schema_v2" ^
  --hidden-import "background_chunk_manager" ^
  --hidden-import "cloud_uploader" ^
  --hidden-import "crypto_tools" ^
  src\collector\study_collector_app.py
if errorlevel 1 exit /b 1

echo [2/2] Done: dist\StudyAICollector-Windows.exe
