#!/usr/bin/env python3
"""캐치유테스트 오답 + 문항 이미지 자동 연동 (KMMS → 헌터스).

GitHub Actions 에서 매일 한 번 돈다 (.github/workflows/catchu-sync.yml).
  1. KMMS(public.records) 에서 정기 회차(제목에 '주차' 또는 '캐치'), 학생, 채점 결과, 재시험 결과를 읽는다.
  2. 헌터스 학생 아이디(학교+이름)로 맞춰 catchu_import 로 넣는다 (upsert, 여러 번 돌려도 안전).
  3. 문항 이미지가 아직 없는 회차는 KMMS 비공개 보관함의 시험지 PDF 를 받아
     문항별 문제·해설 이미지(webp)를 잘라 catchu_items 에 넣는다 (이미 있는 이미지는 덮어쓰지 않음).

공개 저장소라 실행 기록(로그)이 누구에게나 보인다 → 학생 이름·문항 내용은 절대 출력하지 않고 숫자만 출력한다.

환경 변수 (GitHub → Settings → Secrets and variables → Actions):
  KMMS_URL, KMMS_SERVICE_KEY        캐치유(KMMS) Supabase 주소와 secret(service_role) 키
  HUNTERS_URL, HUNTERS_SERVICE_KEY  헌터스 Supabase 주소와 secret(service_role) 키
옵션:
  DRY_RUN=1        헌터스에 쓰지 않고 숫자만 보고
  FORCE_IMAGES=1   이미 이미지가 있는 회차도 다시 잘라서 덮어씀
  SINCE=2026-10-23 이 날짜 이후 회차만
"""
import base64
import datetime
import io
import json
import os
import re
import sys

import requests

SINCE = os.environ.get("SINCE", "2026-10-23")
ELEM_TEACHER = "오민경"  # 초등 담당 선생님 (이 선생님 반·회차는 가져오지 않음)
DRY = os.environ.get("DRY_RUN") == "1"
FORCE_IMAGES = os.environ.get("FORCE_IMAGES") == "1"
# 퇴원생 등 가져오지 않을 학생 이름 (쉼표로 구분). 공개 저장소라 이름은 코드에 쓰지 않고 비밀 값 EXCLUDED_NAMES 로만 받는다.
EXCLUDED_NAMES = {n.strip() for n in os.environ.get("EXCLUDED_NAMES", "").split(",") if n.strip()}


def env(name):
    v = os.environ.get(name, "").strip()
    if not v:
        print(f"::error::{name} 비밀 값이 없습니다. 저장소 Settings → Secrets 에 넣어 주세요.")
        sys.exit(1)
    return v.rstrip("/")


class Supa:
    def __init__(self, url, key):
        self.url, self.key = url, key
        self.h = {"apikey": key, "Authorization": f"Bearer {key}"}

    def select(self, table, params, schema="public"):
        out, start, step = [], 0, 1000
        while True:
            h = dict(self.h, **{"Accept-Profile": schema, "Range": f"{start}-{start + step - 1}"})
            r = requests.get(f"{self.url}/rest/v1/{table}", params=params, headers=h, timeout=60)
            r.raise_for_status()
            rows = r.json()
            out += rows
            if len(rows) < step:
                return out
            start += step

    def rpc(self, fn, body):
        h = dict(self.h, **{"Content-Type": "application/json"})
        r = requests.post(f"{self.url}/rest/v1/rpc/{fn}", data=json.dumps(body), headers=h, timeout=120)
        if r.status_code >= 300:
            raise RuntimeError(f"{fn} 실패 ({r.status_code}): {r.text[:300]}")
        return r.json() if r.text else None

    def download(self, bucket, path):
        r = requests.get(f"{self.url}/storage/v1/object/{bucket}/{path}", headers=self.h, timeout=120)
        r.raise_for_status()
        return r.content


