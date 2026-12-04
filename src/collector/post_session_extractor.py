"""
공부시간 측정 AI 앱 (v2) — 종료 설문용 다목적 창(6분류×10종=60종) 및 30초~5분 순수 무입력 자동 추출기

명세 기준: docs/03_2_데이터_수집기.md §3-4
  1) 일반 앱은 `bundle_id / app_name` 단위로, 웹 브라우저는 `url_domain + url_path_depth1`
     (미수집 환경에서는 탭 제목 접미사) 단위로 쪼개어 체류 시간을 합산합니다.
  2) 명백한 본업/준비/딴짓 창은 자동 패스하고, 다목적 사전(60종) 및 미등록(UNKNOWN) 창 중
     체류시간 상위 최대 3개만 앱별 맞춤 선택지와 함께 반환합니다.
  3) 무입력 구간은 `30~300초(30초~5분)` 범위에서 AI 응답 대기(클릭·Enter 전송 직후, 타 앱 전환/커서 대기 포함)·
     터미널/CPU 연산 대기·전면 영상 시청 구간을 자동 제외한 뒤 최신순 최대 3개를 반환합니다.
"""

from __future__ import annotations

import csv
import os
from typing import Any

# =====================================================================
# 브라우저 식별자 및 자동 패스(명백한 창) 화이트·블랙리스트
# =====================================================================

BROWSER_BUNDLE_IDS: frozenset[str] = frozenset(
    {
        "com.google.chrome",
        "com.apple.safari",
        "company.thebrowser.browser",
        "company.thebrowser.dia",
        "com.brave.browser",
        "com.microsoft.edgemac",
        "org.mozilla.firefox",
        "com.naver.whale",
        "com.vivaldi.vivaldi",
        "app.zen-browser.zen",
        # Windows .exe 공통 식별자
        "chrome.exe",
        "msedge.exe",
        "whale.exe",
        "firefox.exe",
        "brave.exe",
        "vivaldi.exe",
        "arc.exe",
        "zen.exe",
    }
)

BROWSER_APP_KEYWORDS: tuple[str, ...] = (
    "safari",
    "chrome",
    "arc",
    "edge",
    "firefox",
    "brave",
    "whale",
    "vivaldi",
)

# 설문 미노출: 명백한 순수 개발/시스템/음악/수집기 앱 (소문자 bundle_id 및 app_name 키워드)
CLEAR_CUT_BUNDLE_IDS: frozenset[str] = frozenset(
    {
        # 순수 코드 에디터 (AI 결합형 제외)
        "com.microsoft.vscode",
        "com.microsoft.vscodeinsiders",
        "com.apple.dt.xcode",
        "com.jetbrains.pycharm",
        "com.jetbrains.pycharm.ce",
        "com.jetbrains.intellij",
        "com.jetbrains.intellij.ce",
        "com.jetbrains.webstorm",
        "com.jetbrains.clion",
        "com.jetbrains.goland",
        "com.jetbrains.dataspell",
        "com.sublimetext.4",
        "com.google.android.studio",
        # 일반 터미널 (Warp 제외)
        "com.apple.terminal",
        "com.googlecode.iterm2",
        "com.mitchellh.ghostty",
        "org.alacritty",
        "net.kovidgoyal.kitty",
        # 전용 문서·서지 (용도 명확)
        "com.microsoft.word",
        "com.hancom.office.hwp",
        "com.apple.iwork.pages",
        "abnerworks.typora",
        "org.zotero.zotero",
        "net.sourceforge.skim-app.skim",
        "com.readdle.pdfexpert-mac",
        "com.apple.ibooksx",
        # 전용 AI 데스크톱 앱 (C4/C9 명확)
        "com.openai.chat",
        "com.anthropic.claudefordesktop",
        "com.google.geminimacos",
        "ai.perplexity.mac",
        # 명백한 작업 준비(R1) / OS 유틸
        "com.apple.finder",
        "com.apple.systempreferences",
        "com.apple.settings",
        "com.apple.activitymonitor",
        "com.apple.ical",
        "com.apple.reminders",
        "com.todoist.mac.todoist",
        "com.apple.appstore",
        "com.apple.loginwindow",
        "com.apple.dock",
        "org.python.python",
        # 음악 전용 / OTT 전용 앱
        "com.spotify.client",
        "com.apple.music",
        "com.apple.tv",
    }
)

CLEAR_CUT_APP_KEYWORDS: tuple[str, ...] = (
    "visual studio code",
    "vscode",
    "pycharm",
    "intellij",
    "xcode",
    "터미널",
    "terminal",
    "iterm",
    "finder",
    "시스템 설정",
    "system settings",
    "캘린더",
    "calendar",
    "미리 알림",
    "reminders",
    "spotify",
    "melon",
    "멜론",
    "dock",
    "loginwindow",
    "python",
)

