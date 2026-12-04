"""
활성창 앱 식별자(app_id: macOS bundle_id / Windows .exe 실행파일명, app_name) → 경량 창 그룹 태그(app_group_tag) 매핑 모듈

[보안 및 실전 배포 철칙]
- 창 제목(sanitized_title / window_title), 브라우저 탭 제목, 세부 URL(url_domain / url_path)은
  실전 추론에서 절대 참조하지 않으며, 오직 안전한 `app_id`와 `app_name`만으로 O(1) 매핑합니다.
- 미등록 프로그램은 `UNKNOWN`으로 반환하며, 학습 시에는 물리 피처 자립도를 위해
  전체 행의 10%를 의도적으로 `UNKNOWN`으로 가리는 Feature Dropout에 활용합니다.
"""

from __future__ import annotations

# 공식 창 그룹 태그 목록 (02_워크플로우.md §1 기준 + TERMINAL 명시 분리)
APP_GROUP_TAGS: tuple[str, ...] = (
    "IDE",
    "TERMINAL",
    "DOC",
    "SLIDE",
    "AI_APP",
    "PDF",
    "BROWSER",
    "MESSENGER",
    "OTT",
    "SYSTEM",
    "UNKNOWN",
)

# 본업(일·공부) 복귀 수렴 판정에 사용하는 핵심 작업창 그룹
WORK_CONVERGENCE_GROUPS: frozenset[str] = frozenset(
    {"IDE", "TERMINAL", "DOC", "SLIDE", "PDF", "AI_APP"}
)