# ---------------------------------------------------------------- KMMS 읽기
def hunters_sid(st):
    """KMMS 학생 → 헌터스 아이디 (학교+이름). 인수인계 10-3 규칙."""
    school = (st.get("school") or "").strip()
    grade = (st.get("grade") or "").strip()
    if not re.search(r"[고중]$", school):
        school += "중" if grade.startswith("중") else "고"
    return school + re.sub(r"[0-9]+$", "", (st.get("name") or "").strip())


def load_kmms(k):
    recs = k.select("records", {"select": "collection,id,data", "deleted": "is.false",
                                "collection": "in.(rounds,students,results,retests)"})
    by = {"rounds": [], "students": [], "results": [], "retests": []}
    for r in recs:
        d = r.get("data") or {}
        d.setdefault("id", r.get("id"))
        by[r["collection"]].append(d)

    # 초등 회차(오민경T 반 등)는 헌터스(중·고) 대상이 아니므로 뺀다
    def elementary(d):
        return str(d.get("grade") or "").startswith("초") or d.get("elem") is True or any(
            ELEM_TEACHER in str(d.get(k) or "") for k in ("examBy", "retestBy"))

    # 정기 회차: 제목에 '주차' 또는 '캐치'(예: 「유형을 캐치하다! 캐치유 문제지 N」, 11월 말부터 쓰는 제목)
    cand = [d for d in by["rounds"]
            if re.search(r"주차|캐치", d.get("title") or "") and "입학" not in (d.get("title") or "")
            and (d.get("date") or "") >= SINCE]
    rounds = [d for d in cand if not elementary(d)]
    print(f"KMMS: 초등 회차 {len(cand) - len(rounds)}개는 제외")
    rids = {d["id"] for d in rounds}

    students = {}
    for s in by["students"]:
        if (s.get("class") or "") == "입학테스트" or (s.get("name") or "").strip() in EXCLUDED_NAMES \
                or str(s.get("grade") or "").startswith("초") or ELEM_TEACHER in str(s.get("teacher") or ""):
            continue
        students[s["id"]] = s

    # 같은 헌터스 아이디로 겹치는 KMMS 학생(동명이인)은 안전하게 건너뜀 (인수인계 10-3)
    sid_count = {}
    for s in students.values():
        sid_count[hunters_sid(s)] = sid_count.get(hunters_sid(s), 0) + 1

    latest_retest = {}
    for rt in by["retests"]:
        key = (rt.get("roundId"), rt.get("studentId"))
        if key[0] in rids and (key not in latest_retest or (rt.get("date") or "") > (latest_retest[key].get("date") or "")):
            latest_retest[key] = rt

    # ---- 진단 (숫자만): 왜 빠지는지 매일 로그에 남긴다
    all_rounds = {d["id"]: d for d in by["rounds"]}
    why = {"제목에 주차·캐치 없음": 0, "입학테스트": 0, "기준일 이전": 0, "초등": 0}
    for d in by["rounds"]:
        t = d.get("title") or ""
        if not re.search(r"주차|캐치", t):
            why["제목에 주차·캐치 없음"] += 1
        elif "입학" in t:
            why["입학테스트"] += 1
        elif (d.get("date") or "") < SINCE:
            why["기준일 이전"] += 1
        elif elementary(d):
            why["초등"] += 1
    print(f"KMMS 진단: 전체 회차 {len(by['rounds'])}개, 결과 {len(by['results'])}건, 학생 {len(by['students'])}명")
    # '주차'가 없는 회차 제목에 어떤 말이 쓰이는지 (3개 이상 회차에 나오는 낱말만 → 개인 이름은 안 나옴)
    from collections import Counter
    tok = Counter()
    for d in by["rounds"]:
        if not re.search(r"주차|캐치", d.get("title") or "") and not elementary(d) and (d.get("date") or "") >= SINCE:
            tok.update(set(re.sub(r"[0-9]+", "#", w) for w in re.split(r"[\s_()\[\]/·,-]+", d.get("title") or "") if w))
    print("KMMS 진단: 빠진 중·고 회차 제목 낱말 " + ", ".join(f"{w}({n})" for w, n in tok.most_common(25) if n >= 3))
    print("KMMS 진단: 빠진 회차 " + ", ".join(f"{k} {v}개" for k, v in why.items()))
    recent = sorted((d.get("date") or "") for d in by["rounds"])[-1:] or [""]
    synced_dates = sorted((d.get("date") or "") for d in rounds)
    print(f"KMMS 진단: 가장 최근 회차 날짜 {recent[0]}, 가져오는 회차 중 최근 {synced_dates[-1] if synced_dates else '-'}")
    drop = {"회차가 빠짐(제목)": 0, "회차 기록 없음": 0, "학생 기록 없음/제외": 0}
    for res in by["results"]:
        rid = res.get("roundId")
        if rid not in all_rounds:
            drop["회차 기록 없음"] += 1
        elif rid not in rids:
            d = all_rounds[rid]
            if not elementary(d) and (d.get("date") or "") >= SINCE:
                drop["회차가 빠짐(제목)"] += 1
        elif res.get("studentId") not in students:
            drop["학생 기록 없음/제외"] += 1
    print("KMMS 진단: 빠진 결과 " + ", ".join(f"{k} {v}건" for k, v in drop.items()))
    per_round = {}
    for res in by["results"]:
        if res.get("roundId") in rids:
            per_round[res["roundId"]] = per_round.get(res["roundId"], 0) + 1
    empty = [d for d in rounds if not per_round.get(d["id"])]
    print(f"KMMS 진단: 결과가 하나도 없는 회차 {len(empty)}개 (최근 것 날짜: {', '.join(sorted((d.get('date') or '') for d in empty)[-5:]) or '-'})")

    rows, ambiguous = [], 0
    for res in by["results"]:
        if res.get("roundId") not in rids or res.get("studentId") not in students:
            continue
        sid = hunters_sid(students[res["studentId"]])
        if sid_count.get(sid, 0) > 1:
            ambiguous += 1
            continue
        rt = latest_retest.get((res["roundId"], res["studentId"]))
        rows.append({"roundId": res["roundId"], "sid": sid, "wrong": res.get("wrong") or [],
                     "retestDate": (rt or {}).get("date"), "stillWrong": (rt or {}).get("stillWrong")})

    # 최근 3주 안에 시험을 본 학생 = 지금 다니는 학생 → 헌터스 계정이 없으면 만든다 (구글 시트 연동이 없을 때)
    cutoff = (datetime.date.today() - datetime.timedelta(days=21)).isoformat()
    rdate = {d["id"]: (d.get("date") or "") for d in rounds}
    active = {}
    for res in by["results"]:
        st = students.get(res.get("studentId"))
        if not st or res.get("roundId") not in rids or rdate.get(res["roundId"], "") < cutoff:
            continue
        sid = hunters_sid(st)
        if sid_count.get(sid, 0) == 1:
            active[sid] = {"id": sid, "name": re.sub(r"[0-9]+$", "", (st.get("name") or "").strip()),
                           "grade": str(st.get("grade") or ""), "left": False}

    payload = {"rounds": [{"id": d["id"], "title": d.get("title"), "date": d.get("date"), "grade": d.get("grade") or "",
                           "total": int(d.get("total") or 0)} for d in rounds],
               "rows": rows}
    return payload, rounds, ambiguous, list(active.values())