# 설문 미노출: 명백한 웹사이트 도메인 키워드 (학술·인강·전용AI·웹툰·쇼핑·OTT·음악)
CLEAR_CUT_DOMAINS: tuple[str, ...] = (
    # 전용 AI 웹
    "chatgpt.com",
    "openai.com",
    "claude.ai",
    "gemini.google.com",
    "perplexity.ai",
    "wrtn.ai",
    # 학술 · 공식문서 · 코딩문제 · 인강 전용
    "scholar.google",
    "arxiv.org",
    "dbpia.co.kr",
    "riss.kr",
    "kci.go.kr",
    "pubmed.ncbi",
    "ieee.org",
    "acm.org",
    "sciencedirect.com",
    "springer.com",
    "nature.com",
    "stackoverflow.com",
    "stackexchange.com",
    "docs.python.org",
    "developer.apple.com",
    "developer.mozilla.org",
    "react.dev",
    "pytorch.org",
    "acmicpc.net",
    "programmers.co.kr",
    "leetcode.com",
    "coursera.org",
    "edx.org",
    "udemy.com",
    "inflearn.com",
    "fastcampus.co.kr",
    "nomadcoders.co",
    "ebsi.co.kr",
    "megastudy.net",
    "etoos.com",
    "mimacstudy.com",
    # 웹툰 · 웹소설 (D5 확정)
    "comic.naver.com",
    "series.naver.com",
    "page.kakao.com",
    "webtoon.kakao.com",
    "ridibooks.com",
    "munpia.com",
    "novelpia.com",
    "toki",
    "newtoki",
    # 숏폼 · OTT · 음악 · 쇼핑 (D2 / D6 / D3 확정)
    "tiktok.com",
    "netflix.com",
    "tving.com",
    "wavve.com",
    "watcha.com",
    "disneyplus.com",
    "coupangplay.com",
    "laftel.net",
    "music.youtube.com",
    "melon.com",
    "genie.co.kr",
    "bugs.co.kr",
    "coupang.com",
    "musinsa.com",
    "29cm.co.kr",
    "oliveyoung.co.kr",
    "zigzag.kr",
    "ably.Style",
    "aliexpress.com",
    "temu.com",
    "gmarket.co.kr",
    "11st.co.kr",
    "baemin.com",
)

# =====================================================================
# 6대 다목적 창 카테고리별 선택지 정의 (22종 클래스 직결 매핑)
# =====================================================================

CATEGORY_OPTIONS: dict[str, list[tuple[str, str]]] = {
    "VIDEO_STREAM": [
        ("🎧 강의·수업·세미나 수강", "C7"),
        ("🔎 과제·개발 참고용 짧은 확인", "C5"),
        ("🎵 BGM·노동요·백색소음 재생", "BGM_AUDIO"),
        ("🍿 휴식·재미용 영상 시청", "D6"),
    ],
    "ALL_IN_ONE_DOC": [
        ("✍️ 본문 초고 쭉 작성·정리", "C1"),
        ("🛠️ 글·논리·수식 다듬기(퇴고)", "C2"),
        ("📖 적어둔 노트·자료 정독", "C6"),
        ("🗂️ 일정·할일·표·템플릿 정리", "R1"),
        ("🏠 사적 기록·개인 용무", "NON_STUDY"),
    ],
    "HYBRID_AI_IDE": [
        ("💻 직접 코드 작성·구현", "X1_X2"),
        ("🐛 에러 디버깅·실행 검증", "X3"),
        ("👀 코드·문서 읽기(리뷰)", "X4_C6"),
        ("🤖 AI와 채팅·설계 협업", "C4"),
    ],
    "GENERAL_WEB_SNS": [
        ("🔎 공부·본업 자료 검색(리서치)", "C5"),
        ("📖 전공·기술 글 깊게 정독", "C6"),
        ("🌐 휴식용 웹서핑·커뮤·쇼핑", "D3"),
        ("📸 SNS 피드 구경", "D4"),
    ],
    "SLIDE_DESIGN_VIEWER": [
        ("🎨 슬라이드·도식·디자인 직접 제작", "C3"),
        ("📖 강의안·교재·기획서 정독", "C6"),
        ("🗂️ 서식·레이아웃·파일만 정리", "R1"),
    ],
    "MESSENGER_MAIL_MEET": [
        ("💬 친구·지인 사적 채팅", "D1"),
        ("💼 팀플·스터디·업무 논의", "WORK_COMM"),
        ("🎧 실시간 온라인 수업·세미나", "C7"),
        ("🗂️ 밀린 알림·메일함·일정 정리", "R1"),
    ],
    "UNKNOWN_APP": [
        ("📚 본업 공부·전공 실습", "STUDY_WORK"),
        ("📖 교재·문서 열람(정독)", "C6"),
        ("🎧 인강·수업 전용 플레이어", "C7"),
        ("🗂️ 파일·환경 세팅 정리", "R1"),
        ("🎮 게임·휴식·딴짓", "DISTRACTION"),
    ],
}