# bundle_id 정확 일치 매핑 (소문자 기준)
BUNDLE_ID_EXACT_MAP: dict[str, str] = {
    # IDE / 코드 편집기
    "com.microsoft.vscode": "IDE",
    "com.microsoft.vscodeinsiders": "IDE",
    "com.todesktop.230313mzl4w4u92": "IDE",  # Cursor
    "com.cursor.cursor": "IDE",
    "com.google.antigravity": "IDE",
    "com.apple.dt.xcode": "IDE",
    "com.jetbrains.pycharm": "IDE",
    "com.jetbrains.pycharm.ce": "IDE",
    "com.jetbrains.intellij": "IDE",
    "com.jetbrains.intellij.ce": "IDE",
    "com.jetbrains.webstorm": "IDE",
    "com.jetbrains.clion": "IDE",
    "com.jetbrains.goland": "IDE",
    "com.jetbrains.dataspell": "IDE",
    "dev.zed.zed": "IDE",
    "com.sublimetext.4": "IDE",
    "com.google.android.studio": "IDE",
    # 시스템 · 인프라 · 디버깅 · 프로파일링 · DB/API 개발 툴
    "com.apple.dt.instruments": "IDE",
    "com.apple.iphonesimulator": "IDE",
    "com.docker.docker": "IDE",
    "com.postmanlabs.mac": "IDE",
    "com.insomnia.app": "IDE",
    "org.jkiss.dbeaver.core.product": "IDE",
    "com.tinyapp.tableplus": "IDE",
    "org.wireshark.wireshark": "IDE",
    "com.utmapp.utm": "IDE",
    "com.vmware.fusion": "IDE",
    "org.virtualbox.app.virtualbox": "IDE",
    "com.parallels.desktop.console": "IDE",
    # 터미널
    "com.apple.terminal": "TERMINAL",
    "com.googlecode.iterm2": "TERMINAL",
    "dev.warp.warp-stable": "TERMINAL",
    "com.mitchellh.ghostty": "TERMINAL",
    "org.alacritty": "TERMINAL",
    "net.kovidgoyal.kitty": "TERMINAL",
    # 문서 · 원고 · 노트 앱
    "notion.id": "DOC",
    "md.obsidian": "DOC",
    "com.iconfactory.tot": "DOC",
    "net.shinyfrog.bear": "DOC",
    "com.lukilabs.lukiapp": "DOC",  # Craft
    "com.apple.notes": "DOC",
    "com.apple.textedit": "DOC",
    "com.apple.iwork.pages": "DOC",
    "com.microsoft.word": "DOC",
    "com.hancom.office.hwp": "DOC",
    "abnerworks.typora": "DOC",
    "com.electron.logseq": "DOC",
    # 발표 · 시각자료 · 스프레드시트
    "com.apple.iwork.keynote": "SLIDE",
    "com.apple.iwork.numbers": "SLIDE",
    "com.microsoft.powerpoint": "SLIDE",
    "com.microsoft.excel": "SLIDE",
    "com.figma.desktop": "SLIDE",
    "com.canva.canvaeditor": "SLIDE",
    "com.apple.freeform": "SLIDE",
    # 전용 AI 데스크톱 앱
    "com.openai.chat": "AI_APP",
    "com.anthropic.claudefordesktop": "AI_APP",
    "com.google.geminimacos": "AI_APP",
    "ai.perplexity.mac": "AI_APP",
    # PDF · 서지 · 필기 열람 앱
    "com.apple.preview": "PDF",
    "com.readdle.pdfexpert-mac": "PDF",
    "com.timebase.goodnotesmac": "PDF",
    "com.gingerlabs.notabilitymac": "PDF",
    "org.zotero.zotero": "PDF",
    "net.sourceforge.skim-app.skim": "PDF",
    "com.adobe.reader": "PDF",
    "com.adobe.acrobat.pro": "PDF",
    "com.apple.ibooksx": "PDF",
    # 범용 웹 브라우저 (탭 제목·URL 미참조 → 물리 신호 + 전후 맥락으로 세분화)
    "com.google.chrome": "BROWSER",
    "com.apple.safari": "BROWSER",
    "company.thebrowser.browser": "BROWSER",  # Arc
    "company.thebrowser.dia": "BROWSER",
    "com.brave.browser": "BROWSER",
    "com.microsoft.edgemac": "BROWSER",
    "org.mozilla.firefox": "BROWSER",
    "com.naver.whale": "BROWSER",
    "com.vivaldi.vivaldi": "BROWSER",
    "app.zen-browser.zen": "BROWSER",
    # 메신저 · 채팅
    "com.kakao.kakaotalkmac": "MESSENGER",
    "com.hnc.discord": "MESSENGER",
    "com.tinyspeck.slackmacgap": "MESSENGER",
    "ru.keepcoder.telegram": "MESSENGER",
    "com.apple.mobilesms": "MESSENGER",
    "jp.naver.line.mac": "MESSENGER",
    "net.whatsapp.whatsapp": "MESSENGER",
    "com.microsoft.teams2": "MESSENGER",
    # 영상 · 미디어 · OTT 전용 플레이어
    "com.colliderli.iina": "OTT",
    "org.videolan.vlc": "OTT",
    "com.apple.quicktimeplayerx": "OTT",
    "com.apple.tv": "OTT",
    "com.apple.music": "OTT",
    "com.spotify.client": "OTT",
    # OS 환경 · 폴더 · 설정 (작업 준비 R1 주요 무대)
    "com.apple.finder": "SYSTEM",
    "com.apple.systempreferences": "SYSTEM",
    "com.apple.settings": "SYSTEM",
    "com.apple.activitymonitor": "SYSTEM",
    "com.apple.ical": "SYSTEM",
    "com.apple.reminders": "SYSTEM",
    "com.todoist.mac.todoist": "SYSTEM",
    "com.apple.appstore": "SYSTEM",
    "com.apple.loginwindow": "SYSTEM",
    "org.python.python": "SYSTEM",  # 수집기 설문 팝업 등
    "com.studyai.collector": "SYSTEM",
    "studyaicollector": "SYSTEM",
    # =================================================================
    # Windows 공통 실행 파일명(.exe) 소문자 매핑
    # =================================================================
    # IDE / 코드 편집기
    "code.exe": "IDE",
    "code - insiders.exe": "IDE",
    "cursor.exe": "IDE",
    "antigravity.exe": "IDE",
    "windsurf.exe": "IDE",
    "devenv.exe": "IDE",
    "pycharm64.exe": "IDE",
    "idea64.exe": "IDE",
    "webstorm64.exe": "IDE",
    "clion64.exe": "IDE",
    "goland64.exe": "IDE",
    "dataspell64.exe": "IDE",
    "zed.exe": "IDE",
    "sublime_text.exe": "IDE",
    "studio64.exe": "IDE",
    # 시스템 · 인프라 · 디버깅 · 프로파일링 · DB/API 개발 툴
    "docker desktop.exe": "IDE",
    "postman.exe": "IDE",
    "insomnia.exe": "IDE",
    "dbeaver.exe": "IDE",
    "wireshark.exe": "IDE",
    "vmware.exe": "IDE",
    "virtualbox.exe": "IDE",
    "virtualboxvm.exe": "IDE",
    "qemu-system-x86_64.exe": "IDE",
    "stm32cubeide.exe": "IDE",
    "vivado.exe": "IDE",
    "x64dbg.exe": "IDE",
    "windbg.exe": "IDE",
    "procmon.exe": "IDE",
    "procmon64.exe": "IDE",
    "procexp.exe": "IDE",
    "procexp64.exe": "IDE",
    # 터미널
    "windowsterminal.exe": "TERMINAL",
    "wt.exe": "TERMINAL",
    "powershell.exe": "TERMINAL",
    "pwsh.exe": "TERMINAL",
    "cmd.exe": "TERMINAL",
    "warp.exe": "TERMINAL",
    "alacritty.exe": "TERMINAL",
    "wezterm-gui.exe": "TERMINAL",
    "mintty.exe": "TERMINAL",
    # 문서 · 원고 · 노트 앱
    "notion.exe": "DOC",
    "obsidian.exe": "DOC",
    "winword.exe": "DOC",
    "hwp.exe": "DOC",
    "onenote.exe": "DOC",
    "notepad.exe": "DOC",
    "notepad++.exe": "DOC",
    "typora.exe": "DOC",
    "logseq.exe": "DOC",
    "upnote.exe": "DOC",
    # 발표 · 시각자료 · 스프레드시트
    "powerpnt.exe": "SLIDE",
    "excel.exe": "SLIDE",
    "figma.exe": "SLIDE",
    "canva.exe": "SLIDE",
    # 전용 AI 데스크톱 앱
    "chatgpt.exe": "AI_APP",
    "claude.exe": "AI_APP",
    "perplexity.exe": "AI_APP",
    # PDF · 서지 · 필기 열람 앱
    "acrobat.exe": "PDF",
    "acrord32.exe": "PDF",
    "sumatrapdf.exe": "PDF",
    "foxitpdfreader.exe": "PDF",
    "zotero.exe": "PDF",
    "goodnotes.exe": "PDF",
    # 범용 웹 브라우저
    "chrome.exe": "BROWSER",
    "msedge.exe": "BROWSER",
    "whale.exe": "BROWSER",
    "firefox.exe": "BROWSER",
    "brave.exe": "BROWSER",
    "vivaldi.exe": "BROWSER",
    "arc.exe": "BROWSER",
    "zen.exe": "BROWSER",
    # 메신저 · 채팅
    "kakaotalk.exe": "MESSENGER",
    "discord.exe": "MESSENGER",
    "slack.exe": "MESSENGER",
    "ms-teams.exe": "MESSENGER",
    "teams.exe": "MESSENGER",
    "telegram.exe": "MESSENGER",
    "line.exe": "MESSENGER",
    "whatsapp.exe": "MESSENGER",
    # 영상 · 미디어 · OTT 전용 플레이어
    "potplayer64.exe": "OTT",
    "potplayermini64.exe": "OTT",
    "potplayer.exe": "OTT",
    "vlc.exe": "OTT",
    "kmplayer64.exe": "OTT",
    "spotify.exe": "OTT",
    # OS 환경 · 탐색기 · 설정
    "explorer.exe": "SYSTEM",
    "systemsettings.exe": "SYSTEM",
    "taskmgr.exe": "SYSTEM",
    "searchhost.exe": "SYSTEM",
    "lockapp.exe": "SYSTEM",
    "python.exe": "SYSTEM",
    "pythonw.exe": "SYSTEM",
    "studyaicollector.exe": "SYSTEM",
}

