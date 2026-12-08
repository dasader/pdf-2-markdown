import csv
import hashlib
import html
import json
import os
import re
import subprocess
import unicodedata
import zipfile
from html.parser import HTMLParser
from pathlib import Path

import pypdfium2  # docling이 이미 의존하는 PDF 백엔드


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_pdf(head: bytes) -> bool:
    return head[:5] == b"%PDF-"


# 텍스트 레이어 표본 페이지 수. 앞뒤 표지·간지는 원래 비어 있으므로 문서 전체에
# 고르게 흩어 뽑는다. 13페이지 안팎이면 500페이지 문서에서도 수십 ms.
_TEXT_PROBE_PAGES = 12


# 텍스트 레이어가 깨진 PDF의 판별선. ToUnicode CMap 없는 Identity-H CID 폰트로
# 조판된 PDF는 글자가 아니라 글리프 번호가 그대로 추출돼 제어문자 범벅이 된다
# (실측: 한 정부보고서 221p에서 비공백 문자의 40.1%). 임베드 폰트에 cmap·post
# 테이블도 없어 어떤 추출기로도 글자를 되살릴 수 없다 — OCR 말고는 방법이 없다.
# 정상 PDF는 이 비율이 0.0%다(영문 44p·57p, 한글 940p, 픽스처 실측).
MAX_CTRL_RATIO = 0.05


