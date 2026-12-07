#!/usr/bin/env python3
"""
Спуфер прохождения урока «Урок цифры» с выдачей именного сертификата.

Скрипт сам определяет урок по ссылке (страница урока или тренажёр), подбирает
тренажёр под класс, ставит прохождение и максимальную оценку, из-за которой
сайт выдаёт соответствующий уроку и классу сертификат.

Примеры:
  python spoof.py "https://xn--h1adlhdnlo2c.xn--p1ai/lessons/ui" --class 9
  python spoof.py "https://xn--h1adlhdnlo2c.xn--p1ai/lessons/gamedev"
  python spoof.py "https://ui.datalesson.ru/data/?grade=2&session_id=..."
  python spoof.py --serve

Имя вводится на странице сертификата; с --name скрипт сразу заберёт PDF.
"""
import argparse
import base64
import json
import os
import re
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

SITE = "https://xn--h1adlhdnlo2c.xn--p1ai"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139 Safari/537.36"
OUT = Path.home() / "Сертификаты"

VERBOSE = False
SESSION_RE = re.compile(r"session_id=([A-Za-z0-9\-]+)")
IMAGE_RE = re.compile(r"/uploads/certificates/([a-f0-9]+\.(?:jpg|png))")
TRAINER_RE = re.compile(r"initTrainer\(this,\s*(\d+),\s*(\d+)")


def log(*a):
    if VERBOSE:
        print("[*]", *a, file=sys.stderr, flush=True)


# ----------------------------------------------------------------- сессия


def session_from_input(raw: str) -> str:
    raw = raw.strip()
    m = SESSION_RE.search(raw)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9\-]{16,}", raw):
        return raw
    raise ValueError("в ссылке нет session_id")


def lesson_page(link: str) -> str:
    """Приводит ссылку к странице урока на основном сайте."""
    link = link.strip()
    if "/lessons/" in link and "session_id=" not in link:
        return link.split("?")[0].split("#")[0]
    raise ValueError("это не страница урока — передай ссылку на урок")


def detect_lesson(url: str, http: requests.Session) -> tuple[str, str, list[str], set[str]]:
    """Возвращает (url урока, id урока, id тренажёров, допустимые картинки сертификатов)."""
    page = http.get(url, timeout=30)
    page.raise_for_status()
    text = page.text

    slug = re.search(r"/lessons/([^/?#]+)", url)
    if not slug:
        raise ValueError("не понял, что за урок")
    slug = slug.group(1)
    clean_url = f"{SITE}/lessons/{slug}"

    block = ""
    i = text.find('id="l-trainers"')
    if i >= 0:
        block = text[i:i + 12000]

    own = TRAINER_RE.findall(block)
    all_tr = TRAINER_RE.findall(text)
    if not own and all_tr:
        # старый урок без своих тренажёров — используем то, что отдаёт страница
        own = all_tr
        log("у урока нет своих тренажёров, беру доступные на странице")
    if not own:
        raise RuntimeError("на странице нет тренажёров — урок, похоже, архивный")

    lesson_id = re.search(r'name="id_lesson" value="(\d+)"', text)
    if lesson_id:
        lesson_id = lesson_id.group(1)
    else:
        lesson_id = own[0][0]

    trainers, seen = [], set()
    for lid, tid in own:
        if lid != lesson_id:
            continue
        if tid not in seen:
            seen.add(tid)
            trainers.append(tid)
    if not trainers:
        trainers = list(dict.fromkeys(t for _, t in own))

    allowed = set(IMAGE_RE.findall(text))
    return clean_url, lesson_id, trainers, allowed


def pick_trainer(trainers: list[str], grade: int) -> str:
    if len(trainers) == 1:
        return trainers[0]
    if len(trainers) == 2:
        return trainers[0] if grade <= 9 else trainers[1]
    return trainers[0] if grade <= 4 else trainers[1] if grade <= 9 else trainers[2]