# app_id 미매칭 시 app_name 부분 문자열 폴백 규칙 (소문자 기준)
APP_NAME_KEYWORD_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "vscode", "visual studio", "cursor", "antigravity", "windsurf",
            "pycharm", "intellij", "xcode", "webstorm", "zed",
            "instruments", "docker", "postman", "insomnia", "dbeaver",
            "tableplus", "wireshark", "vmware", "virtualbox", "qemu",
            "simulator", "stm32cube", "vivado", "windbg", "x64dbg",
            "procmon", "procexp",
        ),
        "IDE",
    ),
    (("terminal", "터미널", "iterm", "warp", "ghostty", "powershell", "cmd.exe", "명령 프롬프트"), "TERMINAL"),
    (("chatgpt", "claude", "gemini", "perplexity"), "AI_APP"),
    (("notion", "obsidian", "word", "한글", "hwp", "pages", "메모", "notepad", "notes", "bear", "craft", "typora", "tot", "onenote"), "DOC"),
    (("powerpoint", "keynote", "canva", "figma", "excel", "numbers", "freeform"), "SLIDE"),
    (("preview", "미리보기", "acrobat", "sumatrapdf", "foxit", "pdf", "zotero", "goodnotes", "notability", "skim"), "PDF"),
    (("chrome", "safari", "arc", "edge", "firefox", "brave", "whale", "vivaldi"), "BROWSER"),
    (("kakaotalk", "카카오톡", "discord", "slack", "telegram", "메시지", "messages", "line", "whatsapp", "teams"), "MESSENGER"),
    (("netflix", "iina", "vlc", "potplayer", "팟플레이어", "quicktime", "spotify", "youtube", "chzzk"), "OTT"),
    (("finder", "system settings", "시스템 설정", "system preferences", "calendar", "캘린더", "reminders", "미리 알림", "todoist", "explorer", "파일 탐색기", "작업 관리자", "studyaicollector", "연구 데이터 수집 도우미"), "SYSTEM"),
)


def lookup_app_group(app_id: str, app_name: str) -> str:
    """
    탭 제목·URL 참조 없이 오직 app_id(macOS bundle_id / Windows .exe)와 app_name만으로 창 그룹 태그를 반환합니다.
    """
    b_low = (app_id or "").strip().lower()
    if b_low in BUNDLE_ID_EXACT_MAP:
        return BUNDLE_ID_EXACT_MAP[b_low]

    if b_low.startswith("com.jetbrains."):
        return "IDE"

    a_low = (app_name or "").strip().lower()
    haystack = f"{b_low} {a_low}"
    for keywords, tag in APP_NAME_KEYWORD_RULES:
        if any(kw in haystack for kw in keywords):
            return tag

    return "UNKNOWN"