# ---------------------------------------------------------------- PDF 자르기
DPI = 200
FOOTER_PT = 56


def _is_colored(color_int):
    r, g, b = (color_int >> 16) & 255, (color_int >> 8) & 255, color_int & 255
    return max(r, g, b) - min(r, g, b) > 40


def _spans(page):
    out = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                t = s["text"].strip()
                if t:
                    x0, y0, x1, y1 = s["bbox"]
                    out.append({"t": t, "x": x0, "x1": x1, "top": y0, "bot": y1, "size": s["size"], "color": s["color"]})
    return out


def _marks(spans, width, min_size, need_color):
    """문항 번호표: 열 왼쪽 가장자리에 있는 큰(또는 색 있는) 1~2자리 숫자."""
    half = width / 2
    near = lambda x: (14 <= x <= 70) or (half + 2 <= x <= half + 50)
    ms = []
    for s in spans:
        if not re.fullmatch(r"0?\d|[1-9]\d", s["t"]) or s["size"] < min_size or not near(s["x"]):
            continue
        if need_color and not _is_colored(s["color"]):
            continue
        ms.append(dict(s, num=int(s["t"]), col=0 if s["x"] < half else 1))
    return ms


def _regions(page, marks, spans, skip_head):
    """번호표 위치부터 같은 열의 다음 번호 직전까지. skip_head 면 문제 위 '| 유형명' 머리글을 뺀다 (retest.js 와 같은 규칙)."""
    W, H = page.rect.width, page.rect.height
    half = W / 2
    for m in marks:
        m["headTop"] = None
        if skip_head:
            pipes = [s for s in spans if s["t"].startswith("|") and abs(s["x"] - m["x"]) < 14 and s["top"] < m["top"] - 4 and m["top"] - s["top"] < 70]
            if pipes:
                m["headTop"] = min(s["top"] for s in pipes) - 2
    out = {}
    for m in marks:
        same = sorted([o for o in marks if o["col"] == m["col"] and o["top"] > m["top"] + 10], key=lambda o: o["top"])
        nxt = same[0] if same else None
        bottom = (nxt["headTop"] - 2 if nxt and nxt["headTop"] is not None else nxt["top"] - 6) if nxt else H - FOOTER_PT
        left, right = (24, half - 4) if m["col"] == 0 else (half + 4, W - 24)
        out.setdefault(m["num"], (left, max(0, m["top"] - 2), right, bottom))  # -2: 위쪽 출처 줄이 걸치지 않게
    return out