def create_session(url: str, grade: int, region: str, city: str) -> tuple[str, str, str]:
    """Создаёт сессию ученика. Возвращает (session_id, ссылка на тренажёр, id урока)."""
    http = requests.Session()
    http.headers["User-Agent"] = UA
    lesson_url, lesson_id, trainers, _ = detect_lesson(url, http)
    trainer_id = pick_trainer(trainers, grade)

    page = http.get(lesson_url, timeout=30)
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
    if not token:
        raise RuntimeError("не нашёл csrf-token")
    token = token.group(1)

    region_id = None
    for value, label in re.findall(r'<option value="(\d+)"[^>]*>([^<]+)', page.text):
        if label.strip().lower() == region.strip().lower():
            region_id = value
            break
    if not region_id:
        raise RuntimeError(f"регион «{region}» не найден")

    cities = http.get(f"{SITE}/load-region-cities", params={"rnd": "x", "id": region_id, "id_city": ""}, timeout=30).text
    city_id = next((v for v, label in re.findall(r'<option\s+value="(\d+)"[^>]*>([^<]+)', cities)
                    if label.strip().lower() == city.strip().lower()), None)
    if not city_id:
        raise RuntimeError(f"город «{city}» не найден в регионе")

    r = http.post(f"{SITE}/trainer/send-request", data={
        "_token": token,
        "id_lesson": lesson_id,
        "id_trainer": trainer_id,
        "type": "pupil",
        "pass_type": "self",
        "grade": grade,
        "grades[]": grade,
        "id_region": region_id,
        "id_city": city_id,
        "not_from_russia": 0,
        "id_country": 0,
        "offline": 0,
    }, headers={"X-Requested-With": "XMLHttpRequest", "Referer": lesson_url}, timeout=30)

    payload = r.json()
    if not payload.get("status"):
        raise RuntimeError(f"сайт не создал сессию: {payload.get('message') or payload}")
    log(f"урок {lesson_id}, тренажёр {trainer_id} (класс {grade})")
    return session_from_input(payload["url"]), payload["url"], lesson_id


def create_session_by_ids(lesson_url: str, lesson_id: int, trainer_id: int,
                          grade: int, region_id: int, city_id: int, role: str) -> str:
    """Создаёт сессию с нужной ролью, когда исходная сессия не того типа."""
    http = requests.Session()
    http.headers["User-Agent"] = UA
    page = http.get(lesson_url, timeout=30)
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
    if not token:
        raise RuntimeError("не нашёл csrf-token")
    r = http.post(f"{SITE}/trainer/send-request", data={
        "_token": token.group(1),
        "id_lesson": lesson_id,
        "id_trainer": trainer_id,
        "type": role,
        "pass_type": "self",
        "grade": grade,
        "grades[]": grade,
        "id_region": region_id,
        "id_city": city_id,
        "not_from_russia": 0,
        "id_country": 0,
        "offline": 0,
    }, headers={"X-Requested-With": "XMLHttpRequest", "Referer": lesson_url}, timeout=30)
    payload = r.json()
    if not payload.get("status"):
        raise RuntimeError(f"сайт не создал сессию: {payload.get('message') or payload}")
    return session_from_input(payload["url"])


def webhook(session_id: str, score: int) -> str:
    r = requests.post(f"{SITE}/trainer/webhook", json={"session_id": session_id, "score": score}, timeout=30)
    r.raise_for_status()
    link = r.json().get("link")
    if not link:
        raise RuntimeError(f"вебхук не вернул ссылку: {r.text}")
    return link


def cert_image(cert_url: str) -> str | None:
    """Картинка сертификата, которую сайт выбрал для сессии."""
    html = requests.get(cert_url, timeout=30).text
    m = re.search(r"cdata = '([^']+)'", html)
    if not m:
        return None
    try:
        return json.loads(base64.b64decode(m.group(1)))["cert_image"]
    except Exception:  # noqa: BLE001
        return None


def spoof_with_best_score(session_id: str, allowed: set[str], score: int | None) -> tuple[str, str]:
    """Помечает прохождение. score=None — подобрать лучший сертификат, иначе поставить оценку."""
    link = webhook(session_id, 0)
    base = cert_image(link)
    if score is None:
        best_img, best_score = base, 0
        for sc in (1, 2, 3, 4, 5):
            img = cert_image(webhook(session_id, sc)) or base
            if img == base:
                break
            best_img, best_score = img, sc
        if best_score == 0:
            webhook(session_id, 0)
        return link, best_img or ""

    img = base if score == 0 else (cert_image(webhook(session_id, score)) or base)
    if img != base:
        return link, img
    # оценка даёт обычный серт — ищем ближайшую, которая даёт уровневый
    for alt in range(score - 1, 0, -1):
        img = cert_image(webhook(session_id, alt))
        if img and img != base:
            return link, img
    webhook(session_id, 0)
    return link, base or ""


