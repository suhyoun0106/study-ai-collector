"""
공부시간 측정 AI 앱 (v2) — 수동 전용 암호화 클라우드 업로더 (자동 전송 제거 · 로컬 원본 보존)

핵심 원칙:
  1) 백그라운드 자동 클라우드 전송 및 로컬 평문 폴더 자동 삭제를 일절 수행하지 않습니다.
  2) 사용자가 대시보드의 [☁️ 지금까지 모은 데이터 클라우드로 전송하기] 버튼을 직접 눌렀을 때만
     미전송 세션 폴더를 인메모리 ZIP 압축 + RSA-OAEP/AES-256-GCM 공개키 암호화하여 클라우드로 전송합니다.
  3) 클라우드(Google Apps Script 또는 GCS 서명 URL) 수신 및 해시 무결성이 검증되면,
     로컬 `sessions/raw_...` 원본 폴더는 삭제하지 않고 그대로 보존한 채 `0_session_meta.json`에
     `cloud_uploaded: true` 표시만 기록하여 중복 전송을 방지합니다.
"""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import json
import os
import ssl
import threading
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from crypto_tools import compress_chunk_dir_to_zip_bytes, encrypt_bytes_with_public_key
from schema_v2 import _set_file_writable, atomic_write_json


def _is_trusted_gcs_signed_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https":
            return False
        host = (parsed.hostname or "").lower()
        return host == "storage.googleapis.com" or host.endswith(".storage.googleapis.com")
    except Exception:
        return False


def _is_google_apps_script_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https":
            return False
        host = (parsed.hostname or "").lower()
        return host == "script.google.com" or host == "script.googleusercontent.com"
    except Exception:
        return False


def _is_https_url(url: str) -> bool:
    try:
        return urllib.parse.urlparse(url).scheme == "https"
    except Exception:
        return False


def _build_ssl_context() -> ssl.SSLContext:
    """PyInstaller(.app/.exe) 환경에서도 HTTPS 루트 인증서 검증이 통과하도록 certifi 번들을 우선 사용합니다."""
    try:
        import certifi  # type: ignore

        ca_path = certifi.where()
        if ca_path and os.path.isfile(ca_path):
            return ssl.create_default_context(cafile=ca_path)
    except Exception:
        pass
    return ssl.create_default_context()


