# ☁️ Google Cloud Run 무인증키(Zero-Secret) 업로드 중계 서버 배포 가이드

이 폴더(`cloud_broker/`)는 참여자들의 앱 안에 구글 클라우드 보안키를 단 1글자도 넣지 않고, **오직 파일 1개를 5분 동안 업로드(`PUT`)만 할 수 있는 일회성 서명 URL**을 발급해 주는 초경량 중계 서버입니다.

## 1. 사전 준비 (최초 1회, 약 3분 소요)

1. Google Cloud Console에서 새 버킷 생성 (예: `study-ai-raw-2026`, 리전: `asia-northeast3` 서울)
2. 터미널에서 아래 명령어로 서비스 계정에 서명 권한(`Service Account Token Creator`)과 버킷 쓰기 권한(`Storage Object Creator`)만 부여합니다 (`읽기/삭제` 권한은 주지 않아도 됩니다!).

```bash
# 1) 프로젝트 ID 및 버킷 이름 지정
gcloud config set project YOUR_GCP_PROJECT_ID

# 2) Cloud Run 배포 (서울 리전, 무료 티어 범위 내 자동 스케일링)
gcloud run deploy study-upload-broker \
  --source ./cloud_broker \
  --region asia-northeast3 \
  --allow-unauthenticated \
  --max-instances 3 \
  --set-env-vars GCS_BUCKET_NAME=YOUR_BUCKET_NAME,PARTICIPANT_PASSCODE=coffee12
```

> **참고**: Cloud Run 기본 서비스 계정이 V4 서명 URL을 만들 수 있도록 IAM에서 해당 서비스 계정에 **`서비스 계정 토큰 생성자 (roles/iam.serviceAccountTokenCreator)`** 및 버킷에 **`스토리지 객체 생성자 (roles/storage.objectCreator)`** 역할을 추가해 주세요.

## 2. 앱 설정(`src/collector/collector_config.json`)에 중계 주소 입력

배포가 끝나면 출력되는 주소(예: `https://study-upload-broker-xxxx-du.a.run.app`) 뒤에 `/v1/upload-url`을 붙여 `src/collector/collector_config.json`의 `"broker_upload_url"` 칸에 적어 넣은 뒤 Git에 푸시하면 됩니다.

```json
{
  "app_version": "2.1.0",
  "broker_upload_url": "https://study-upload-broker-xxxx-du.a.run.app/v1/upload-url",
  "default_participant_code": "STUDY2026",
  "chunk_minutes": 30,
  "upload_interval_minutes": 30,
  "public_key_der_b64": "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A..."
}
```

## 3. 수집된 데이터 내려받아 복호화하기 (연구자 PC 전용)

클라우드 버킷에는 RSA-2048 + AES-256-GCM으로 이중 암호화된 `.zip.enc` 파일만 쌓이므로, 버킷이 외부에 노출되어도 남들은 절대 열 수 없습니다. 연구자 PC(`models/collector_master_private.pem` 보유)에서 아래 명령어 한 줄이면 `data/raw/`로 일괄 복호화됩니다.

```bash
# 1) 버킷에서 암호화 파일 일괄 다운로드
gcloud storage cp -r gs://YOUR_BUCKET_NAME/raw_encrypted ./downloaded_enc

# 2) 로컬 개인키로 data/raw/ 에 일괄 복호화 및 압축 해제
python3 src/collector/crypto_tools.py decrypt --in ./downloaded_enc --out ./data/raw
```