# -------------------------------------------------------------- сертификат


def make_cert(cert_url: str, name: str, outdir: Path) -> tuple[Path, Path]:
    outdir.mkdir(parents=True, exist_ok=True)
    slug = re.search(r"/lessons/([^/]+)/certificate", cert_url)
    safe = re.sub(r"\W+", "_", name, flags=re.UNICODE).strip("_")
    base = outdir / f"{(slug.group(1) if slug else 'cert')}_{safe}"

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1400, "height": 1000}, locale="ru-RU", accept_downloads=True)
        page = ctx.new_page()
        page.goto(cert_url, wait_until="networkidle")
        page.locator('a.mod--cert-download[onclick*="dwn-cert"]').first.click()
        page.locator('#dwn-cert input[name="name[]"]').fill(name)
        with page.expect_download(timeout=30000) as dl:
            page.locator("#form-cert-down-btn").click()
        pdf = base.with_suffix(".pdf")
        dl.value.save_as(pdf)
        browser.close()

    png = base.with_suffix(".png")
    if os.system(f'pdftoppm -png -r 120 -singlefile "{pdf}" "{base}" 2>/dev/null') == 0 and png.exists():
        return pdf, png
    return pdf, pdf


# ------------------------------------------------------------------ флоу


def run(link: str, name: str | None, grade: int, region: str, city: str,
        outdir: Path, open_file: bool, score: int | None, role: str = "pupil"):
    if "/lessons/" in link and "session_id=" not in link:
        sid, _, _ = create_session(link, grade, region, city)
        allowed = set()
    else:
        sid = session_from_input(link)
        info = session_info(sid)
        log(f"сессия {sid}: урок {info['id_lesson']}, класс {info['grade']}, роль {info['type']}")
        allowed = set()
        if role and info["type"] != role:
            # роль не та (например учитель) — делаем новую сессию нужной роли
            link0 = webhook(sid, 0)
            slug = re.search(r"/lessons/([^/]+)/certificate", link0)
            if slug:
                lesson_url = f"{SITE}/lessons/{slug.group(1)}"
                sid = create_session_by_ids(lesson_url, info["id_lesson"], info["id_trainer"],
                                            info["grade"] or grade, info["id_region"] or 1,
                                            info["id_city"] or 1, role)
                log(f"пересоздал сессию как {role}: {sid}")

    cert_link, img = spoof_with_best_score(sid, allowed, score)
    log(f"прохождение: {cert_link}")

    if not name:
        log("открываю страницу сертификата — имя впиши сам")
        os.system(f'xdg-open "{cert_link}" >/dev/null 2>&1 &')
        return {"cert_link": cert_link, "cert_image": img, "pdf": None}

    pdf, preview = make_cert(cert_link, name, outdir)
    log(f"PDF: {pdf}")
    if preview != pdf:
        log(f"PNG: {preview}")
    if open_file:
        os.system(f'xdg-open "{pdf}" >/dev/null 2>&1 &')
    return {"cert_link": cert_link, "cert_image": img, "pdf": str(pdf), "preview": str(preview)}


def session_info(sid: str) -> dict:
    r = requests.get(f"{SITE}/api/v2/get_session", params={"session_id": sid}, timeout=30)
    r.raise_for_status()
    return r.json()


# ----------------------------------------------------------------- сервер