def probe(path) -> tuple[int, int, float]:
    """(페이지 수, 표본 텍스트 길이, 제어문자 비율). 빈 PDF·스캔본·깨진 텍스트 판별용.

    do_ocr=False인 이 파이프라인에서 스캔본(이미지) PDF는 예외 없이 '성공'하고
    텅 빈 doc.md를 돌려준다. 텍스트 레이어가 깨진 PDF는 한술 더 떠 수백 KB짜리
    쓰레기 마크다운으로 '성공'한다. 둘 다 업로드 시점에 걸러야 사용자가 몇 분을
    기다린 끝에 못 쓸 결과를 받는 일이 없다.
    """
    doc = pypdfium2.PdfDocument(path)
    try:
        n = len(doc)
        if not n:
            return 0, 0, 0.0
        step = max(1, n // _TEXT_PROBE_PAGES)
        # 공백을 모두 턴 뒤 세므로 " " 미만 = \t\n\r이 아닌 진짜 제어문자다.
        body = "".join("".join(doc[i].get_textpage().get_text_bounded().split())
                       for i in range(0, n, step))
        if not body:
            return n, 0, 0.0
        return n, len(body), sum(c < " " for c in body) / len(body)
    finally:
        doc.close()


# 변환 결과물이 달라지는 변경을 하면 올린다. opts_hash에 섞이므로 find_cached가 옛
# 결과를 더는 찾지 못해 캐시가 자연히 무효화된다(수동 삭제 불필요).
#   rev 2: docling 기본 백엔드로 복귀(pypdfium 백엔드가 한글 음절을 중복 삽입) +
#          마크다운 HTML 언이스케이프
#   rev 3: generate_picture_images 복구 — rev 2 캐시에는 그림이 없다
#   rev 4: 표 CSV를 utf-8-sig로 저장(Excel 한글 깨짐) + 공문서 불릿 기호를 들여쓰기로
#   rev 5: PDF 자간(letter-spacing)으로 음절이 벌어진 텍스트 되붙이기("글 로 벌"→"글로벌")
#          + 구두점 주변 과잉 공백 정리("산 · 학 · 연"→"산·학·연", "( 연 )"→"(연)")
#          + 심볼폰트 불릿 'l'(▪) 정리("- l 내용"→"- 내용")
#   rev 6: 제목 규칙(번호/제목이 갈린 제목 병합, 번호·기호로 계층 복원) + 불릿 규칙
#          (◇◆▷▶·soft hyphen·¡Ÿ 기호 추가, 반복 기호, 기호 없는 항목은 자식으로,
#          각주/비고 줄은 불릿 해제, 잘린 항목 이어붙이기, 목록 깊이 정규화) +
#          PUA 글리프 제거 + 어절 자간 잔재("체계성  -  부처") 정리
#   rev 7: docling-parse 7.8.1 — 붙어 나오던 한글 어절이 풀리고 목차 표의 쪽번호가
#          제 셀로 들어간다. 본문이 달라지므로 7.7.0으로 만든 캐시는 버려야 한다.
#   rev 8: 출력에 영향을 주는 의존성 고정(docling-parse 7.24.2 등, requirements.txt).
#          그동안 docling-parse가 >=7.8.1로 떠 있어 빌드 시점마다 결과가 달랐다 —
#          rev 7 캐시가 어느 버전으로 만들어졌는지 알 수 없어 버린다.
#   rev 9: PDF 텍스트 레이어 대조 교정(줄바꿈으로 끊긴 어절 잇기, 지어낸 목록 번호 제거)
#          + 쪽을 넘어 갈린 표 잇기 + 표 패딩 제거(compact_tables) + 목차 점선 접기
CONVERTER_REV = 9


# 변환 엔진. 업로드할 때 고른다(웹 설정 팝업, API의 engine 필드). 두 엔진을 병행 평가 중.
ENGINES = ("kordoc", "docling")
DEFAULT_ENGINE = "kordoc"


def opts_hash(include_images: bool, include_tables_csv: bool, engine: str = DEFAULT_ENGINE) -> str:
    # docling일 땐 엔진을 키에 넣지 않는다 — 엔진 선택이 생기기 전 캐시 키가 그대로 유지된다.
    eng = "" if engine == "docling" else f"engine={engine};"
    key = f"rev={CONVERTER_REV};{eng}img={int(include_images)};csv={int(include_tables_csv)}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def decode_opts(h: str) -> tuple[bool, bool, str] | None:
    """opts_hash → (이미지, CSV, 엔진). 잡에는 해시만 저장하므로 조합을 되짚는다.
    ponytail: 8조합 역산, 옵션이 더 늘면 jobs에 컬럼을 추가한다."""
    return next(((i, c, e) for e in ENGINES for i in (True, False) for c in (True, False)
                 if opts_hash(i, c, e) == h), None)


# 공문서 불릿 기호 → 목록 깊이. docling은 이 기호를 본문 글자로 남기므로 "- ㅇ 내용"
# 처럼 불릿이 겹쳐 보인다. 기호를 지우고 그 계층을 들여쓰기로 옮긴다.
# ①②③·⇨는 순번·지시 정보를 담고 있어 기호를 지우면 뜻이 사라진다 — 목록에서 제외.
# ­(soft hyphen): 공문서 하위 불릿 '-'가 이 코드포인트로 조판돼 그대로 추출된다.
# 눈에는 보통 하이픈과 같아 보이지만 마크다운에는 보이지 않는 글자로 남는다.
# ¡(U+00A1)·Ÿ(U+0178): 심볼폰트 불릿이 라틴 글자로 추출된 것. 한글 공문서에 이 글자가
# 본문으로 나올 일은 없다(실측: 한 문서에서 각각 228개, 26개).
_BULLET_DEPTH = {"□": 0, "ㅁ": 0, "■": 0, "◇": 0, "◆": 0,
                 "ㅇ": 1, "○": 1, "◦": 1, "●": 1, "▷": 1, "▶": 1, "¡": 1, "Ÿ": 1,
                 "▪": 2, "-": 2, "­": 2}
# re.escape: 기호 목록에 '-'가 섞여 있어 문자클래스에서 범위로 읽히면 안 된다.
_BULLET_CLASS = f"[{re.escape(''.join(_BULLET_DEPTH))}]"
# docling이 이미 들여쓴 줄도 받고, 같은 기호가 두 번 찍힌 조판도 벗긴다(실측 페이지
# 머리말: "- ▪ ▪   2025년도 …"). 반복은 공백으로 갈렸을 때만 인정해야 "- ㅇ ㅇㅇ은행"의
# 본문 첫 글자를 기호로 먹지 않는다.
_BULLET_RE = re.compile(rf"^ *- ({_BULLET_CLASS})(?:(?: +\1)+ +| *)(.*)$")
# 내용 없이 기호만 남은 줄. docling이 빈 체크박스("- [] ¡")로 내보내는 서식도 포함.
_BARE_SYMBOL_RE = re.compile(rf"^ *(?:- )?(?:\[.?\] )?{_BULLET_CLASS} *$")
# 심볼폰트 잔재 중 목록으로 못 바꾸는 것(표 셀 안 등)은 눈에 보이는 불릿으로만 바꾼다.
_LEFTOVER_SYMBOLS = ("¡", "Ÿ")
# 사유 영역(PUA) 글리프: 심볼폰트 문자가 매핑 없이 그대로 나온 것. 뜻이 없으니 지운다.
_PUA_RE = re.compile("[-] *")

# 심볼폰트 불릿(Wingdings 'l'=속 채운 사각 ▪)이 본문 글자 'l'로 추출돼 "- l 내용"으로
# 나온다(공문서 하위 불릿에 흔함). 반드시 뒤 공백/줄끝을 요구해 실제 'l'로 시작하는
# 낱말("- long term ...")을 오검하지 않는다. 부모 없는 최상위라 0단계로 둔다.
_LBULLET_RE = re.compile(r"^- l(?: (.*))?$")

# 순번·지시 기호로 시작하는 항목은 기호가 소실된 하위 항목이 아니라 그 자체로 온전한
# 형제 항목이다 — 아래 자식 승격 규칙에서 제외한다.
_ORDINAL_RE = re.compile(r"^[①-⑳→⇒⇨]")


# 각주(*, **)·비고(※)로 시작하는 줄은 목록 항목이 아니라 바로 위 내용의 주석이다.
# docling이 "- ※ …"처럼 불릿으로 승격시키면 본문 항목과 구분이 사라지고, "* …"는
# 마크다운이 불릿으로 렌더해 각주 표시가 통째로 사라진다. 불릿을 떼고 '*'는
# 이스케이프해 글자 그대로 남긴다.
_NOTE_RE = re.compile(r"^(?:- )?(\*{1,2}|※)\s*(?=[^\s*])")


def _as_note(line: str):
    m = _NOTE_RE.match(line)
    if not m:
        return None
    rest = line[m.end():]
    if "*" in m.group(1) and "*" in rest:
        return None                         # "**강조** …" 같은 인라인 서식 — 각주가 아니다
    return m.group(1).replace("*", r"\*") + " " + rest


def _fix_bullets(md: str) -> str:
    out, depth = [], None                   # depth: 직전 기호 항목의 깊이
    for line in md.split("\n"):
        m = _BULLET_RE.match(line)          # 표 행은 '|'로 시작해 매칭되지 않는다
        if (note := _as_note(line)) is not None:
            # 빈 줄이 없으면 마크다운이 각주를 바로 위 목록 항목의 이어진 문장으로
            # 삼켜(lazy continuation) 줄바꿈이 사라진다. 각주는 목록을 끊지 않는다.
            if out and out[-1].strip():
                out.append("")
            line = note
        elif m:
            text, depth = (m.group(2) or "").strip(), _BULLET_DEPTH[m.group(1)]
            if not text:
                depth -= 1                  # 본문은 다음 줄 — 그 줄이 이 기호의 자리를 차지
                continue
            line = "  " * depth + "- " + text
        elif _BARE_SYMBOL_RE.match(line):
            continue
        elif (lm := _LBULLET_RE.match(line)):
            text, depth = (lm.group(1) or "").strip(), 0
            if not text:
                depth = -1
                continue
            line = "- " + text
        elif ((li := _LI_RE.match(line)) and depth is not None
                and not _ORDINAL_RE.match(li.group(2))):
            # 기호 없는 항목 = 직전 기호 항목의 하위. docling은 원문의 하위 불릿('-')을
            # 마크다운 불릿으로 흡수해 기호를 지워버리므로, 들여쓰기만 믿으면 부모와
            # 자식이 뒤집힌다("¡ (위원회 체계)" 밑의 "- R&D 자체평가위원회는 …").
            line = "  " * (depth + 1) + "- " + li.group(2)
        elif line.strip():
            depth = None                    # 목록이 아닌 내용 = 목록 블록의 끝
        out.append(line)
    return "\n".join(out)


# 공문서는 제목 번호를 본문과 다른 텍스트 상자에 찍는다. docling은 그걸 별개 블록으로
# 읽어 "## 2"와 "## 평가방향"을 두 개의 제목으로 내보낸다. 번호만 있는 제목은 뒤따르는
# 제목에 합친다.
_HEAD_RE = re.compile(r"^(#{1,6}) +(\S.*?)\s*$")
_NUM_ONLY = re.compile(r"^(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+|\d+(?:[-–.]\d+)*\.?|[가-힣][.)])$")


def _merge_split_headings(lines: list[str]) -> list[str]:
    out, i = [], 0
    while i < len(lines):
        m = _HEAD_RE.match(lines[i])
        if m and _NUM_ONLY.match(m.group(2)):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1                      # 번호와 제목 사이 빈 줄 건너뛰기
            nxt = _HEAD_RE.match(lines[j]) if j < len(lines) else None
            if nxt and not _NUM_ONLY.match(nxt.group(2)):
                out.append(f"{m.group(1)} {m.group(2)} {nxt.group(2)}")
                i = j + 1
                continue
        out.append(lines[i])
        i += 1
    return out


# docling은 PDF의 시각적 줄바꿈을 그대로 항목 경계로 삼아, 한 문장을 두 개의 불릿으로
# 쪼갠다("… 사업전략 수정," / "추진체계 개편 등을 …"). 앞 항목이 쉼표·가운뎃점·접속사·
# 단독 조사로 끝나면 문장이 안 끝난 것이므로 다음 항목을 이어붙인다. 종결어미로 끝나는
# 정상 항목은 건드리지 않는다.
# ponytail: "…한다"·"…부처의" 뒤에서 잘린 줄은 못 잡는다. 끝 음절이 조사와 같은 명사
# ("성과", "결과", "정의")가 흔해 조사 판별에 형태소 분석이 필요하고, 오검(멀쩡한 두
# 항목을 붙임)이 놓침보다 훨씬 나쁘다. 어절 단위로 확실한 신호만 쓴다.
_UNFINISHED = re.compile(
    r"(?:[,，·･]|적인|하여|되어|(?<![가-힣])(?:및|또는|혹은|그리고|위한|대한|관한|따른|의한|통한"
    r"|이|가|을|를|의|에|와|과|로|으로))$")
# 뒷줄의 시작 신호가 앞줄의 끝 신호보다 안전하다 — 한국어 문장은 어미("하여")나
# 조사·접속사("등", "및")로 시작할 수 없다. 잘린 어절("명문화" / "하여 …")도 잡힌다.
_CONTINUES = re.compile(r"^(?:하여|하고|하는|한다|되어|되고|되는|된다|(?:등|및|또는)(?=\s|$))")
_LI_RE = re.compile(r"^( *)- (\S.*)$")


def _join_wrapped(lines: list[str]) -> list[str]:
    """들여쓰기가 달라도 잇는다 — docling은 잘린 뒷줄을 최상위 항목으로 내보내는 일이
    잦다("  - … 정책관점 혹은" / "- 정책수단에 대한 …"). 자식 항목을 거느린 부모가
    쉼표·접속사로 끝나는 일은 없으므로 깊이를 조건에 넣을 이유가 없다."""
    out = []
    for line in lines:
        m = _LI_RE.match(line)              # 표 행('|')·제목('#')은 매칭되지 않는다
        prev = _LI_RE.match(out[-1]) if out else None
        if (m and prev
                and (_UNFINISHED.search(prev.group(2)) or _CONTINUES.match(m.group(2)))):
            out[-1] += " " + m.group(2)
            continue
        out.append(line)
    return out


def _normalize_depths(lines: list[str]) -> list[str]:
    """목록 블록마다 깊이를 0부터 다시 매긴다.

    마크다운에서 부모 없는 4칸 들여쓰기는 목록이 아니라 **코드 블록**이다. docling은
    PDF의 시각적 여백을 그대로 들여쓰기로 옮겨(제목 바로 밑에 4칸 항목) 본문 한 단락을
    통째로 코드 블록으로 렌더시킨다. 상대 깊이만 살리고 절대값은 버린다.
    """
    out, stack = [], []
    for line in lines:
        m = _LI_RE.match(line)
        if not m:
            if line.strip():
                stack = []                  # 목록이 아닌 내용 = 목록 블록의 끝
            out.append(line)
            continue
        indent = len(m.group(1))
        while stack and indent < stack[-1]:
            stack.pop()
        if not stack or indent > stack[-1]:
            stack.append(indent)
        out.append("  " * (len(stack) - 1) + "- " + m.group(2))
    return out


# 자간 잔재: 강조 조판에서 어절 사이가 두 칸 이상으로 남은 것을 한 칸으로 접는다.
# _despace가 두 칸을 어절 경계 표식으로 쓰므로 반드시 그 뒤에 돌린다. 들여쓰기(목록
# 깊이)는 (?<=\S)로 보존하고, 표 행은 셀 정렬이 깨지지 않게 통째로 건너뛴다.
_INNER_SPACES = re.compile(r"(?<=\S) {2,}")


def _collapse_spaces(lines: list[str]) -> list[str]:
    return [ln if ln.lstrip().startswith("|") else _INNER_SPACES.sub(" ", ln) for ln in lines]


# 공문서 목차 번호 → 제목 깊이. docling은 본문 제목을 전부 같은 레벨(##)로 내보내
# 문서 계층이 통째로 사라진다. 공문서는 번호 형식이 곧 계층이므로 그것으로 되살린다.
_HEAD_LEVELS = (
    (re.compile(r"^[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]"), 1),          # Ⅰ 배경 및 방향
    (re.compile(r"^\d+ *[-–] *\d+"), 3),           # 1-3. 체계성
    (re.compile(r"^[가-힣][.)] "), 3),              # 가. 세부항목
    (re.compile(r"^(?:제 *)?\d+[.장절]?(?: |$)"), 2),  # 1. 평가배경 / 2 평가방향
)
# 제목 앞에 붙은 공문서 불릿 기호("■ 특정평가 목적")도 계층 신호다. 목록에서 쓰는
# 깊이를 그대로 재활용한다(□■◇→h2, ㅇ○▷¡→h3, ▪→h4).
_HEAD_SYMBOL = re.compile(rf"^({_BULLET_CLASS})\s*(\S.*)$")


def _head_level(text: str) -> tuple[int | None, str]:
    """(계층 신호로 읽은 레벨, 기호를 뗀 제목). 신호가 없으면 (None, 원문)."""
    if m := _HEAD_SYMBOL.match(text):
        return _BULLET_DEPTH[m.group(1)] + 2, m.group(2)
    return next((lv for rx, lv in _HEAD_LEVELS if rx.match(text)), None), text


def _relevel_headings(lines: list[str]) -> list[str]:
    heads = [(i, m) for i, ln in enumerate(lines) if (m := _HEAD_RE.match(ln))]
    if len({m.group(1) for _, m in heads}) != 1:
        return lines            # docling이 이미 계층을 구분한 문서 — 그 판단을 존중한다
    leveled = [(i, *_head_level(m.group(2))) for i, m in heads]
    if not any(lv for _, lv, _ in leveled):
        return lines            # 번호도 기호도 없다 — 계층을 지어낼 근거가 없다
    # 무번호 제목은 직전 신호 제목의 한 단계 아래로 둔다. 고정 레벨을 주면 무번호
    # 제목이 기호 제목의 부모인 문서("평가체계" > "¡ 절차")에서 계층이 뒤집힌다.
    # 신호가 아직 없으면(문서 맨 앞) 문서 제목이므로 h1.
    out, signalled, unnumbered = list(lines), 0, None
    for n, (i, level, text) in enumerate(leveled):
        if level is None:
            # 한 섹션 안에서는 무번호 제목의 레벨을 유지한다. 사이에 더 깊은 기호 제목이
            # 끼어도 뒤따르는 무번호 제목은 그 자식이 아니라 앞 무번호 제목의 형제다.
            level = unnumbered or signalled + 1
            if n:
                unnumbered = level      # 맨 앞 제목은 문서 제목이라 기준이 될 수 없다
        else:
            signalled = level
            if level <= (unnumbered or 7):
                unnumbered = None       # 같은 깊이 이상의 신호 제목 = 새 섹션의 시작
        out[i] = "#" * min(level, 6) + " " + text
    return out


# PDF 자간(letter-spacing)으로 한 음절씩 벌어진 텍스트를 되붙인다. 공문서 조판은 강조
# 구간에서 어절 사이를 두 칸, 음절 사이를 한 칸으로 벌리므로 두 칸=어절 경계(→한 칸),
# 한 칸=자간(→제거)로 본다. 음절이 1~2칸 간격으로 4개 이상 이어질 때만 손대므로 정상
# 국문(어절 사이만 한 칸)은 건드리지 않는다. 어절 경계는 1~3칸(강조 조판은 어절을 세 칸
# 까지 벌린다)까지 인정 — 다중 공백은 모두 한 칸으로 접힌다. 다음 음절이 여러 칸이라도
# 정상 어절은 낱 음절이 아니므로 {3,}(4음절 연속) 조건에 걸리지 않아 안전하다.
# ponytail: 자간 경계까지 한 칸뿐이면 어절이 붙는다. 실무 대부분은 두 칸 이상이라 무시.
# (?<![가-힣]): 정상 어절 끝 음절("대한민국 과 학..."의 '국')에서 런이 시작돼 앞 단어를
# 삼키지 않게 한다. 자간 음절은 앞뒤가 공백/비한글로 떨어진 낱 음절이어야 한다.
_SPACED_RUN = re.compile(r"(?<![가-힣])[가-힣](?: {1,3}[가-힣]){3,}")


def _despace(md: str) -> str:
    def collapse(m):  # 두 칸 → 표식, 한 칸 → 삭제, 표식 → 한 칸
        return m.group(0).replace("  ", "\x00").replace(" ", "").replace("\x00", " ")
    return _SPACED_RUN.sub(collapse, md)


# 구두점 주변 과잉 공백 정리(자간과 별개 아티팩트): 가운뎃점("산 · 학 · 연"), 괄호·낫표
# 안쪽 패딩("( 연 )", "｢ 법 ｣"), 연도 약물음표("' 24"→"'24")를 붙인다. 공백만 다루고
# 줄바꿈은 건드리지 않는다. straight quote(' ")의 열림/닫힘은 판별이 모호해 제외한다.
_MIDDOT = re.compile(r" *([·‧⸱・･]) *")   # ･=U+FF65 반각(공문서에서 흔함)
_OPEN = re.compile(r"([｢「『（(\[]) +")
_CLOSE = re.compile(r" +([｣」』）)\]])")
_YEAR = re.compile(r"' +(\d)")


def _tighten(md: str) -> str:
    md = _MIDDOT.sub(r"\1", md)
    md = _OPEN.sub(r"\1", md)
    md = _CLOSE.sub(r"\1", md)
    return _YEAR.sub(r"'\1", md)


# ── PDF 텍스트 레이어를 정답지로 쓰는 교정 ──────────────────────────────────────
# docling은 텍스트 블록의 줄들을 무조건 공백으로 잇고, 목록 번호는 원문이 아니라 항목
# 순번으로 새로 매긴다. 둘 다 마크다운만 봐서는 원래 어땠는지 알 수 없지만 PDF 텍스트
# 레이어에는 답이 있다(줄 경계, 실제 번호). 2.156에서도 그대로라(실측) 버전업으로는
# 안 풀린다.
_HANGUL = re.compile(r"[가-힣]+")
_HANGUL_TAIL, _HANGUL_HEAD = re.compile(r"[가-힣]+$"), re.compile(r"[가-힣]+")
_OL_RE = re.compile(r"^( *)(\d+)\. (\S.*)$", re.M)


def pdf_lines(path) -> list[str]:
    doc = pypdfium2.PdfDocument(path)
    try:
        return [ln for i in range(len(doc))
                for ln in doc[i].get_textpage().get_text_bounded().replace("\r", "").split("\n")]
    finally:
        doc.close()


def _rejoin_wraps(md: str, lines: list[str]) -> str:
    """어절 중간에서 줄이 바뀐 자리를 다시 붙인다("거버넌 스" → "거버넌스").

    양쪽 정렬 본문·좁은 표 셀은 아무 음절에서나 줄이 바뀐다. 실측: 178p 연구보고서 한
    편에 459곳. 줄 끝에 공백이 없다는 것만으로는 판별이 안 된다(줄 끝 공백을 아예 안
    찍는 PDF가 있다) — 그래서 문서 자신의 어휘로 확인한다: 붙인 꼴이 줄 안쪽에 실제로
    나오고, 끊긴 조각 중 하나는 홀로 쓰인 적이 없을 때만 잇는다. "정책 / 과제"처럼 둘 다
    낱말인 자리는 원문에 공백이 있었을 수 있어 건드리지 않는다.
    """
    vocab = set()
    for ln in lines:
        vocab.update(_HANGUL.findall(ln)[1:-1])     # 줄 양끝 토막은 끊긴 조각일 수 있다
    for a, b in zip(lines, lines[1:]):
        x, y = _HANGUL_TAIL.search(a), _HANGUL_HEAD.match(b)
        if x and y and x[0] + y[0] in vocab and not (x[0] in vocab and y[0] in vocab):
            md = md.replace(a[-6:] + " " + b[:6], a[-6:] + b[:6])
    return md


def _drop_fake_numbers(md: str, lines: list[str]) -> str:
    """원문에 없는 목록 번호를 불릿으로 되돌린다("2. □ 과학기술…", "10. 용을 중점적으로").

    docling이 "1. 제목" 뒤의 항목들을 번호 목록으로 묶으면 직렬화기가 순번을 지어낸다.
    번호+본문 첫머리가 PDF에 그대로 있으면 진짜 번호다.
    """
    flat = "".join("".join(lines).split())

    def fix(m):
        key = "".join(m[3].replace("\\", "").split())[:6]
        real = any(f"{m[2]}{sep}{key}" in flat for sep in (".", ")", ""))
        return m[0] if real else f"{m[1]}- {m[3]}"
    return _OL_RE.sub(fix, md)


def _cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


_TABLE_SEP = re.compile(r"^\|[-| :]+\|$")


def _merge_split_tables(lines: list[str]) -> list[str]:
    """쪽을 넘어 갈린 표를 잇는다. 빈 줄만 사이에 두고 **같은 머리행**으로 다시 시작하는
    표만 — 머리행이 다르면 열 수가 같아도 별개의 표일 수 있다(실측: 붙어 있는 다른 표)."""
    out, head, end = [], None, None         # head: 현재 표의 머리행, end: 그 표가 끝난 out 위치
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("|"):
            starts = not (out and out[-1].startswith("|"))
            if (starts and head is not None and _cells(ln) == head
                    and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1])):
                del out[end:]               # 사이 빈 줄 + 반복된 머리행·구분행을 버린다
                i += 2
                continue
            if starts:
                head = _cells(ln)
            out.append(ln)
            end = len(out)
        else:
            if ln.strip():
                head = None                 # 표 사이에 본문이 있으면 이어진 표가 아니다
            out.append(ln)
        i += 1
    return out