# =====================================================================
# 6대 카테고리 × 각 10종 사전 매칭 테이블 (docs/03_2_2_다목적창_사전정의.md 1:1 대응)
# =====================================================================

# (매칭 도메인 키워드 튜플, 카테고리 ID, 표시 이름)
DOMAIN_AMBIGUOUS_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    # 1. 다목적 영상·스트리밍 (웹 7종)
    (("youtube.com", "youtu.be"), "VIDEO_STREAM", "🎬 YouTube"),
    (("chzzk.naver.com",), "VIDEO_STREAM", "🎬 치지직(Chzzk)"),
    (("twitch.tv",), "VIDEO_STREAM", "🎬 Twitch"),
    (("sooplive.co.kr", "afreecatv.com"), "VIDEO_STREAM", "🎬 SOOP"),
    (("tv.naver.com",), "VIDEO_STREAM", "🎬 Naver TV"),
    (("vimeo.com",), "VIDEO_STREAM", "🎬 Vimeo"),
    (("bilibili.com",), "VIDEO_STREAM", "🎬 Bilibili"),
    # 2. 올인원 문서·시트 웹
    (("notion.so", "notion.site"), "ALL_IN_ONE_DOC", "📝 Notion(웹)"),
    (("docs.google.com/spreadsheets",), "ALL_IN_ONE_DOC", "📊 Google Sheets"),
    (("docs.google.com/document", "drive.google.com"), "ALL_IN_ONE_DOC", "📝 Google Docs/Drive"),
    (("onenote.com",), "ALL_IN_ONE_DOC", "📝 OneNote(웹)"),
    # 3. AI 결합형 코드·연구 플랫폼 웹
    (("github.com",), "HYBRID_AI_IDE", "🤖 GitHub"),
    (("colab.research.google.com",), "HYBRID_AI_IDE", "🤖 Google Colab"),
    (("localhost:8888", "127.0.0.1:8888"), "HYBRID_AI_IDE", "🤖 Jupyter"),
    (("huggingface.co", "kaggle.com"), "HYBRID_AI_IDE", "🤖 HuggingFace/Kaggle"),
    (("replit.com", "codesandbox.io", "stackblitz.com"), "HYBRID_AI_IDE", "🤖 웹 IDE"),
    (("gitlab.com", "bitbucket.org"), "HYBRID_AI_IDE", "🤖 GitLab/Bitbucket"),
    # 5. 슬라이드·디자인·화이트보드 웹
    (("docs.google.com/presentation", "powerpoint.office.com"), "SLIDE_DESIGN_VIEWER", "🎨 웹 슬라이드"),
    (("canva.com",), "SLIDE_DESIGN_VIEWER", "🎨 Canva"),
    (("figma.com",), "SLIDE_DESIGN_VIEWER", "🎨 Figma"),
    (("miro.com",), "SLIDE_DESIGN_VIEWER", "🎨 Miro"),
    (("miricanvas.com",), "SLIDE_DESIGN_VIEWER", "🎨 미리캔버스"),
    (("diagrams.net", "excalidraw.com"), "SLIDE_DESIGN_VIEWER", "🎨 다이어그램 툴"),
    # 6. 메신저·메일·화상회의 웹
    (("discord.com",), "MESSENGER_MAIL_MEET", "💬 Discord(웹)"),
    (("slack.com",), "MESSENGER_MAIL_MEET", "💬 Slack(웹)"),
    (("teams.microsoft.com",), "MESSENGER_MAIL_MEET", "💬 Teams(웹)"),
    (("mail.google.com",), "MESSENGER_MAIL_MEET", "✉️ Gmail"),
    (("mail.naver.com", "mail.daum.net"), "MESSENGER_MAIL_MEET", "✉️ 네이버/다음 메일"),
    (("outlook.live.com", "outlook.office.com"), "MESSENGER_MAIL_MEET", "✉️ Outlook(웹)"),
    (("zoom.us", "meet.google.com"), "MESSENGER_MAIL_MEET", "🎙️ 화상회의(웹)"),
    # 4. 범용 검색·블로그·위키·커뮤니티·SNS (10종)
    (("google.com", "google.co.kr", "bing.com"), "GENERAL_WEB_SNS", "🌐 Google/Bing 검색"),
    (("naver.com", "daum.net"), "GENERAL_WEB_SNS", "🌐 Naver/Daum"),
    (("velog.io", "tistory.com", "medium.com", "brunch.co.kr", "blog.naver.com"), "GENERAL_WEB_SNS", "🌐 블로그"),
    (("namu.wiki", "wikipedia.org"), "GENERAL_WEB_SNS", "🌐 위키(나무/백과)"),
    (("reddit.com", "quora.com"), "GENERAL_WEB_SNS", "🌐 Reddit/Quora"),
    (("everytime.kr",), "GENERAL_WEB_SNS", "🌐 에브리타임"),
    (("clien.net", "quasarzone.com", "dcinside.com", "fmkorea.com", "ruliweb.com"), "GENERAL_WEB_SNS", "🌐 커뮤니티"),
    (("x.com", "twitter.com", "threads.net"), "GENERAL_WEB_SNS", "🌐 X/Threads"),
    (("instagram.com",), "GENERAL_WEB_SNS", "🌐 Instagram"),
    (("pinterest.com", "behance.net", "dribbble.com"), "GENERAL_WEB_SNS", "🌐 Pinterest/레퍼런스"),
)

