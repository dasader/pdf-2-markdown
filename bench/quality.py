"""전사 충실도·시간·peak 실측. 컨테이너 안에서 돈다.

    python /bench/quality.py OUT_DIR a.pdf b.pdf ...
    python /bench/quality.py --diff base.json new.json

문서마다 새 프로세스로 워커와 같은 convert.convert를 부른다(peak가 문서끼리 섞이지
않게). 기준 텍스트는 PDF 텍스트 레이어(pypdfium2)다. pdfium의 띄어쓰기는 완벽하지
않으므로 절대값이 아니라 **같은 문서의 변형 간 차이**로만 읽는다.

지표:
  글자 recall  원문 글자(공백 제외) 중 md에 남은 비율 — 누락
  글자 prec    md 글자 중 원문에 있는 비율 — 중복·지어낸 글자
  줄 recall    원문 줄(8자 이상, 공백 제거)이 md에 그대로 있는 비율 — 줄 안 글자 순서
  순서         찾은 줄들이 md에서도 원문 순서대로 나오는 비율 — 읽기 순서
  어절 recall  원문 한글 어절이 md에 같은 어절로 있는 비율 — 띄어쓰기
  붙은어절     공백 없이 12음절 넘게 붙은 한글 덩어리 수(공백 없는 사업명도 잡힌다)
  끊긴어절     PDF 줄이 어절 중간에서 바뀐 자리(줄 끝에 공백 없음)가 md에 공백으로 남은 수
               — "거버넌/스" → "거버넌 스". 이은어절은 같은 자리가 붙어서 나온 수

    python /bench/quality.py --rescore OUT_DIR PDF_DIR   # 저장된 doc.md로 지표만 다시
"""
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, "/srv")

_SYNTAX = re.compile(r"<!-- image -->|^\|[-| :]+\|$|^#+ |^ *- |[|\\]", re.M)
_HANGUL_WORD = re.compile(r"[가-힣]{2,}")
_NOISE = re.compile(r"[-·.…‥․|#]")
_LONG_RUN = re.compile(r"[가-힣]{13,}")
_HANGUL_END, _HANGUL_START = re.compile(r"[가-힣]$"), re.compile(r"[가-힣]")


def _squash(s: str) -> str:
    return "".join(s.split())


def _recall(ref: Counter, got: Counter) -> float:
    return sum(min(n, got[k]) for k, n in ref.items()) / max(1, sum(ref.values()))


def metrics(pdf: str, md: str) -> dict:
    import pypdfium2
    doc = pypdfium2.PdfDocument(pdf)
    ref = "\n".join(doc[i].get_textpage().get_text_bounded() for i in range(len(doc)))
    doc.close()
    body = _SYNTAX.sub(" ", md)
    # 대시·점·파이프는 뺀다 — 표 구분행·목차 점선이 원문 하이픈·점과 우연히 짝지어져
    # 패딩을 걷어내면 recall이 떨어진 것처럼 보인다(실측: 178p 0.985→0.945, 실제 0.988→0.987).
    ref_c, md_c = (Counter(_NOISE.sub("", _squash(s))) for s in (ref, body))
    flat = _squash(body)
    pos = [flat.find(s) for ln in ref.splitlines() if len(s := _squash(ln)) >= 8]
    found = [p for p in pos if p >= 0]
    lines = ref.replace("\r", "").split("\n")
    wraps = [(a[-6:], b[:6]) for a, b in zip(lines, lines[1:])
             if len(a) > 30 and _HANGUL_END.search(a) and _HANGUL_START.match(b)]
    return {
        "글자recall": round(_recall(ref_c, md_c), 4),
        "글자prec": round(_recall(md_c, ref_c), 4),
        "줄recall": round(len(found) / max(1, len(pos)), 4),
        "순서": round(sum(a <= b for a, b in zip(found, found[1:])) / max(1, len(found) - 1), 4),
        "어절recall": round(_recall(Counter(_HANGUL_WORD.findall(ref)),
                                  Counter(_HANGUL_WORD.findall(body))), 4),
        "붙은어절": len(_LONG_RUN.findall(body)),
        "끊긴어절": sum(a + " " + b in md for a, b in wraps),
        "이은어절": sum(a + b in md for a, b in wraps),
        "표": len(re.findall(r"^\|[-| :]+\|$", md, re.M)),
        "제목": len(re.findall(r"^#+ ", md, re.M)),
        "줄": md.count("\n") + 1,
        "글자": len(md),
    }


def child(pdf: str, out: str) -> None:
    from app import convert
    post = convert.postprocess

    def keep_raw(md):                       # 후처리 전 docling 원출력도 남긴다(규칙 점검용)
        Path(out, "raw.md").write_text(md, encoding="utf-8")
        return post(md)
    convert.postprocess = keep_raw
    t = time.time()
    convert.convert(pdf, out, include_images=False, include_tables_csv=False,
                    engine=os.environ.get("PDF2MD_ENGINE", convert.DEFAULT_ENGINE))
    dt = time.time() - t
    hwm = next(int(ln.split()[1]) for ln in open("/proc/self/status") if ln.startswith("VmHWM"))
    print(json.dumps({"시간": round(dt, 1), "peakMB": hwm // 1024}))


def show(rows: dict, base: dict | None = None) -> None:
    keys = list(next(iter(rows.values())))
    print("문서".ljust(22) + "".join(k.rjust(11) for k in keys))
    for name, r in rows.items():
        cells = []
        for k in keys:
            v = r[k]
            if base and name in base and k in base[name]:
                d = v - base[name][k]
                v = f"{d:+.4f}" if isinstance(d, float) and abs(d) < 1 else f"{d:+.0f}"
            cells.append(str(v).rjust(11))
        print(name[:20].ljust(22) + "".join(cells))


def main() -> None:
    a = sys.argv[1:]
    if a[0] == "--child":
        return child(a[1], a[2])
    if a[0] == "--diff":
        base, new = (json.loads(Path(p).read_text()) for p in a[1:3])
        return show(new, base)
    if a[0] == "--rescore":
        out = Path(a[1])
        rows = json.loads((out / "result.json").read_text())
        for name, r in rows.items():
            if "실패" not in r:
                r.update(metrics(f"{a[2]}/{name}.pdf", (out / name / "doc.md").read_text("utf-8")))
        (out / "result.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
        return show({k: v for k, v in rows.items() if "실패" not in v})
    out, rows = Path(a[0]), {}
    for pdf in a[1:]:
        name = Path(pdf).stem
        d = out / name
        d.mkdir(parents=True, exist_ok=True)
        p = subprocess.run([sys.executable, __file__, "--child", pdf, str(d)],
                           capture_output=True, text=True)
        if p.returncode:                    # OOM kill 포함 — 지표 없이 실패만 기록
            rows[name] = {"실패": p.returncode}
            print(name, "실패", p.returncode, p.stderr[-300:], flush=True)
            continue
        rows[name] = json.loads(p.stdout.strip().splitlines()[-1])
        rows[name].update(metrics(pdf, (d / "doc.md").read_text(encoding="utf-8")))
        print(name, rows[name], flush=True)
        (out / "result.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
    show({k: v for k, v in rows.items() if "실패" not in v})


if __name__ == "__main__":
    main()