# 목차의 점선 리더("제4장 …·····················| 70"). 뜻 없는 글자가 LLM 입력 토큰만
# 먹는다(실측: 한 문서에 6,461자). 4개 이상 이어진 점만 접으므로 말줄임표는 안 걸린다.
_LEADER = re.compile(r"[·.…‥․]{4,}")


def fix_from_pdf(md: str, lines: list[str]) -> str:
    return _drop_fake_numbers(_rejoin_wraps(md, lines), lines)


def postprocess(md: str) -> str:
    """docling 마크다운 정리. 순서가 규칙의 일부다 — _collapse_spaces는 두 칸을
    어절 경계로 읽는 _despace 뒤, _relevel_headings는 제목이 다 합쳐진 뒤에 온다."""
    lines = _normalize_depths(
        _join_wrapped(_merge_split_headings(_fix_bullets(_PUA_RE.sub("", md)).split("\n"))))
    md = _tighten(_despace("\n".join(lines)))
    # 줄머리 심볼 불릿은 위에서 목록이 됐다. 남은 건 표 셀 안처럼 목록으로 못 바꾸는
    # 자리이므로 눈에 보이는 불릿으로만 바꾼다.
    for sym in _LEFTOVER_SYMBOLS:
        md = md.replace(sym, "•")
    lines = _merge_split_tables(_LEADER.sub("…", md).split("\n"))
    return "\n".join(_relevel_headings(_collapse_spaces(lines)))