PAGE = """<!doctype html><html lang=ru><meta charset=utf-8><title>Спуф урока</title>
<style>
body{{font:15px system-ui;background:#111;color:#eee;max-width:760px;margin:40px auto;padding:0 16px}}
input,select{{width:100%;padding:10px;margin:6px 0;background:#1c1c1c;border:1px solid #333;color:#eee;border-radius:8px}}
button{{padding:12px 18px;background:#7a5af8;color:#fff;border:0;border-radius:8px;font-weight:600;cursor:pointer}}
pre{{background:#1a1a1a;padding:12px;border-radius:8px;white-space:pre-wrap}}
a{{color:#8ab4ff}}
</style>
<h2>Спуф «Урока цифры»</h2>
<p>Вставь ссылку на страницу урока или на тренажёр — урок, тренажёр и сертификат определятся сами.</p>
<form id=f>
<input id=link placeholder="https://xn--h1adlhdnlo2c.xn--p1ai/lessons/ui или ссылка тренажёра">
<input id=grade placeholder="Класс (если создаём сессию, по умолчанию 9)" value="9">
<input id=score placeholder="Оценка 1-5 (по умолчанию 5)" value="5">
<button>Заспуфить прохождение</button>
</form>
<pre id=out>готов</pre>
<script>
f.onsubmit = async e => {{
  e.preventDefault(); out.textContent = 'работаю…';
  const r = await fetch('/api', {{method:'POST', headers:{{'content-type':'application/json'}},
    body: JSON.stringify({{link: link.value, grade: grade.value, score: score.value}})}});
  const j = await r.json();
  out.innerHTML = j.error ? 'Ошибка: ' + j.error :
    'Готово. <a target=_blank href="' + j.cert_link + '">Открыть страницу сертификата</a> — впиши имя и жми «Скачать».';
}};
</script>"""


def serve(port: int, outdir: Path):
    lock = threading.Lock()

    class H(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self._send(200, PAGE)
            if self.path.startswith("/files/"):
                f = outdir / urllib.parse.unquote(self.path[7:])
                if f.is_file():
                    ctype = "application/pdf" if f.suffix == ".pdf" else "image/png"
                    return self._send(200, f.read_bytes(), ctype)
            self._send(404, "нет")

        def do_POST(self):
            if self.path != "/api":
                return self._send(404, "нет")
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                try:
                    sc = str(body.get("score") or "5").lower()
                    res = run(body["link"], body.get("name") or None, int(body.get("grade") or 9),
                              body.get("region") or "Архангельская область",
                              body.get("city") or "Северодвинск", outdir, False,
                              None if sc == "auto" else int(sc))
                except Exception as e:  # noqa: BLE001
                    return self._send(200, json.dumps({"error": str(e)}), "application/json")
            self._send(200, json.dumps(res), "application/json")

        def log_message(self, *a):
            pass

    print(f"[*] http://127.0.0.1:{port}/  (файлы в {outdir})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


# ------------------------------------------------------------------- CLI


def main():
    p = argparse.ArgumentParser(description="Спуфер урока «Урок цифры» с выдачей сертификата")
    p.add_argument("link", nargs="?", help="ссылка на урок или на тренажёр")
    p.add_argument("--name", help="Имя Фамилия: если указать — сразу PDF, иначе страница для ручного ввода")
    p.add_argument("--class", dest="grade", type=int, default=9, help="класс (для создания сессии), по умолчанию 9")
    p.add_argument("--region", default="Архангельская область")
    p.add_argument("--city", default="Северодвинск")
    p.add_argument("--score", default="5", help="оценка 1-5, по умолчанию 5; auto — подобрать лучший сертификат")
    p.add_argument("--role", default="pupil", choices=["pupil", "teacher", "parent"], help="роль, по умолчанию pupil")
    p.add_argument("-v", "--verbose", action="store_true", help="логи в stderr")
    p.add_argument("--out", default=str(OUT), help="куда сохранять PDF (при --name)")
    p.add_argument("--serve", action="store_true", help="поднять локальную форму")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--open", action="store_true", help="открыть PDF после генерации")
    a = p.parse_args()

    outdir = Path(a.out).expanduser()
    if a.serve:
        return serve(a.port, outdir)
    if not a.link:
        p.error("нужна ссылка (или --serve)")
    global VERBOSE
    VERBOSE = a.verbose
    score = None if str(a.score).lower() == "auto" else int(a.score)
    res = run(a.link, a.name, a.grade, a.region, a.city, outdir, a.open, score, a.role)
    print(res["cert_link"])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print("Ошибка:", e, file=sys.stderr)
        sys.exit(1)
