"""
공부시간 측정 AI 앱 — Google Cloud Run 무인증키(Zero-Secret) 일회성 서명 URL 발급 중계 서버

보안 특징:
  1) 참여자 앱에는 구글 클라우드 서비스 계정 키가 전혀 들어가지 않습니다.
  2) 본 서버는 참여코드(PARTICIPANT_PASSCODE)와 파일 크기(<=50MB), 확장자(.zip.enc)만 검증한 뒤
     오직 해당 파일 1개를 5분 동안 '쓰기(PUT)'만 할 수 있는 GCS V4 Signed URL을 반환합니다.
  3) 읽기(GET), 목록조회(LIST), 삭제(DELETE) 권한은 0%이므로 URL이 유출되어도 타인 데이터 열람이 불가능합니다.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import re

from flask import Flask, jsonify, request
import google.auth
from google.auth.transport import requests as google_requests
from google.cloud import storage

app = Flask(__name__)

GCS_BUCKET_NAME = os.environ.get("GCS_BUCKET_NAME", "")
PARTICIPANT_PASSCODE = os.environ.get("PARTICIPANT_PASSCODE", "coffee12")
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))  # 50 MB

_SAFE_TOKEN_RE = re.compile(r"[^a-zA-Z0-9가-힣_\-\.]")


def _clean_segment(val: str, max_len: int = 40) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", (val or "").strip())
    return cleaned[:max_len] or "anon"


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200


@app.post("/v1/upload-url")
def issue_upload_url():
    if not GCS_BUCKET_NAME:
        return jsonify({"error": "server_bucket_not_configured"}), 500

    body = request.get_json(silent=True) or {}
    code = str(body.get("participant_code") or "").strip()
    if not PARTICIPANT_PASSCODE or code != PARTICIPANT_PASSCODE:
        return jsonify({"error": "invalid_participant_code"}), 403

    fname = os.path.basename(str(body.get("file_name") or ""))
    if not fname.endswith(".zip.enc") or len(fname) > 220:
        return jsonify({"error": "invalid_file_name"}), 400

    size_bytes = int(body.get("size_bytes") or 0)
    if size_bytes <= 64 or size_bytes > MAX_UPLOAD_BYTES:
        return jsonify({"error": "invalid_file_size"}), 400

    md5_b64 = str(body.get("md5_b64") or "").strip()
    if not md5_b64 or len(md5_b64) > 40:
        return jsonify({"error": "missing_md5"}), 400

    nickname = _clean_segment(str(body.get("subject_nickname") or "anon"), max_len=24)
    dev_id = _clean_segment(str(body.get("device_id") or "dev"), max_len=16)
    date_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    safe_fname = _clean_segment(fname, max_len=200)

    object_path = f"raw_encrypted/{nickname}_{dev_id}/{date_prefix}/{safe_fname}"

    # Cloud Run 기본 서비스 계정 IAM(iam.serviceAccounts.signBlob)으로 키 파일 없이 V4 서명 생성
    credentials, _project = google.auth.default()
    auth_req = google_requests.Request()
    credentials.refresh(auth_req)

    client = storage.Client(credentials=credentials)
    bucket = client.bucket(GCS_BUCKET_NAME)
    blob = bucket.blob(object_path)

    signed_url = blob.generate_signed_url(
        version="v4",
        expiration=timedelta(minutes=5),
        method="PUT",
        content_type="application/octet-stream",
         content_md5=md5_b64,
        service_account_email=getattr(credentials, "service_account_email", None),
        access_token=credentials.token,
    )

    return jsonify(
        {
            "upload_url": signed_url,
            "object_path": object_path,
            "expires_in_sec": 300,
        }
    ), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
