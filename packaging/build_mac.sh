#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

echo "🔨 [1/3] macOS .app 번들 빌드 중 (PyInstaller)..."
python3 -m PyInstaller \
  --noconfirm \
  --clean \
  --windowed \
  --onedir \
  --name "StudyAICollector" \
  --paths "src/collector" \
  --add-data "src/collector/collector_config.json:." \
  --collect-data "certifi" \
  --hidden-import "certifi" \
  --hidden-import "pystray" \
  --hidden-import "PIL" \
  --hidden-import "psutil" \
  --hidden-import "mac_context_telemetry" \
  --hidden-import "raw_activity_logger_V2" \
  --hidden-import "post_session_extractor" \
  --hidden-import "session_survey_ui" \
  --hidden-import "schema_v2" \
  --hidden-import "background_chunk_manager" \
  --hidden-import "cloud_uploader" \
  --hidden-import "crypto_tools" \
  src/collector/study_collector_app.py

echo "🔏 [2/3] Apple Silicon 호환 Ad-hoc 서명 적용 중..."
codesign --force --deep --sign - "dist/StudyAICollector.app"

echo "💿 [3/3] 배포용 DMG 설치 이미지 생성 중..."
rm -rf dist/dmg_staging dist/StudyAICollector-macOS.dmg
mkdir -p dist/dmg_staging
cp -R "dist/StudyAICollector.app" dist/dmg_staging/
ln -s /Applications dist/dmg_staging/Applications

hdiutil create \
  -volname "StudyAICollector" \
  -srcfolder dist/dmg_staging \
  -ov \
  -format UDZO \
  "dist/StudyAICollector-macOS.dmg"

rm -rf dist/dmg_staging
echo "✅ macOS 설치 파일 생성 완료: dist/StudyAICollector-macOS.dmg"