class EncryptedCloudUploader:
    """수동 클릭 시에만 동작하는 공개키 암호화 클라우드 업로더 (로컬 원본 영구 보존)."""

    def __init__(
        self,
        storage_dir: str,
        public_key_der_b64: str,
        broker_upload_url: str = "",
        participant_code: str = "STUDY2026",
        subject_nickname: str = "익명참여자",
        device_id: str = "dev_unknown",
        upload_interval_sec: float = 0.0,
    ):
        self.storage_dir = storage_dir
        self.legacy_pending_dir = os.path.join(storage_dir, "pending_uploads")

        self.public_key_der_b64 = public_key_der_b64.strip()
        self.broker_upload_url = broker_upload_url.strip()
        self.participant_code = participant_code.strip()
        self.subject_nickname = subject_nickname.strip()
        self.device_id = device_id.strip()

        self._lock = threading.Lock()
        self._upload_lock = threading.Lock()

        self.uploaded_count = 0
        self.last_upload_time_str = "아직 없음"
        self.last_status_msg = "수동 전송 대기 (자동 전송 꺼짐)"

    def update_endpoints(
        self,
        broker_upload_url: str | None = None,
        participant_code: str | None = None,
        subject_nickname: str | None = None,
    ) -> None:
        with self._lock:
            if broker_upload_url is not None:
                self.broker_upload_url = broker_upload_url.strip()
            if participant_code is not None:
                self.participant_code = participant_code.strip()
            if subject_nickname is not None:
                self.subject_nickname = subject_nickname.strip()

    def pending_legacy_enc_count(self) -> int:
        if not os.path.isdir(self.legacy_pending_dir):
            return 0
        return sum(1 for fn in os.listdir(self.legacy_pending_dir) if fn.endswith(".zip.enc"))

    def upload_session_dirs_manual(self, session_dirs: list[str]) -> dict[str, Any]:
        """
        미전송 로컬 세션 폴더 목록을 받아 인메모리 암호화(.zip.enc) 후 클라우드로 전송합니다.
        성공한 세션은 로컬 폴더를 삭제하지 않고 `0_session_meta.json`에 전송 완료 표시만 남깁니다.
        """
        with self._upload_lock:
            with self._lock:
                broker_url = self.broker_upload_url
                passcode = self.participant_code
                nickname = self.subject_nickname
                dev_id = self.device_id
                pub_key = self.public_key_der_b64

            if not broker_url:
                self.last_status_msg = "⚠️ 클라우드 전송 URL이 설정되지 않았습니다 ([⚙️ 연결 설정] 확인)"
                return {"sent": 0, "failed": len(session_dirs), "message": self.last_status_msg}

            if not pub_key:
                self.last_status_msg = "⚠️ 암호화 공개키가 설정되지 않았습니다"
                return {"sent": 0, "failed": len(session_dirs), "message": self.last_status_msg}

            sent_ok = 0
            failed_cnt = 0

            # 1) 구버전에서 남아있던 legacy pending .zip.enc 파일이 있다면 함께 전송
            if os.path.isdir(self.legacy_pending_dir):
                for fn in sorted(os.listdir(self.legacy_pending_dir)):
                    if not fn.endswith(".zip.enc"):
                        continue
                    fpath = os.path.join(self.legacy_pending_dir, fn)
                    if not os.path.isfile(fpath):
                        continue
                    try:
                        with open(fpath, "rb") as f:
                            enc_bytes = f.read()
                        if self._send_encrypted_payload(
                            enc_bytes=enc_bytes,
                            fname=fn,
                            broker_url=broker_url,
                            passcode=passcode,
                            nickname=nickname,
                            dev_id=dev_id,
                        ):
                            try:
                                os.remove(fpath)
                            except OSError:
                                pass
                            sent_ok += 1
                    except Exception:
                        failed_cnt += 1

            # 2) 로컬 안전 폴더(`sessions/`)의 미전송 세션 전송 (원본 폴더 보존!)
            for sdir in session_dirs:
                if not os.path.isdir(sdir):
                    continue
                session_name = os.path.basename(os.path.abspath(sdir.rstrip("/\\")))
                enc_filename = f"{session_name}.zip.enc"
                try:
                    zip_bytes = compress_chunk_dir_to_zip_bytes(sdir)
                    enc_bytes = encrypt_bytes_with_public_key(zip_bytes, pub_key)
                except Exception as exc:
                    self.last_status_msg = f"⚠️ 압축/암호화 실패 ({session_name}): {exc}"
                    failed_cnt += 1
                    break

                ok = self._send_encrypted_payload(
                    enc_bytes=enc_bytes,
                    fname=enc_filename,
                    broker_url=broker_url,
                    passcode=passcode,
                    nickname=nickname,
                    dev_id=dev_id,
                )
                if ok:
                    self._mark_session_uploaded(sdir)
                    sent_ok += 1
                else:
                    failed_cnt += 1
                    break

            return {
                "sent": sent_ok,
                "failed": failed_cnt,
                "message": self.last_status_msg,
            }

    def seal_and_upload_immediately(self, session_dir: str) -> tuple[bool, str]:
        """온보딩 5분 연결 테스트 등에서 사용자가 직접 전송 버튼을 눌렀을 때 단건 업로드 (로컬 원본 보존)."""
        res = self.upload_session_dirs_manual([session_dir])
        return (res["sent"] > 0 and res["failed"] == 0, str(res["message"]))

    @staticmethod
    def _mark_session_uploaded(session_dir: str) -> None:
        meta_p = os.path.join(session_dir, "0_session_meta.json")
        if not os.path.isfile(meta_p):
            return
        try:
            _set_file_writable(meta_p)
            with open(meta_p, "r", encoding="utf-8") as f:
                meta = json.load(f)
            meta["cloud_uploaded"] = True
            meta["uploaded_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            atomic_write_json(meta_p, meta, readonly=True, fsync=True)
        except Exception:
            pass

    def _send_encrypted_payload(
        self,
        enc_bytes: bytes,
        fname: str,
        broker_url: str,
        passcode: str,
        nickname: str,
        dev_id: str,
    ) -> bool:
        if not _is_https_url(broker_url):
            self.last_status_msg = "🚫 보안 차단: HTTPS 주소만 허용됩니다"
            return False

        size_bytes = len(enc_bytes)
        md5_b64 = base64.b64encode(hashlib.md5(enc_bytes).digest()).decode("ascii")
        sha256_hex = hashlib.sha256(enc_bytes).hexdigest()

        # 경로 A: Google Apps Script 쓰기 전용 웹앱
        if _is_google_apps_script_url(broker_url):
            return self._upload_via_google_drive_script(
                fname=fname,
                data=enc_bytes,
                size_bytes=size_bytes,
                sha256_hex=sha256_hex,
                script_url=broker_url,
                passcode=passcode,
                nickname=nickname,
                dev_id=dev_id,
            )

        # 경로 B: Cloud Run 중계 서버 Signed PUT URL
        req_body = json.dumps(
            {
                "participant_code": passcode,
                "subject_nickname": nickname,
                "device_id": dev_id,
                "file_name": fname,
                "size_bytes": size_bytes,
                "md5_b64": md5_b64,
                "sha256_hex": sha256_hex,
            }
        ).encode("utf-8")

        try:
            req = urllib.request.Request(
                broker_url,
                data=req_body,
                headers={"Content-Type": "application/json", "User-Agent": "StudyAILogger/2.2"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15, context=_build_ssl_context()) as resp:
                if resp.status != 200:
                    self.last_status_msg = f"⚠️ 서명 URL 발급 실패 (HTTP {resp.status})"
                    return False
                broker_resp = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            self.last_status_msg = f"⚠️ 서버 인증 거부 (HTTP {he.code})"
            return False
        except Exception as exc:
            self.last_status_msg = f"🌐 네트워크 연결 실패 ({type(exc).__name__})"
            return False

        signed_url = str(broker_resp.get("upload_url") or "")
        if not _is_trusted_gcs_signed_url(signed_url):
            self.last_status_msg = "🚫 신뢰할 수 없는 업로드 URL 차단됨"
            return False

        put_headers = {
            "Content-Type": "application/octet-stream",
            "Content-MD5": md5_b64,
        }
        try:
            put_req = urllib.request.Request(
                signed_url, data=enc_bytes, headers=put_headers, method="PUT"
            )
            with urllib.request.urlopen(put_req, timeout=60, context=_build_ssl_context()) as put_resp:
                if put_resp.status in (200, 201):
                    self.uploaded_count += 1
                    self.last_upload_time_str = datetime.now().strftime("%H:%M")
                    self.last_status_msg = f"✅ 클라우드 전송 완료 ({self.last_upload_time_str} · 로컬 원본 보존됨)"
                    return True
        except Exception as exc:
            self.last_status_msg = f"⚠️ 업로드 중단 ({type(exc).__name__})"
            return False

        return False

    def _upload_via_google_drive_script(
        self,
        fname: str,
        data: bytes,
        size_bytes: int,
        sha256_hex: str,
        script_url: str,
        passcode: str,
        nickname: str,
        dev_id: str,
    ) -> bool:
        upload_kind = "setup_test" if "setup_test" in fname else "main_chunk"
        payload = json.dumps(
            {
                "participant_code": passcode,
                "subject_nickname": nickname,
                "device_id": dev_id,
                "file_name": fname,
                "upload_kind": upload_kind,
                "size_bytes": size_bytes,
                "sha256_hex": sha256_hex,
                "data_b64": base64.b64encode(data).decode("ascii"),
            }
        ).encode("utf-8")

        try:
            req = urllib.request.Request(
                script_url,
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": "StudyAILogger/2.2"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=90, context=_build_ssl_context()) as resp:
                if resp.status != 200:
                    self.last_status_msg = f"⚠️ 드라이브 전송 실패 (HTTP {resp.status})"
                    return False
                body_txt = resp.read().decode("utf-8", errors="replace")
                res = json.loads(body_txt)
        except urllib.error.HTTPError as he:
            self.last_status_msg = f"⚠️ 드라이브 인증 거부 (HTTP {he.code})"
            return False
        except Exception as exc:
            self.last_status_msg = f"🌐 드라이브 연결 실패 ({type(exc).__name__})"
            return False

        if not res.get("ok"):
            err_code = str(res.get("error") or "unknown")
            self.last_status_msg = f"⚠️ 드라이브 거부 ({err_code})"
            return False

        server_sha = str(res.get("sha256_hex") or "").lower()
        if server_sha and server_sha != sha256_hex.lower():
            self.last_status_msg = "⚠️ 무결성 해시 불일치 (다시 시도해 주세요)"
            return False

        self.uploaded_count += 1
        self.last_upload_time_str = datetime.now().strftime("%H:%M")
        self.last_status_msg = f"✅ 구글 드라이브 전송 완료 ({self.last_upload_time_str} · 로컬 원본 보존됨)"
        return True