# 데스크톱 앱 매칭 테이블: (bundle_id/app_name 소문자 키워드 튜플, 카테고리 ID, 아이콘)
DESKTOP_AMBIGUOUS_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    # 1. 로컬 미디어 플레이어 (3종)
    (("com.colliderli.iina", "iina"), "VIDEO_STREAM", "🎬"),
    (("org.videolan.vlc", "vlc"), "VIDEO_STREAM", "🎬"),
    (("com.apple.quicktimeplayerx", "quicktime"), "VIDEO_STREAM", "🎬"),
    # 2. 올인원 문서·노트·시트 앱 (10종)
    (("notion.id", "notion"), "ALL_IN_ONE_DOC", "📝"),
    (("md.obsidian", "obsidian"), "ALL_IN_ONE_DOC", "📝"),
    (("com.microsoft.excel", "excel", "com.apple.iwork.numbers", "numbers"), "ALL_IN_ONE_DOC", "📊"),
    (("com.apple.notes", "메모", "notes"), "ALL_IN_ONE_DOC", "📝"),
    (("com.microsoft.onenote", "onenote"), "ALL_IN_ONE_DOC", "📝"),
    (("com.timebase.goodnotesmac", "goodnotes", "com.gingerlabs.notabilitymac", "notability"), "ALL_IN_ONE_DOC", "📝"),
    (("com.lukilabs.lukiapp", "craft", "net.shinyfrog.bear", "bear"), "ALL_IN_ONE_DOC", "📝"),
    (("com.iconfactory.tot", "tot", "com.apple.textedit", "텍스트 편집기", "textedit", "notepad.exe", "notepad", "메모장"), "ALL_IN_ONE_DOC", "📝"),
    (("com.electron.logseq", "logseq", "com.getupnote.desktop", "upnote", "evernote"), "ALL_IN_ONE_DOC", "📝"),
    # 3. AI 결합형 IDE·터미널 앱
    (("com.google.antigravity", "antigravity"), "HYBRID_AI_IDE", "🤖"),
    (("com.todesktop.230313mzl4w4u92", "com.cursor.cursor", "cursor"), "HYBRID_AI_IDE", "🤖"),
    (("com.exafunction.windsurf", "windsurf", "dev.zed.zed", "zed"), "HYBRID_AI_IDE", "🤖"),
    (("com.github.githubclient", "github desktop"), "HYBRID_AI_IDE", "🤖"),
    (("org.jupyter.jupyterlab-desktop", "jupyter"), "HYBRID_AI_IDE", "🤖"),
    (("dev.warp.warp-stable", "warp"), "HYBRID_AI_IDE", "🤖"),
    # 5. 슬라이드·디자인·뷰어 앱
    (("com.microsoft.powerpoint", "powerpoint"), "SLIDE_DESIGN_VIEWER", "🎨"),
    (("com.apple.iwork.keynote", "keynote"), "SLIDE_DESIGN_VIEWER", "🎨"),
    (("com.canva.canvaeditor", "canva"), "SLIDE_DESIGN_VIEWER", "🎨"),
    (("com.figma.desktop", "figma"), "SLIDE_DESIGN_VIEWER", "🎨"),
    (("com.apple.freeform", "freeform"), "SLIDE_DESIGN_VIEWER", "🎨"),
    (("com.apple.preview", "미리보기", "preview"), "SLIDE_DESIGN_VIEWER", "📄"),
    (("com.adobe.reader", "com.adobe.acrobat.pro", "acrobat"), "SLIDE_DESIGN_VIEWER", "📄"),
    # 6. 메신저·메일·화상회의 앱
    (("com.kakao.kakaotalkmac", "kakaotalk", "카카오톡"), "MESSENGER_MAIL_MEET", "💬"),
    (("com.hnc.discord", "discord"), "MESSENGER_MAIL_MEET", "💬"),
    (("com.tinyspeck.slackmacgap", "slack"), "MESSENGER_MAIL_MEET", "💬"),
    (("com.microsoft.teams2", "teams"), "MESSENGER_MAIL_MEET", "💬"),
    (("com.apple.mobilesms", "메시지", "messages", "jp.naver.line.mac", "ru.keepcoder.telegram", "telegram", "whatsapp"), "MESSENGER_MAIL_MEET", "💬"),
    (("com.apple.mail", "mail", "com.microsoft.outlook", "outlook"), "MESSENGER_MAIL_MEET", "✉️"),
    (("us.zoom.xos", "zoom", "com.cisco.webexmeetingsapp", "webex"), "MESSENGER_MAIL_MEET", "🎙️"),
)

