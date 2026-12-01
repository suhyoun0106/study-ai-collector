"""
공부시간 측정 AI 앱 (v2) — 무인증키(Zero-Secret) 암호화 압축 업로더 및 로컬 원본 안전 삭제기

동작 흐름:
  1) 완료된 30분 청크 폴더를 즉시 인메모리 ZIP 압축 + RSA-OAEP/AES-256-GCM 공개키 암호화하여
     pending_uploads/<chunk_id>.zip.enc 로 원자적(atomic) 저장한 뒤 평문 원본 폴더를 즉시 파기합니다.
  2) 주기적으로(및 청크 완료 즉시) Cloud Run 중계 서버에 참여코드만 보내 5분 유효 일회성 GCS PUT 서명 URL을 발급받습니다.
  3) Content-MD5 헤더와 함께 Google Cloud Storage에 직접 PUT 업로드하고, 구글 서버가 무결성을 검증해
     HTTP 200/201을 반환한 경우에만 로컬 .zip.enc 파일을 최종 삭제합니다.
"""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import json
import os
import shutil
import stat
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from crypto_tools import compress_chunk_dir_to_zip_bytes, encrypt_bytes_with_public_key


def _safe_rmtree_readonly(target_dir: str) -> None:
    """chmod 444(읽기 전용) 잠금이 걸린 CSV/JSON 파일들의 쓰기 권한을 복원한 뒤 폴더를 완전 삭제합니다."""
    if not os.path.exists(target_dir):
        return

    def _onerror(func: Any, path: str, _exc_info: Any) -> None:
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            func(path)
        except Exception:
            pass

    for root, dirs, files in os.walk(target_dir):
        for d in dirs:
            try:
                os.chmod(os.path.join(root, d), 0o700)
            except OSError:
                pass
        for fn in files:
            try:
                os.chmod(os.path.join(root, fn), 0o600)
            except OSError:
                pass
    shutil.rmtree(target_dir, onerror=_onerror)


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