def _render(page, rect):
    import fitz
    from PIL import Image
    pix = page.get_pixmap(dpi=DPI, clip=fitz.Rect(*rect), alpha=False)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    # 흰 여백 줄이기
    gray = img.convert("L").point(lambda v: 0 if v > 235 else 255)
    bbox = gray.getbbox()
    if bbox:
        pad = 12
        img = img.crop((max(0, bbox[0] - pad), max(0, bbox[1] - pad), min(img.width, bbox[2] + pad), min(img.height, bbox[3] + pad)))
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=82)
    return "data:image/webp;base64," + base64.b64encode(buf.getvalue()).decode()


def crop_pdf(pdf_bytes, total):
    """시험지 PDF → {번호: {'prob': dataURI, 'expl': dataURI}}"""
    import fitz
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    probs, expls = {}, {}
    for page in doc:
        spans = _spans(page)
        texts = {s["t"].replace(" ", "") for s in spans}
        if any("빠른정답" in t for t in texts):
            continue  # 빠른정답 표 쪽 (작은 번호가 표로 늘어서 있어 잘못 잘림)
        # 해설 쪽: 단독 글자 '해설'이 있는 쪽. 문제 쪽에도 '정답률 NN%' 가 있으므로 '정답'으로 판단하면 안 됨
        is_expl = "해설" in texts
        if is_expl:
            ms = _marks(spans, page.rect.width, 15, True)
            for n, rect in _regions(page, ms, spans, False).items():
                if 1 <= n <= max(total, 1) and n not in expls:
                    expls[n] = (page.number, rect)
        else:
            ms = _marks(spans, page.rect.width, 15, False)
            for n, rect in _regions(page, ms, spans, True).items():
                if 1 <= n <= max(total, 1) and n not in probs:
                    probs[n] = (page.number, rect)
    items = {}
    for n in sorted(set(probs) | set(expls)):
        it = {}
        if n in probs:
            it["prob"] = _render(doc[probs[n][0]], probs[n][1])
        if n in expls:
            it["expl"] = _render(doc[expls[n][0]], expls[n][1])
        items[n] = it
    return items


def split_path(p):
    p = (p or "").lstrip("/")
    if p.startswith("exams/"):
        return "exams", p[len("exams/"):]
    return "exams", p