# URL 도메인 미수집 시 탭 제목 꼬리표 폴백 규칙
TITLE_SUFFIX_FALLBACK: tuple[tuple[str, str, str], ...] = (
    ("youtube", "youtube.com", "/watch"),
    ("치지직", "chzzk.naver.com", "/"),
    ("notion", "notion.so", "/"),
    ("github", "github.com", "/"),
    ("colab", "colab.research.google.com", "/"),
    ("나무위키", "namu.wiki", "/"),
    ("위키백과", "wikipedia.org", "/"),
    ("wikipedia", "wikipedia.org", "/"),
    ("velog", "velog.io", "/"),
    ("google 검색", "google.com", "/search"),
    ("google search", "google.com", "/search"),
    ("naver", "naver.com", "/"),
    ("네이버", "naver.com", "/"),
    ("에브리타임", "everytime.kr", "/"),
    ("reddit", "reddit.com", "/"),
    ("instagram", "instagram.com", "/"),
    ("pinterest", "pinterest.com", "/"),
    ("canva", "canva.com", "/"),
    ("figma", "figma.com", "/"),
    ("gmail", "mail.google.com", "/"),
    ("뉴토끼", "toki.webtoon", "/webtoon"),
    ("네이버 웹툰", "comic.naver.com", "/webtoon"),
    ("카카오페이지", "page.kakao.com", "/"),
    ("chatgpt", "chatgpt.com", "/"),
    ("claude", "claude.ai", "/"),
    ("gemini", "gemini.google.com", "/"),
)

AI_CONTEXT_HINTS: tuple[str, ...] = (
    "chatgpt",
    "openai",
    "claude",
    "gemini",
    "perplexity",
    "antigravity",
    "cursor",
    "windsurf",
    "warp",
)


def _is_browser(bundle_id: str, app_name: str) -> bool:
    b_low = (bundle_id or "").strip().lower()
    if b_low in BROWSER_BUNDLE_IDS:
        return True
    a_low = (app_name or "").strip().lower()
    return any(k in a_low for k in BROWSER_APP_KEYWORDS)


def _infer_domain_from_title(title: str) -> tuple[str, str]:
    t_low = (title or "").strip().lower()
    if not t_low or t_low in {"시작 페이지", "새 탭", "new tab", "start page", "빈 페이지"}:
        return ("", "")
    for kw, dom, path1 in TITLE_SUFFIX_FALLBACK:
        if kw in t_low:
            return (dom, path1)
    return ("", "")


