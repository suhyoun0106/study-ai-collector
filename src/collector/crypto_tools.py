"""
공부시간 측정 AI 앱 (v2) — 공개키 비대칭 하이브리드 암호화(RSA-2048 OAEP + AES-256-GCM) 도구

보안 원칙:
  1) 배포되는 앱(collector_config.json)과 GitHub에는 오직 '공개키(Public Key)'만 포함됩니다.
     공개키로는 암호화만 가능하며, 누구도 업로드된 데이터를 복호화할 수 없습니다.
  2) 복호화용 '개인키(Private Key, *.pem)'는 연구자 본인의 로컬 PC에만 보관되며
     .gitignore(*.pem)에 의해 Git 커밋이 원천 차단됩니다.

연구자용 CLI 사용법:
  # 1) 새 공개키/개인키 쌍 생성
  python3 src/collector/crypto_tools.py keygen

  # 2) 구글 클라우드에서 다운받은 .zip.enc 파일들을 data/raw/ 폴더로 일괄 복호화·압축해제
  python3 src/collector/crypto_tools.py decrypt --in ~/Downloads/gcs_dumps --out data/raw
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import struct
import zipfile

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    HAS_CRYPTOGRAPHY = True
except ImportError:
    hashes = serialization = padding = rsa = AESGCM = None  # type: ignore
    HAS_CRYPTOGRAPHY = False

MAGIC_HEADER = b"SAIE1"  # Study AI Encrypted Envelope v1

COLLECTOR_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(COLLECTOR_DIR, "..", ".."))
DEFAULT_CONFIG_PATH = os.path.join(COLLECTOR_DIR, "collector_config.json")
DEFAULT_PRIVATE_PEM = os.path.join(PROJECT_ROOT, "models", "collector_master_private.pem")


def generate_keypair(
    private_pem_path: str = DEFAULT_PRIVATE_PEM,
    config_json_path: str = DEFAULT_CONFIG_PATH,
    overwrite_private: bool = False,
) -> tuple[str, str]:
    """RSA-2048 키쌍을 생성하여 개인키는 로컬 models/*.pem(gitignore)에, 공개키는 collector_config.json에 기록합니다."""
    if os.path.isfile(private_pem_path) and not overwrite_private:
        with open(private_pem_path, "rb") as f:
            priv_key = serialization.load_pem_private_key(f.read(), password=None)
    else:
        os.makedirs(os.path.dirname(os.path.abspath(private_pem_path)), exist_ok=True)
        priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem_bytes = priv_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        with open(private_pem_path, "wb") as f:
            f.write(pem_bytes)
        try:
            os.chmod(private_pem_path, 0o600)
        except OSError:
            pass

    pub_der = priv_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_b64 = base64.b64encode(pub_der).decode("ascii")

    cfg = {}
    if os.path.isfile(config_json_path):
        try:
            with open(config_json_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    cfg.setdefault("app_version", "2.1.0")
    cfg.setdefault("broker_upload_url", "")
    cfg.setdefault("default_participant_code", "STUDY2026")
    cfg.setdefault("chunk_minutes", 30)
    cfg.setdefault("upload_interval_minutes", 30)
    cfg["public_key_der_b64"] = pub_b64

    with open(config_json_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

    return (private_pem_path, pub_b64)


def compress_chunk_dir_to_zip_bytes(chunk_dir: str) -> bytes:
    """청크 폴더(raw_YYYYMMDD_HHMMSS_.../)를 폴더 구조 그대로 인메모리 ZIP 바이트로 압축합니다."""
    folder_name = os.path.basename(os.path.abspath(chunk_dir.rstrip("/\\")))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for root, _dirs, files in os.walk(chunk_dir):
            for fname in sorted(files):
                full_p = os.path.join(root, fname)
                rel_p = os.path.relpath(full_p, chunk_dir)
                arcname = f"{folder_name}/{rel_p.replace(os.sep, '/')}"
                zf.write(full_p, arcname=arcname)
    return buf.getvalue()


def encrypt_bytes_with_public_key(plain_bytes: bytes, public_key_der_b64: str) -> bytes:
    """공개키(RSA-OAEP-SHA256) + 세션키(AES-256-GCM)로 바이트를 무결성 검증 포함 암호화합니다."""
    if not HAS_CRYPTOGRAPHY:
        raise RuntimeError(
            "암호화 패키지(cryptography)가 설치되어 있지 않습니다. `pip install cryptography`를 실행해 주세요."
        )
    pub_der = base64.b64decode(public_key_der_b64.encode("ascii"))
    pub_key = serialization.load_der_public_key(pub_der)

    aes_key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    ciphertext = AESGCM(aes_key).encrypt(nonce, plain_bytes, MAGIC_HEADER)

    wrapped_key = pub_key.encrypt(
        aes_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    header = MAGIC_HEADER + struct.pack(">H", len(wrapped_key)) + wrapped_key + nonce
    return header + ciphertext


def decrypt_bytes_with_private_key(enc_bytes: bytes, private_pem_path: str) -> bytes:
    """연구자 개인키(*.pem)로 .zip.enc 바이트를 복호화하고 위변조 여부를 검증합니다."""
    if not HAS_CRYPTOGRAPHY:
        raise RuntimeError(
            "암호화 패키지(cryptography)가 현재 Python 환경에 설치되어 있지 않습니다.\n"
            "터미널에서 `pip install cryptography` 실행 후 다시 시도해 주세요."
        )
    if not enc_bytes.startswith(MAGIC_HEADER):
        raise ValueError("유효하지 않은 SAIE1 암호화 파일 포맷입니다.")
    offset = len(MAGIC_HEADER)
    (wrapped_len,) = struct.unpack(">H", enc_bytes[offset : offset + 2])
    offset += 2
    wrapped_key = enc_bytes[offset : offset + wrapped_len]
    offset += wrapped_len
    nonce = enc_bytes[offset : offset + 12]
    offset += 12
    ciphertext = enc_bytes[offset:]

    with open(private_pem_path, "rb") as f:
        priv_key = serialization.load_pem_private_key(f.read(), password=None)

    aes_key = priv_key.decrypt(
        wrapped_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return AESGCM(aes_key).decrypt(nonce, ciphertext, MAGIC_HEADER)


def decrypt_archive_to_raw_dir(
    enc_file_path: str,
    output_raw_root: str,
    private_pem_path: str = DEFAULT_PRIVATE_PEM,
) -> list[str]:
    """단일 .zip.enc 파일을 복호화하여 output_raw_root(예: data/raw/) 아래에 안전하게 압축 해제합니다."""
    with open(enc_file_path, "rb") as f:
        plain_zip = decrypt_bytes_with_private_key(f.read(), private_pem_path)

    os.makedirs(output_raw_root, exist_ok=True)
    extracted_Top: set[str] = set()
    with zipfile.ZipFile(io.BytesIO(plain_zip), mode="r") as zf:
        for member in zf.infolist():
            # Zip Slip 경로 이탈 공격 원천 차단
            norm_name = os.path.normpath(member.filename)
            if norm_name.startswith("..") or os.path.isabs(norm_name):
                raise ValueError(f"안전하지 않은 압축 경로 차단됨: {member.filename}")
            dest_path = os.path.abspath(os.path.join(output_raw_root, norm_name))
            if not dest_path.startswith(os.path.abspath(output_raw_root) + os.sep):
                raise ValueError(f"경로 이탈 차단됨: {member.filename}")
            zf.extract(member, path=output_raw_root)
            top = norm_name.split(os.sep)[0]
            if top:
                extracted_Top.add(os.path.join(output_raw_root, top))
    return sorted(extracted_Top)


def _cli() -> None:
    p = argparse.ArgumentParser(description="공부시간 측정 AI 수집기 — 공개키 생성 및 일괄 복호화 도구")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("keygen", help="새 RSA-2048 개인키(*.pem) 및 앱 공개키(collector_config.json) 생성")
    p_gen.add_argument("--force", action="store_true", help="기존 개인키 덮어쓰기")

    p_dec = sub.add_parser("decrypt", help="클라우드에서 내려받은 .zip.enc 파일/폴더 일괄 복호화")
    p_dec.add_argument(
        "--in",
        dest="in_path",
        default=os.path.join(PROJECT_ROOT, "data", "1_압축파일"),
        help=".zip.enc 파일 또는 폴더 경로 (기본값: data/1_압축파일)",
    )
    p_dec.add_argument(
        "--out",
        dest="out_dir",
        default=os.path.join(PROJECT_ROOT, "data", "2_raw_데이터"),
        help="복호화 출력 폴더 (기본값: data/2_raw_데이터)",
    )
    p_dec.add_argument("--key", dest="key_path", default=DEFAULT_PRIVATE_PEM, help="개인키(.pem) 경로")

    args = p.parse_args()
    if args.cmd == "keygen":
        priv_p, _pub = generate_keypair(overwrite_private=args.force)
        print(f"✅ 개인키 보관 경로 (절대 공유 금지, gitignore 보호됨): {priv_p}")
        print(f"✅ 공개키 앱 설정 반영 완료: {DEFAULT_CONFIG_PATH}")
    elif args.cmd == "decrypt":
        targets = []
        if os.path.isfile(args.in_path):
            targets.append(args.in_path)
        else:
            for root, _d, files in os.walk(args.in_path):
                for fn in sorted(files):
                    if fn.endswith(".zip.enc"):
                        targets.append(os.path.join(root, fn))
        ok_cnt = 0
        for t in targets:
            dirs = decrypt_archive_to_raw_dir(t, args.out_dir, args.key_path)
            ok_cnt += 1
            print(f"🔓 복호화 완료: {os.path.basename(t)} -> {', '.join(os.path.basename(d) for d in dirs)}")
        print(f"총 {ok_cnt}개 암호화 아카이브 복호화 완료 (출력: {args.out_dir})")


if __name__ == "__main__":
    _cli()