class EncryptedCloudUploader:
    """백그라운드 암호화 패키징 + 일회성 서명 URL 전송 + 전송 완료본 자동 삭제 워커."""

    def __init__(
        self,
        storage_dir: str,
        public_key_der_b64: str,
        broker_upload_url: str = "",
        participant_code: str = "STUDY2026",
        subject_nickname: str = "익명참여자",
        device_id: str = "dev_unknown",
        upload_interval_sec: float = 600.0,
    ):
        self.storage_dir = storage_dir
        self.pending_dir = os.path.join(storage_dir, "pending_uploads")
        os.makedirs(self.pending_dir, exist_ok=True)

        self.public_key_der_b64 = public_key_der_b64.strip()
        self.broker_upload_url = broker_upload_url.strip()
        self.participant_code = participant_code.strip()
        self.subject_nickname = subject_nickname.strip()
        self.device_id = device_id.strip()
        self.upload_interval_sec = max(30.0, float(upload_interval_sec))

        self._lock = threading.Lock()
        self._wake_evt = threading.Event()
        self._running = False
        self._thread: threading.Thread | None = None

        self.uploaded_count = 0
        self.last_upload_time_str = "아직 없음"
        self.last_status_msg = "대기 중"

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
        self._wake_evt.set()

    def pending_files_count(self) -> int:
        if not os.path.isdir(self.pending_dir):
            return 0
        return sum(1 for fn in os.listdir(self.pending_dir) if fn.endswith(".zip.enc"))

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._thread.start()

    def stop(self, flush_upload: bool = True) -> None:
        self._running = False
        self._wake_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)
        if flush_upload:
            try:
                self.upload_all_pending()
            except Exception:
                pass

    def seal_and_enqueue_chunk(self, chunk_dir: str) -> str | None:
        """
        완료된 청크 폴더를 즉시 .zip.enc로 암호화 봉인한 뒤 평문 원본 폴더를 로컬에서 삭제합니다.
        """
        if not os.path.isdir(chunk_dir):
            return None
        if not self.public_key_der_b64:
            self.last_status_msg = "⚠️ 공개키 미설정 (평문 보존)"
            return None

        chunk_name = os.path.basename(os.path.abspath(chunk_dir.rstrip("/\\")))
        enc_filename = f"{chunk_name}.zip.enc"
        tmp_path = os.path.join(self.pending_dir, f".{enc_filename}.tmp")
        final_enc_path = os.path.join(self.pending_dir, enc_filename)

        try:
            zip_bytes = compress_chunk_dir_to_zip_bytes(chunk_dir)
            enc_bytes = encrypt_bytes_with_public_key(zip_bytes, self.public_key_der_b64)
            with open(tmp_path, "wb") as f:
                f.write(enc_bytes)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, final_enc_path)

            # 암호화 파일이 디스크에 안전하게 생성된 것이 검증된 직후에만 평문 CSV 폴더 삭제!
            if os.path.isfile(final_enc_path) and os.path.getsize(final_enc_path) > 64:
                _safe_rmtree_readonly(chunk_dir)
                self.last_status_msg = f"🔒 암호화 완료 ({len(enc_bytes) // 1024} KB)"
                self._wake_evt.set()
                return final_enc_path
        except Exception as exc:
            self.last_status_msg = f"⚠️ 압축 오류: {exc}"
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return None

    def trigger_upload_now(self) -> None:
        self._wake_evt.set()

    def seal_and_upload_immediately(self, chunk_dir: str) -> tuple[bool, str]:
        """
        5분 연결 테스트 완료 등 즉시 전송이 필요한 청크를 암호화 봉인 후 즉시 업로드를 시도합니다.
        반환: (업로드 성공 여부, 상태 메시지)
        """
        enc_path = self.seal_and_enqueue_chunk(chunk_dir)
        if not enc_path:
            return (False, self.last_status_msg)
        sent = self.upload_all_pending()
        if sent > 0 and not os.path.exists(enc_path):
            return (True, self.last_status_msg)
        return (False, self.last_status_msg)

    def _worker_loop(self) -> None:
        while self._running:
            self._wake_evt.wait(timeout=self.upload_interval_sec)
            self._wake_evt.clear()
            if not self._running:
                break
            self.upload_all_pending()

    def upload_all_pending(self) -> int:
        with self._lock:
            broker_url = self.broker_upload_url
            passcode = self.participant_code
            nickname = self.subject_nickname
            dev_id = self.device_id

        if not os.path.isdir(self.pending_dir):
            return 0
        files = sorted(fn for fn in os.listdir(self.pending_dir) if fn.endswith(".zip.enc"))
        if not files:
            return 0

        if not broker_url:
            self.last_status_msg = f"📦 암호화 보관 중 ({len(files)}개 · 서버 주소 대기)"
            return 0

        sent_ok = 0
        for fn in files:
            fpath = os.path.join(self.pending_dir, fn)
            if not os.path.isfile(fpath):
                continue
            ok = self._upload_single_encrypted_file(
                fpath=fpath,
                fname=fn,
                broker_url=broker_url,
                passcode=passcode,
                nickname=nickname,
                dev_id=dev_id,
            )
            if ok:
                sent_ok += 1
            else:
                break
        return sent_ok

    def _upload_single_encrypted_file(
        self,
        fpath: str,
        fname: str,
        broker_url: str,
        passcode: str,
        nickname: str,
        dev_id: str,
    ) -> bool:
        if not _is_https_url(broker_url):
            self.last_status_msg = "🚫 보안 차단: HTTPS 주소만 허용됩니다"
            return False

        try:
            with open(fpath, "rb") as f:
                data = f.read()
        except OSError:
            return False

        size_bytes = len(data)
        md5_b64 = base64.b64encode(hashlib.md5(data).digest()).decode("ascii")
        sha256_hex = hashlib.sha256(data).hexdigest()

        # 경로 A: Google Apps Script 쓰기 전용 웹앱 -> 연구자 구글 드라이브 폴더 직접 저장
        if _is_google_apps_script_url(broker_url):
            return self._upload_via_google_drive_script(
                fpath=fpath,
                fname=fname,
                data=data,
                size_bytes=size_bytes,
                sha256_hex=sha256_hex,
                script_url=broker_url,
                passcode=passcode,
                nickname=nickname,
                dev_id=dev_id,
            )

        # 경로 B: Cloud Run 중계 서버에서 일회성 GCS V4 Signed PUT URL 발급 요청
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
                headers={"Content-Type": "application/json", "User-Agent": "StudyAILogger/2.1"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status != 200:
                    self.last_status_msg = f"⚠️ 서명 URL 발급 실패 ({resp.status})"
                    return False
                broker_resp = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            self.last_status_msg = f"⚠️ 서버 인증 거부 (HTTP {he.code})"
            return False
        except Exception:
            self.last_status_msg = "🌐 오프라인 (온라인 시 자동 재전송)"
            return False

        signed_url = str(broker_resp.get("upload_url") or "")
        if not _is_trusted_gcs_signed_url(signed_url):
            self.last_status_msg = "🚫 신뢰할 수 없는 업로드 URL 차단됨"
            return False

        # 2단계: Google Cloud Storage 직접 PUT 전송 (서버측 Content-MD5 무결성 검증 강제)
        put_headers = {
            "Content-Type": "application/octet-stream",
            "Content-MD5": md5_b64,
        }
        try:
            put_req = urllib.request.Request(
                signed_url, data=data, headers=put_headers, method="PUT"
            )
            with urllib.request.urlopen(put_req, timeout=60) as put_resp:
                if put_resp.status in (200, 201):
                    # 구글 클라우드 저장 + MD5 일치 검증이 확정된 직후에만 로컬 파일 삭제!
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass
                    self.uploaded_count += 1
                    self.last_upload_time_str = datetime.now().strftime("%H:%M")
                    self.last_status_msg = f"✅ 클라우드 전송 및 로컬 삭제 완료 ({self.last_upload_time_str})"
                    return True
        except Exception as exc:
            self.last_status_msg = f"⏳ 전송 재시도 예정 ({type(exc).__name__})"
            return False

        return False

    def _upload_via_google_drive_script(
        self,
        fpath: str,
        fname: str,
        data: bytes,
        size_bytes: int,
        sha256_hex: str,
        script_url: str,
        passcode: str,
        nickname: str,
        dev_id: str,
    ) -> bool:
        """쓰기 전용 Google Apps Script 웹앱으로 암호화(.zip.enc) 파일을 전송하여 구글 드라이브에 저장합니다."""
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
                headers={"Content-Type": "application/json", "User-Agent": "StudyAILogger/2.1"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                if resp.status != 200:
                    self.last_status_msg = f"⚠️ 드라이브 전송 실패 (HTTP {resp.status})"
                    return False
                body_txt = resp.read().decode("utf-8", errors="replace")
                res = json.loads(body_txt)
        except urllib.error.HTTPError as he:
            self.last_status_msg = f"⚠️ 드라이브 인증 거부 (HTTP {he.code})"
            return False
        except Exception as exc:
            self.last_status_msg = f"🌐 드라이브 연결 대기 ({type(exc).__name__})"
            return False

        if not res.get("ok"):
            err_code = str(res.get("error") or "unknown")
            self.last_status_msg = f"⚠️ 드라이브 거부 ({err_code})"
            return False

        server_sha = str(res.get("sha256_hex") or "").lower()
        if server_sha and server_sha != sha256_hex.lower():
            self.last_status_msg = "⚠️ 무결성 해시 불일치 (재전송 예정)"
            return False

        try:
            os.remove(fpath)
        except OSError:
            pass
        self.uploaded_count += 1
        self.last_upload_time_str = datetime.now().strftime("%H:%M")
        self.last_status_msg = f"✅ 구글 드라이브 전송 및 로컬 삭제 완료 ({self.last_upload_time_str})"
        return True