def _classify_virtual_window(
    bundle_id: str,
    app_name: str,
    url_domain: str,
    url_path1: str,
    title: str,
) -> tuple[str, str, str] | None:
    """
    단일 창 컨텍스트 스냅샷을 판별해 다목적/미등록 대상이면
    (target_key, category_id, display_name)을 반환하고, 명백한 창이면 None을 반환합니다.
    """
    b_low = (bundle_id or "").strip().lower()
    a_clean = (app_name or "Unknown").strip()
    a_low = a_clean.lower()

    # 1) 웹 브라우저: 내부 탭 도메인 + 1차 경로 기준으로 쪼개어 판별
    if _is_browser(b_low, a_low):
        dom = (url_domain or "").strip().lower()
        path1 = (url_path1 or "").strip().lower()
        if not dom:
            dom, inferred_p = _infer_domain_from_title(title)
            if not path1:
                path1 = inferred_p
        if not dom:
            return None

        # 경로 기반 즉시 패스: 쇼츠/릴스/웹툰은 명백한 D2/D5이므로 설문 제외
        if path1 in {"/shorts", "/reels", "/webtoon"} or "/shorts" in path1 or "/webtoon" in path1:
            return None

        # 대학교 LMS / 학술 기관 (*.ac.kr, *.edu) 자동 패스
        if dom.endswith(".ac.kr") or dom.endswith(".edu"):
            return None

        # 명백한 화이트/블랙리스트 도메인 자동 패스
        if any(cd in dom for cd in CLEAR_CUT_DOMAINS):
            return None

        full_url_probe = f"{dom}{path1}"
        for dom_kws, cat_id, disp_label in DOMAIN_AMBIGUOUS_RULES:
            if any(dk in full_url_probe for dk in dom_kws):
                return (f"web:{disp_label}", cat_id, f"{disp_label} ({a_clean})")

        # 사전에 없는 일반 웹 도메인도 범용 웹(GENERAL_WEB_SNS)으로 분류하여 용도 확인
        return (f"web:{dom}", "GENERAL_WEB_SNS", f"🌐 {dom} ({a_clean})")

    # 2) 일반 데스크톱 앱: 명백한 순수 개발/시스템/음악 앱 자동 패스
    if b_low in CLEAR_CUT_BUNDLE_IDS:
        return None
    haystack = f"{b_low} {a_low}"
    if any(ck in haystack for ck in CLEAR_CUT_APP_KEYWORDS):
        return None

    # 60종 다목적 데스크톱 사전 매칭
    for kws, cat_id, icon in DESKTOP_AMBIGUOUS_RULES:
        if any(kw in haystack for kw in kws):
            return (f"app:{b_low or a_low}", cat_id, f"{icon} {a_clean}")

    # 사전에 전혀 없는 낯선 프로그램 -> UNKNOWN_APP
    if a_clean and a_low not in {"unknown", "windowserver", "loginwindow"}:
        return (f"unknown:{b_low or a_low}", "UNKNOWN_APP", f"❓ {a_clean}")
    return None


def extract_ambiguous_windows(
    session_dir: str,
    end_mono_ns: int,
    session_duration_sec: float,
    max_items: int = 3,
    chunk_dirs: list[str] | None = None,
    start_mono_ns: int = 0,
) -> list[dict[str, Any]]:
    """
    `3_window_context.csv`를 읽어 다목적·미등록 창별 누적 체류시간과 대표 제목을 계산하고
    체류시간 상위 최대 3개 항목을 반환합니다. (롤링 다중 청크 및 설문 구간 슬라이싱 지원)
    """
    dirs = chunk_dirs if chunk_dirs else [session_dir]
    rows: list[dict[str, str]] = []
    for d in dirs:
        win_csv = os.path.join(d, "3_window_context.csv")
        if not os.path.isfile(win_csv):
            continue
        try:
            with open(win_csv, "r", encoding="utf-8-sig", newline="") as f:
                rows.extend(list(csv.DictReader(f)))
        except Exception:
            continue

    if not rows:
        return []

    rows.sort(key=lambda r: int(r.get("timestamp_ns") or 0))

    # 표준 15분+ 세션은 90초 컷, 짧은 테스트 세션(<6분)은 비례 축소(최소 15초)하여 검증 지원
    min_dwell_sec = 90.0 if session_duration_sec >= 360.0 else max(15.0, session_duration_sec * 0.25)

    buckets: dict[str, dict[str, Any]] = {}

    for i, r in enumerate(rows):
        try:
            t0_ns = int(r.get("timestamp_ns") or 0)
        except ValueError:
            continue
        if i + 1 < len(rows):
            try:
                t1_ns = int(rows[i + 1].get("timestamp_ns") or t0_ns)
            except ValueError:
                t1_ns = t0_ns
        else:
            t1_ns = max(t0_ns, end_mono_ns)

        if start_mono_ns > 0:
            t0_ns = max(t0_ns, start_mono_ns)
        if end_mono_ns > 0:
            t1_ns = min(t1_ns, end_mono_ns)

        dt_sec = max(0.0, (t1_ns - t0_ns) / 1e9)
        if dt_sec <= 0.0:
            continue

        classified = _classify_virtual_window(
            bundle_id=(r.get("app_id") or r.get("bundle_id") or ""),
            app_name=r.get("app_name", ""),
            url_domain=r.get("url_domain", ""),
            url_path1=r.get("url_path_depth1", ""),
            title=r.get("sanitized_title", ""),
        )
        if classified is None:
            continue

        t_key, cat_id, disp_name = classified
        title_str = (r.get("sanitized_title") or "").strip()

        b = buckets.setdefault(
            t_key,
            {
                "target_key": t_key,
                "category_id": cat_id,
                "display_name": disp_name,
                "dwell_sec": 0.0,
                "title_dwell": {},
            },
        )
        b["dwell_sec"] += dt_sec
        if title_str and not title_str.startswith("[MASKED") and title_str != r.get("app_name", ""):
            b["title_dwell"][title_str] = b["title_dwell"].get(title_str, 0.0) + dt_sec

    qualified = [b for b in buckets.values() if b["dwell_sec"] >= min_dwell_sec]
    qualified.sort(key=lambda x: x["dwell_sec"], reverse=True)

    out: list[dict[str, Any]] = []
    for item in qualified[:max_items]:
        title_map: dict[str, float] = item["title_dwell"]
        rep_title = max(title_map.items(), key=lambda kv: kv[1])[0] if title_map else ""
        opts = CATEGORY_OPTIONS.get(item["category_id"], CATEGORY_OPTIONS["UNKNOWN_APP"])
        out.append(
            {
                "target_key": item["target_key"],
                "category_id": item["category_id"],
                "display_name": item["display_name"],
                "representative_title": rep_title[:42],
                "dwell_sec": round(item["dwell_sec"], 1),
                "options": [{"label": lbl, "class_hint": hint} for lbl, hint in opts],
            }
        )
    return out