# ---- kordoc 엔진 (시험) -------------------------------------------------------------
# engine="kordoc"이면 docling 대신 kordoc CLI(Node)로 변환한다. 실측(공문서 9편):
# 시간 1/30~1/100, HWPX 원본 대조 표 칸 일치가 docling보다 높다. 대신 그대로는 못 쓴다:
#   제목 — kordoc은 "글자 크기 ÷ 문서 중앙값 ≥ 1.15"면 제목으로 올리는데, 중앙값을 텍스트
#          조각 수로 세어 표가 많은 공문서에서는 표 글자(9~13pt)로 내려간다. 그래서 15pt
#          본문이 통째로 제목이 된다(실측: 138개 중 106개가 본문).
#   표   — 가로 병합(colspan)은 첫 칸만 채우고 비워 두며, 한 표를 행마다 끊어 내기도 한다.
# JSON 출력의 블록별 서체·크기로 제목을 다시 판정하고, HTML 표를 직접 펼친다.
# no-ocr: 모델 내려받기 차단(스캔본은 업로드 검증에서 이미 거른다).
_KORDOC_ARGS = ("--format", "json", "--no-ocr", "--silent")
_KD_WALL = "<!-- 셀 안 표 -->"                  # 부모·자식 표가 이어 붙지 않게 하는 임시 경계
_KD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_KD_ESCAPE = re.compile(r"\\([~()])|</?(?:u|sup|sub)>")          # 뜻 없는 이스케이프, 밑줄·첨자 태그
_KD_NOTE = re.compile(r"^(?:\\?\*|※|→|-)")                      # 각주·이어지는 말·하위 항목
# 제목 서체로 볼 글 길이 중앙값 상한, 제목 한 줄의 상한.
# ponytail: 실측 9편에서 제목 서체 중앙값은 3~25자, 본문 서체는 60~200자로 갈렸다.
_KD_STYLE_MEDIAN_MAX, _KD_HEAD_MAX = 40, 100
_KD_COLSPAN_REPEAT_MAX = 30
# 번호 형식의 서열(작을수록 상위). 수준은 고정값이 아니라 문서에 실제로 나온 형식의
# 포함 관계로 정한다 — "제1장 > 제1절 > 1. > (1) > ①"인 보고서와 "Ⅰ > 1 > 가."인 계획서가
# 같은 표로 처리된다.
_KD_NUMBERING = tuple(re.compile(p) for p in (
    r"^[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+[.\s]", r"^제 *\d+ *장", r"^제 *\d+ *절", r"^\d+\.?\s",
    r"^\d+[-–.]\d+", r"^[가-하]\.\s", r"^\(\d+\)|^\d+\)", r"^[①-⑳]"))


