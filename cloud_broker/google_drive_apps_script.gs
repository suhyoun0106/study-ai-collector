/**
 * 공부시간 측정 AI 앱 — 구글 드라이브 쓰기 전용(Write-Only) 암호화 파일 수신 스크립트
 *
 * [설치 방법 (3분 완료 · 무료)]
 * 1. https://script.google.com 접속 → [새 프로젝트] 생성
 * 2. 아래 코드를 전부 복사해서 붙여넣고, 상단 FOLDER_ID와 PARTICIPANT_PASSCODE를 본인 값으로 변경
 *    - FOLDER_ID: 내 구글 드라이브에서 데이터 저장용 폴더를 열고 주소창 `folders/<여기가 ID>` 복사
 * 3. 우측 상단 [배포] → [새 배포] → 유형: [웹 앱]
 *    - 다음 사용자 권한으로 실행: 나(본인 구글 계정)
 *    - 액세스 권한이 있는 사용자: 모든 사용자
 * 4. 발급된 `https://script.google.com/macros/s/.../exec` 주소를
 *    `src/collector/collector_config.json`의 `broker_upload_url`에 붙여넣기!
 *
 * [보안 특징]
 * - 쓰기 전용(doPost): 목록 조회/파일 읽기/삭제 API가 전혀 없어 URL이 알려져도 타인 데이터 열람 불가
 * - 이중 보호: 참여자 PC에서 이미 RSA-OAEP + AES-256-GCM 공개키로 암호화된 `.zip.enc`만 수신
 * - 5분 연결 테스트 파일은 `[00_연결테스트]` 하위 폴더에, 본 수집 파일은 `[01_본수집]` 하위 폴더에 자동 정리
 */

const ROOT_FOLDER_ID = "여기에_구글드라이브_폴더_ID_입력";
const PARTICIPANT_PASSCODE = "coffee12";
const MAX_UPLOAD_BYTES = 35 * 1024 * 1024; // 35MB 제한 (Apps Script 페이로드 안전 한도)

function _cleanSegment(val, maxLen) {
  const cleaned = String(val || "").trim().replace(/[^a-zA-Z0-9가-힣_\-\.]/g, "_");
  return cleaned.slice(0, maxLen) || "anon";
}

function _getOrCreateSubfolder(parent, name) {
  const it = parent.getFoldersByName(name);
  return it.hasNext() ? it.next() : parent.createFolder(name);
}

function _jsonResponse(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function doGet() {
  // 목록 조회 및 다운로드 원천 차단 (쓰기 전용)
  return _jsonResponse({ ok: false, error: "method_not_allowed" });
}

function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return _jsonResponse({ ok: false, error: "empty_body" });
    }
    const body = JSON.parse(e.postData.contents);

    const code = String(body.participant_code || "").trim();
    if (!PARTICIPANT_PASSCODE || code !== PARTICIPANT_PASSCODE) {
      return _jsonResponse({ ok: false, error: "invalid_participant_code" });
    }

    const fname = _cleanSegment(body.file_name || "", 180);
    if (!fname.endsWith(".zip.enc")) {
      return _jsonResponse({ ok: false, error: "invalid_file_name" });
    }

    const dataB64 = String(body.data_b64 || "");
    if (!dataB64) {
      return _jsonResponse({ ok: false, error: "missing_payload" });
    }

    const rawBytes = Utilities.base64Decode(dataB64);
    if (rawBytes.length <= 64 || rawBytes.length > MAX_UPLOAD_BYTES) {
      return _jsonResponse({ ok: false, error: "invalid_file_size" });
    }

    // 무결성 SHA-256 검증
    const digest = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, rawBytes);
    const serverSha256 = digest
      .map(function (b) {
        const v = b < 0 ? b + 256 : b;
        return ("0" + v.toString(16)).slice(-2);
      })
      .join("");

    const clientSha256 = String(body.sha256_hex || "").toLowerCase();
    if (clientSha256 && clientSha256 !== serverSha256) {
      return _jsonResponse({ ok: false, error: "sha256_mismatch" });
    }

    const nickname = _cleanSegment(body.subject_nickname || "anon", 24);
    const devId = _cleanSegment(body.device_id || "dev", 16);
    const isSetupTest = String(body.upload_kind || "") === "setup_test" || fname.indexOf("setup_test") >= 0;

    const rootFolder = DriveApp.getFolderById(ROOT_FOLDER_ID);
    const categoryFolder = _getOrCreateSubfolder(
      rootFolder,
      isSetupTest ? "00_연결테스트" : "01_본수집"
    );
    const userFolder = _getOrCreateSubfolder(categoryFolder, nickname + "_" + devId);

    const blob = Utilities.newBlob(rawBytes, "application/octet-stream", fname);
    const created = userFolder.createFile(blob);

    return _jsonResponse({
      ok: true,
      file_id: created.getId(),
      file_name: fname,
      sha256_hex: serverSha256,
      category: isSetupTest ? "setup_test" : "main_chunk",
    });
  } catch (err) {
    return _jsonResponse({ ok: false, error: String(err) });
  }
}