def extract_survey_idle_gaps(
    session_dir: str,
    raw_idle_gaps: list[dict[str, Any]],
    bookmarks: list[dict[str, Any]],
    max_items: int = 3,
    chunk_dirs: list[str] | None = None,
    start_mono_ns: int = 0,
) -> list[dict[str, Any]]:
    """
    `30~300초(30초~5분)` 무입력 구간 중 AI 생성 대기(클릭·Enter 전송 직후, 타 앱 커서 대기 포함)·
    시스템/터미널 연산 대기·전면 영상 재생 구간을 자동 제외한 뒤 최신순 최대 3개를 반환합니다. (다중 청크 지원)
    """
    dirs = chunk_dirs if chunk_dirs else [session_dir]

    send_action_ns_list: list[int] = []
    win_snaps: list[tuple[int, str, str, str]] = []
    tel_snaps: list[tuple[int, float, float, float, int, int]] = []

    for d in dirs:
        kb_csv = os.path.join(d, "1_keyboard_events.csv")
        ms_csv = os.path.join(d, "2_mouse_events.csv")
        win_csv = os.path.join(d, "3_window_context.csv")
        tel_csv = os.path.join(d, "4_system_telemetry.csv")

        if os.path.isfile(kb_csv):
            try:
                with open(kb_csv, "r", encoding="utf-8-sig", newline="") as f:
                    for r in csv.DictReader(f):
                        if r.get("event_type") == "key_down" and r.get("key_token") in {"Enter", "NumpadEnter"}:
                            if "mod_mask" in r and r.get("mod_mask") is not None:
                                mod = int(r.get("mod_mask") or 0)
                                shift_only = bool(mod & 1) and not bool(mod & 2)
                            else:
                                mod = int(r.get("modifier_flags") or 0)
                                shift_only = bool(mod & 0x00020000) and not bool(mod & 0x00100000)
                            if not shift_only:
                                send_action_ns_list.append(int(r.get("timestamp_ns") or 0))
            except Exception:
                pass

        if os.path.isfile(ms_csv):
            try:
                with open(ms_csv, "r", encoding="utf-8-sig", newline="") as f:
                    for r in csv.DictReader(f):
                        if r.get("event_type") in {"left_down", "left_up"}:
                            send_action_ns_list.append(int(r.get("timestamp_ns") or 0))
            except Exception:
                pass

        if os.path.isfile(win_csv):
            try:
                with open(win_csv, "r", encoding="utf-8-sig", newline="") as f:
                    for r in csv.DictReader(f):
                        win_snaps.append(
                            (
                                int(r.get("timestamp_ns") or 0),
                                (r.get("app_name") or "").strip(),
                                (r.get("url_domain") or "").strip().lower(),
                                (r.get("sanitized_title") or "").strip(),
                            )
                        )
            except Exception:
                pass

        if os.path.isfile(tel_csv):
            try:
                with open(tel_csv, "r", encoding="utf-8-sig", newline="") as f:
                    for r in csv.DictReader(f):
                        tel_snaps.append(
                            (
                                int(r.get("timestamp_ns") or 0),
                                float(r.get("terminal_tree_cpu_pct") or 0.0),
                                float(r.get("front_app_cpu_pct") or 0.0),
                                float(r.get("gpu_device_util_pct") or 0.0),
                                int(r.get("gpu_video_decoder_active") or 0),
                                int(r.get("is_audio_output_active") or 0),
                            )
                        )
            except Exception:
                pass

    send_action_ns_list.sort()
    win_snaps.sort(key=lambda x: x[0])
    tel_snaps.sort(key=lambda x: x[0])
    if start_mono_ns > 0:
        raw_idle_gaps = [g for g in raw_idle_gaps if int(g.get("end_mono_ns") or 0) >= start_mono_ns]
        bookmarks = [b for b in bookmarks if int(b.get("start_mono_ns") or 0) >= start_mono_ns]

    def _window_at(ts_ns: int, fallback_app: str, fallback_title: str) -> tuple[str, str, str]:
        best_app, best_dom, best_title = fallback_app, "", fallback_title
        for w_ns, app, dom, title in win_snaps:
            if w_ns <= ts_ns:
                best_app, best_dom, best_title = app, dom, title
            else:
                break
        return best_app, best_dom, best_title

    # AI 앱/웹 활성 상태에서 발생한 클릭·Enter 전송 시각 추출 (전송 직후 Tot 등 타 앱으로 넘어가 대기하는 경우 포함)
    ai_send_ns_list: list[int] = []
    for act_ns in send_action_ns_list:
        a_app, a_dom, a_title = _window_at(act_ns, "", "")
        a_ctx = f"{a_app} {a_dom} {a_title}".lower()
        if any(ai_kw in a_ctx for ai_kw in AI_CONTEXT_HINTS):
            ai_send_ns_list.append(act_ns)

    filtered_idles: list[dict[str, Any]] = []
    for g in raw_idle_gaps:
        dur = float(g.get("duration_sec") or 0.0)
        # 정확히 30초~5분(30~300초) 범위만 추출 (30초 미만은 진행 중 행동에 흡수, 5분 초과는 자리이탈)
        if not (30.0 <= dur <= 300.0):
            continue

        s_ns = int(g.get("start_mono_ns") or 0)
        e_ns = int(g.get("end_mono_ns") or 0)
        app_at, dom_at, title_at = _window_at(
            s_ns, str(g.get("active_app", "Unknown")), str(g.get("window_title", ""))
        )
        probe_ctx = f"{app_at} {dom_at} {title_at}".lower()

        # 제외 1: AI 창/웹에서 직전 15초 내 클릭·Enter 전송 후 대기 (전송 직후 Tot 등 타 앱에 커서 올리고 대기하는 C9 포함)
        if any((s_ns - 15_000_000_000) <= en <= (s_ns + 1_000_000_000) for en in ai_send_ns_list):
            continue

        # 구간 내 텔레메트리 슬라이스 확인
        seg_tel = [t for t in tel_snaps if s_ns <= t[0] <= e_ns]
        if seg_tel:
            # 제외 2: 터미널 빌드·코드 실행·로컬 모델 연산 대기 (C9)
            busy_cnt = sum(
                1 for (_ts, t_cpu, f_cpu, gpu_u, _vdec, _aud) in seg_tel
                if t_cpu >= 15.0 or f_cpu >= 35.0 or gpu_u >= 35.0
            )
            if busy_cnt >= max(1, len(seg_tel) // 3):
                continue

            # 제외 3: 전면 활성창이 영상 사이트/플레이어이고 미디어 재생 중인 경우 (C7/D6)
            is_video_ctx = any(
                vk in probe_ctx
                for vk in ("youtube", "youtu.be", "netflix", "tving", "wavve", "inflearn", "coursera", "udemy", "iina", "vlc", "potplayer", "chzzk", "twitch")
            )
            media_on_cnt = sum(1 for t in seg_tel if t[4] == 1 or t[5] == 1)
            if is_video_ctx and media_on_cnt >= max(1, len(seg_tel) // 2):
                continue

        enriched = dict(g)
        enriched["active_app"] = f"{app_at} [{dom_at}]" if dom_at else app_at
        enriched["window_title"] = title_at
        filtered_idles.append(enriched)

    # 북마크 + 순수 30초~5분 무입력 결합 후 최신순(start_mono_ns 내림차순) 최대 3개 선택
    combined = list(bookmarks) + filtered_idles
    combined.sort(key=lambda x: int(x.get("start_mono_ns") or 0), reverse=True)
    return combined[:max_items]