def _kd_heading_styles(blocks: list[dict]) -> set | None:
    """제목으로 쓰인 (크기, 서체) 묶음. 본문 크기 이상이면서 그 서체로 쓴 글이 대체로 짧은 것."""
    lengths: dict[tuple, list[int]] = {}
    for b in blocks:
        st = b.get("style") or {}
        if b.get("type") in ("paragraph", "list", "heading") and st.get("fontSize") and b.get("text"):
            lengths.setdefault((round(st["fontSize"]), st.get("fontName")), []).append(len(b["text"]))
    if not lengths:
        return None
    body = max(lengths, key=lambda k: sum(lengths[k]))[0]
    return {k for k, v in lengths.items()
            if k[0] >= body and sorted(v)[len(v) // 2] <= _KD_STYLE_MEDIAN_MAX}


def _kd_item(text: str) -> bool:
    """기호로 시작하는 줄은 제목이 아니라 개조식 항목이다(□ ㅇ ⚪ ‣ …)."""
    return bool(_HEAD_SYMBOL.match(text)) or text[0] == "‣" or unicodedata.category(text[0]) == "So"


class _KdTables(HTMLParser):
    """<table> → 병합(rowspan·colspan)을 칸마다 값으로 펼친 행 목록. 셀 안 표는 따로 모은다."""

    def __init__(self):
        super().__init__()
        self.done, self.stack = [], []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self.stack.append({"rows": [], "carry": {}, "cell": None})
        elif not self.stack:
            return
        elif tag == "tr":
            self.stack[-1]["rows"].append([])
        elif tag in ("td", "th"):
            self.stack[-1]["cell"] = [int(a.get("rowspan") or 1), int(a.get("colspan") or 1), []]
        elif tag == "br" and self.stack[-1]["cell"]:
            self.stack[-1]["cell"][2].append(" ")

    def handle_data(self, data):
        if self.stack and self.stack[-1]["cell"]:
            self.stack[-1]["cell"][2].append(data)

    def _carry(self, t):                        # 위 행에서 세로로 내려온 값을 채운다
        row, ri = t["rows"][-1], len(t["rows"]) - 1
        while (ri, len(row)) in t["carry"]:
            row.append(t["carry"][(ri, len(row))])

    def handle_endtag(self, tag):
        if not self.stack:
            return
        t = self.stack[-1]
        if tag in ("td", "th") and t["cell"] and t["rows"]:
            (rs, cs, parts), t["cell"] = t["cell"], None
            self._carry(t)
            row, ri = t["rows"][-1], len(t["rows"]) - 1
            text = " ".join("".join(parts).split()).replace("|", "\\|")
            for k in range(cs):
                # 가로 병합은 짧은 값(머리글 "착수단계")만 반복한다. 긴 문장이 8열에 걸치면
                # 8번 복제돼 글자가 25% 늘었다(실측 238쪽 문서).
                v = text if k == 0 or len(text) <= _KD_COLSPAN_REPEAT_MAX else ""
                for r in range(1, rs):
                    t["carry"][(ri + r, len(row))] = v
                row.append(v)
        elif tag == "tr" and t["rows"]:
            self._carry(t)                      # 줄 끝에 걸친 세로 병합
        elif tag == "table":
            self.done.append([r for r in self.stack.pop()["rows"] if any(r)])


def _kd_pipe_tables(md: str) -> str:
    """HTML 표 블록을 파이프 표로 바꾼다. 셀 안 표는 부모 표 뒤에 둔다."""
    out, buf, depth = [], [], 0
    for ln in md.split("\n"):
        if depth or ln.startswith("<table"):
            buf.append(ln)
            depth += ln.count("<table") - ln.count("</table>")
            if depth > 0:
                continue
            parser = _KdTables()
            parser.feed("\n".join(buf))
            for n, rows in enumerate(t for t in reversed(parser.done) if t):   # 부모가 마지막에 닫힌다
                width = max(map(len, rows))
                rows = [r + [""] * (width - len(r)) for r in rows]
                out += ([_KD_WALL, ""] if n else []) + [
                    "| " + " | ".join(rows[0]) + " |", "|" + " --- |" * width,
                    *("| " + " | ".join(r) + " |" for r in rows[1:]), ""]
            buf, depth = [], 0
        else:
            out.append(ln)
    return "\n".join(out + buf)


def _kd_adapt(md: str, blocks: list[dict], include_images: bool) -> str:
    """kordoc 마크다운의 제목을 다시 판정하고(서체 근거), 표·기호를 기존 후처리가 읽는 꼴로."""
    if not include_images:
        md = _KD_IMAGE.sub("<!-- image -->", md)
    styles = _kd_heading_styles(blocks)
    heads = [b for b in blocks if b.get("type") == "heading"]
    lines = _kd_pipe_tables(_KD_ESCAPE.sub(r"\1", md)).split("\n") + ["", ""]
    if sum(bool(_HEAD_RE.match(ln)) for ln in lines) != len(heads):
        styles = None                           # 블록과 줄이 안 맞는다 — 서체 근거 없이 길이로만 본다
    out, stack, i, h = [], [], 0, 0
    while i < len(lines) - 2:
        ln = lines[i]
        text, is_head, depth = None, False, 0
        if m := _HEAD_RE.match(ln):
            text, depth = m.group(2), len(m.group(1)) > 2
            st = (heads[h].get("style") or {}) if styles is not None else {}
            h += 1
            is_head = (not _kd_item(text) and not _KD_NOTE.match(text) and len(text) <= _KD_HEAD_MAX
                       and not text.startswith("<")
                       and (styles is None or (round(st.get("fontSize") or 0), st.get("fontName")) in styles))
        elif ln.startswith("|"):
            # 한 줄짜리 표 "| Ⅰ |  | 추진개요 |" = 번호 칸과 제목 칸으로 그린 장 제목 상자.
            # ponytail: [번호, 내용] 두 칸뿐인 진짜 표가 행마다 끊겨 나오면 행이 제목이 된다
            # (실측 9편에서 0건, 이 모양은 전부 제목 상자였다). 생기면 칸 너비를 본다.
            cells = list(dict.fromkeys(c for c in _cells(ln) if c))
            if (_TABLE_SEP.match(lines[i + 1]) and not lines[i + 2].startswith("|")
                    and len(cells) == 2 and _NUM_ONLY.match(cells[0])):
                text, is_head = " ".join(cells), True
                i += 1
        elif ln[:1] not in ("", "-") and _kd_item(ln):
            ln = "- " + ln                      # 기호로 시작하는 문단 = 개조식 항목
        if is_head:
            rank = next((n for n, rx in enumerate(_KD_NUMBERING) if rx.match(text)), None)
            if rank is not None:
                while stack and stack[-1] >= rank:
                    stack.pop()
                stack.append(rank)
            ln = "#" * min(len(stack) + (rank is None), 6) + " " + text
        elif text is not None:                  # 제목에서 내린 줄: 캡션은 문단, 나머지는 목록
            ln = text if text.startswith("<") else (
                "- " + text if _kd_item(text) else "  " * depth + "- " + text.removeprefix("-").lstrip())
        out.append(ln)
        i += 1
    return "\n".join(out)


def _kd_merge_tables(md: str) -> str:
    """빈 줄만 사이에 둔 **열 수가 같은** 표를 잇는다 — kordoc이 한 표를 행마다 끊어 낸다
    (실측: 평가부문/가점/감점 3행이 표 3개). 셀 안 표 경계 줄은 다 이은 뒤 지운다.
    ponytail: 우연히 붙어 있는 열 수 같은 별개 표도 이어진다. 문제가 보이면 열 너비 비교."""
    out = []
    lines = md.split("\n")
    for i, ln in enumerate(lines):
        if ln is None:
            continue
        if ln.startswith("|") and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            j = len(out)
            while j and not out[j - 1].strip():
                j -= 1
            if j and out[j - 1].startswith("|") and len(_cells(out[j - 1])) == len(_cells(ln)):
                del out[j:]
                out.append(ln)
                lines[i + 1] = None                             # 구분행은 버린다
                continue
        out.append(ln)
    return "\n".join(ln for ln in out if ln != _KD_WALL)


def _convert_kordoc(pdf_path, out_dir: Path, md_path: Path, include_images: bool,
                    include_tables_csv: bool) -> tuple[int, int]:
    json_path = out_dir / "doc.json"
    subprocess.run(["kordoc", str(pdf_path), "-o", str(json_path), *_KORDOC_ARGS,
                    *(["--image-refs"] if include_images else ["--no-images"])],
                   check=True, capture_output=True, timeout=1800)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    json_path.unlink()
    # JSON의 그림 참조는 파일명뿐이다. 실제 저장 위치(images/<출력 이름>/)로 맞춘다.
    data["markdown"] = re.sub(r"(!\[[^\]]*\]\()(?!images/)", r"\1images/doc/", data["markdown"])
    md = _kd_merge_tables(postprocess(fix_from_pdf(
        _kd_adapt(data["markdown"], data.get("blocks") or [], include_images), pdf_lines(pdf_path))))
    md_path.write_text(md, encoding="utf-8")
    tables, lines = [], md.split("\n")
    for i, ln in enumerate(lines):
        if _TABLE_SEP.match(ln) and i:
            tables.append([_cells(lines[i - 1])])
        elif ln.startswith("|") and tables and i and lines[i - 1].startswith("|"):
            tables[-1].append(_cells(ln))
    if include_tables_csv and tables:
        (out_dir / "tables").mkdir(exist_ok=True)
        for n, rows in enumerate(tables, 1):
            with open(out_dir / "tables" / f"table-{n:02d}.csv", "w", newline="",
                      encoding="utf-8-sig") as f:
                csv.writer(f).writerows(rows)
    return len(tables), len(_KD_IMAGE.findall(data["markdown"]))


def _usable_cpus() -> int:
    """실제로 쓸 수 있는 코어 수. sched_getaffinity는 리눅스 전용이라 폴백을 둔다."""
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 4


def _build_converter(*, picture_images: bool = True):
    # 지연 import: 테스트가 torch 없이 돌게 함.
    from docling.datamodel.backend_options import PdfBackendOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
    from docling.document_converter import DocumentConverter, PdfFormatOption

    # 백엔드는 docling 기본값(DoclingParseDocumentBackend)을 쓴다. 한때 더 가벼운
    # PyPdfiumDocumentBackend로 바꿨었으나, 그 백엔드는 텍스트 셀 추출까지 pdfium의
    # word 단위 분할에 맡겨 한글처럼 글자 bbox가 겹치는 조판에서 어절 끝 음절을 다음
    # 단어에 다시 붙인다("저물고," → "저물고, 고,"). 본문·표·CSV가 모두 오염됐다.
    #
    opts = PdfPipelineOptions()
    opts.do_ocr = False                       # 텍스트 PDF → OCR 모델 미로딩(~2GB 절감)
    opts.do_table_structure = True
    opts.table_structure_options.mode = TableFormerMode.ACCURATE
    opts.images_scale = 1.25
    # docling 기본값은 False — 켜지 않으면 그림이 통째로 누락된다(rev 3에서 한 번 겪었다).
    # 다만 include_images=false로 부르는 쪽(= /api/convert의 기본값, 에이전트 경로)은
    # save_as_markdown을 PLACEHOLDER로 저장해 만든 그림을 그대로 버린다. 만들고 버리는
    # 일이라 안 만드는 게 맞다. 실측(178p·표 87개): 시간은 그대로 185.4s → 184.7s인데
    # peak 3.31GB → 1.91GB(-42%)다. 마크다운은 md5까지 동일하고, 그림 개수(21)와
    # <!-- image --> 개수(21)도 그대로다 — 그림 '검출'은 레이아웃 모델이 하고, 이 옵션은
    # 검출된 자리를 크롭·인코딩할지만 정한다.
    opts.generate_picture_images = picture_images

    # 메모리: do_ocr=False 다음으로 큰 레버가 파이프라인에 동시에 떠 있는 페이지 수다.
    # 여기 한때 settings.perf.page_batch_size=1이 있었는데, 그건 PaginatedPipeline의
    # knob이라 StandardPdfPipeline(스테이지+큐 구조)에서는 읽히지도 않는 죽은 줄이었다
    # — MRO에 PaginatedPipeline이 없다. 실제 상한은 queue_max_size(기본 100)다.
    # 실측: 178p·표 87개 3.90GB → 3.30GB(-15%), 51p 2.78GB → 2.20GB(-19%).
    # 속도와 출력은 그대로다(178p 190.6s → 192.0s, 마크다운 문자수·표 개수 동일).
    # 큐를 키우는 쪽은 의미가 없다 — 400으로 4배 늘려도 67.1s로 기본값과 같고 메모리만
    # 늘었다. 병목이 CPU 추론이라 버퍼를 넓혀도 더 태울 여유가 없다.
    # ponytail: 이미지 객체가 수십만 개인 병리적 페이지(실측: 27p 문서의 한 페이지에
    # 609,831개)는 백엔드의 비트맵 파싱만으로 4GB를 써 이걸로도 못 막는다. 그런 문서는
    # worker가 재시도 없이 실패시킨다(_MAX_ATTEMPTS=1) — 실측 peak 6.1GB.
    opts.queue_max_size = 2
    opts.layout_batch_size = 1
    opts.table_batch_size = 1

    # 속도: docling 기본 num_threads는 4로 고정인데 torch 자체 기본값은 코어 수다 —
    # 6코어 호스트에서 docling이 오히려 낮춰 잡고 있었다. 실측(코어 6, 51p, 2회 평균):
    # 1스레드 139.6s / 2 84.4s / 4 65.6s / 6 57.1s / 8 67.6s — 코어 수에서 최적이고
    # 넘기면(8) 오버서브스크립션으로 4보다도 느리다. 178p도 190.6s → 178.0s(-6.6%).
    # 메모리·출력은 무관하다(전 구간 peak 2.1~2.2GB, 마크다운 문자수 동일).
    # 하드코딩하지 않는 이유: 이 서비스는 집 Proxmox와 Oracle VPS 양쪽에서 도는데
    # 코어 수가 다르면 고정값이 그대로 오버서브스크립션이 된다.
    # os.cpu_count()가 아니라 sched_getaffinity인 이유: 컨테이너 안에서 cpu_count()는
    # LXC의 cpuset을 무시하고 물리 호스트를 본다(실측: 컨테이너에서 16, 실제 가용 6).
    # 그대로 쓰면 16스레드가 되어 기본값 4보다도 느려진다.
    # ponytail: docker의 --cpus(cgroup 쿼터)까지는 안 본다 — affinity는 그대로라
    # 못 잡는다. 지금 compose에 cpus 제한이 없어 문제되지 않는다. 걸게 되면
    # /sys/fs/cgroup/cpu.max의 쿼터도 함께 봐야 한다.
    opts.accelerator_options.num_threads = _usable_cpus()

    # enforce_same_font=False: 기본값(True)은 폰트가 바뀌는 자리에서 텍스트 셀을 쪼갠다.
    # 공문서는 낫표·괄호를 본문과 다른 폰트로 찍는 일이 흔해, "｢국가전략기술 선정(안)｣을
    # 별지와 같이"가 본문과 "｢ ( ) ｣" 두 줄로 갈렸다. 실측: 커버리지 72.0%→78.0%,
    # 60.7%→61.7%, 표 개수·음절 중복 변화 없음.
    backend_options = PdfBackendOptions(enforce_same_font=False)
    # allowed_formats: 기본값은 docling이 아는 모든 형식이다. 업로드는 %PDF 시그니처로
    # 거르지만 형식 판별은 docling이 다시 하므로, PDF 외 백엔드(ZIP·LaTeX·HTML 등 보안
    # 권고가 몰린 곳)로는 아예 못 가게 막는다. 2.111에 미패치 권고 18건이 전부 그쪽이다.
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={InputFormat.PDF: PdfFormatOption(
            pipeline_options=opts, backend_options=backend_options)}
    )


def _zip_result(out_dir: Path, md_path: Path) -> None:
    with zipfile.ZipFile(out_dir / "result.zip", "w", zipfile.ZIP_DEFLATED) as z:
        z.write(md_path, "doc.md")
        for sub in ("images", "tables"):
            d = out_dir / sub
            if d.exists():
                for f in sorted(d.rglob("*")):
                    if f.is_file():
                        z.write(f, str(f.relative_to(out_dir)))


def convert(pdf_path, out_dir, *, include_images: bool, include_tables_csv: bool,
            engine: str = DEFAULT_ENGINE):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "doc.md"

    if engine == "kordoc":
        counts = _convert_kordoc(pdf_path, out_dir, md_path, include_images, include_tables_csv)
        _zip_result(out_dir, md_path)
        return counts

    result = _build_converter(picture_images=include_images).convert(str(pdf_path))
    doc = result.document

    try:
        # docling_core is a light, torch-free dependency of docling itself;
        # optional here so unit tests (fake converter, no docling installed) still run.
        from docling_core.types.doc import ImageRefMode
        image_mode = ImageRefMode.REFERENCED if include_images else ImageRefMode.PLACEHOLDER
    except ImportError:
        image_mode = "referenced" if include_images else "placeholder"
    # artifacts_dir="images"로 직접 지정 → doc.md에 상대경로(images/...)가 그대로 기록됨
    # (폴더 rename + 텍스트 치환은 절대경로가 남는 버그가 있어 제거).
    # compact_tables: 셀 정렬용 공백·대시 패딩을 뺀다. 용도가 LLM 입력이라 패딩은 토큰
    # 낭비일 뿐이다(실측: 표 많은 문서에서 md 글자의 39~51%).
    doc.save_as_markdown(str(md_path), artifacts_dir=Path("images"), image_mode=image_mode,
                         compact_tables=True)
    # docling이 본문을 HTML 이스케이프한 채 마크다운에 내보낸다("R&amp;D"). 되돌린다.
    md = html.unescape(md_path.read_text(encoding="utf-8"))
    md_path.write_text(postprocess(fix_from_pdf(md, pdf_lines(pdf_path))), encoding="utf-8")

    n_tables = len(getattr(doc, "tables", None) or [])
    tables_dir = out_dir / "tables"
    if include_tables_csv and n_tables:
        tables_dir.mkdir(exist_ok=True)
        for i, table in enumerate(doc.tables, 1):
            df = table.export_to_dataframe(doc=doc)
            # utf-8-sig(BOM): Excel은 BOM이 없으면 CSV를 시스템 인코딩(한국어 Windows는
            # CP949)으로 읽어 한글이 깨진다. BOM 3바이트가 UTF-8임을 알려준다.
            df.to_csv(tables_dir / f"table-{i:02d}.csv", index=False, encoding="utf-8-sig")

    # n_images: 문서의 실제 그림 개수(옵션과 무관하게 정확) — n_tables와 대칭.
    n_images = len(getattr(doc, "pictures", None) or [])

    _zip_result(out_dir, md_path)
    return n_tables, n_images