# ---------------------------------------------------------------- 실행
def main():
    k = Supa(env("KMMS_URL"), env("KMMS_SERVICE_KEY"))
    h = Supa(env("HUNTERS_URL"), env("HUNTERS_SERVICE_KEY"))

    payload, rounds, ambiguous, active = load_kmms(k)
    print(f"KMMS: 회차 {len(payload['rounds'])}개, 학생별 결과 {len(payload['rows'])}건, 동명이인으로 건너뜀 {ambiguous}건")

    # 학생 계정: 구글 시트 연동(roster_sync.py)이 없으면 캐치유 학생 기록으로 빠진 계정을 만든다 (처음 비밀번호 0000)
    if os.environ.get("HAS_GOOGLE") == "true":
        pass
    elif DRY:
        print(f"계정: 최근 3주 시험 본 학생 {len(active)}명 (DRY_RUN: 계정은 만들지 않음)")
    else:
        try:
            r = h.rpc("roster_sync", {"p": active})
            print(f"계정: 최근 3주 시험 본 학생 {len(active)}명 → {json.dumps(r, ensure_ascii=False)}")
        except RuntimeError as e:
            print(f"::warning::학생 계정 자동 생성 실패: {str(e)[:120]}")

    if DRY:
        print("DRY_RUN: 헌터스에는 쓰지 않았습니다.")
    else:
        r = h.rpc("catchu_sync_import", {"j": payload})
        print(f"헌터스 반영: {json.dumps(r, ensure_ascii=False)}")
        if r and r.get("skipped"):
            print(f"::warning::헌터스에 계정이 없는 학생 {r['skipped']}건은 건너뛰었습니다 (관리자 화면에서 확인).")

    # 읽기만 하는 호출이라 DRY_RUN 에서도 부른다 (헌터스 키·함수 설치 확인 겸)
    try:
        have = {x["round_id"]: x for x in (h.rpc("catchu_sync_have", {}) or [])}
    except RuntimeError as e:
        if not DRY:
            raise
        print(f"::error::헌터스 연결 실패 (HUNTERS_SERVICE_KEY 확인): {str(e)[:120]}")
        have = {}
    print(f"헌터스: 이미지가 올라가 있는 회차 {len(have)}개")
    made = no_pdf = failed = 0
    for rd in ([] if os.environ.get("SKIP_IMAGES") == "1" else rounds):
        total = int(rd.get("total") or 0)
        got = have.get(rd["id"], {})
        if not FORCE_IMAGES and total and got.get("probs", 0) >= total and got.get("expls", 0) >= total:
            continue
        paths = [p for p in (rd.get("examPath"), rd.get("retestPath")) if p]
        if not paths:
            no_pdf += 1
            continue
        items = {}
        for p in paths:
            try:
                bucket, key = split_path(p)
                part = crop_pdf(k.download(bucket, key), total)
            except Exception as e:  # 회차 하나가 실패해도 나머지는 계속
                print(f"::warning::회차 {rd['id']} 시험지 처리 실패: {type(e).__name__}")
                continue
            for n, it in part.items():
                cur = items.setdefault(n, {})
                for kk, v in it.items():
                    cur.setdefault(kk, v)
        if not items:
            failed += 1
            continue
        np_, ne = sum(1 for v in items.values() if "prob" in v), sum(1 for v in items.values() if "expl" in v)
        print(f"회차 {rd['id']}: 문항 {total}개 중 문제 이미지 {np_}개, 해설 이미지 {ne}개")
        if DRY:
            continue
        rows = [{"no": n, "prob": v.get("prob", ""), "expl": v.get("expl", "")} for n, v in sorted(items.items())]
        for i in range(0, len(rows), 6):  # 요청 하나를 작게
            h.rpc("catchu_sync_items", {"p_round": rd["id"], "p_items": rows[i:i + 6], "p_overwrite": FORCE_IMAGES})
        made += 1
    print(f"이미지: 새로 만든 회차 {made}개, 시험지 PDF 없는 회차 {no_pdf}개, 문항을 못 찾은 회차 {failed}개")


if __name__ == "__main__":
    main()
