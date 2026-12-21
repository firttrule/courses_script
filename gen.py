#!/usr/bin/env python3
"""gen.py: массовая генерация материалов по паспорту. 1 запрос = 1 файл (лекция: план + разделы).

Примеры:
  python gen.py lec T1.L1            лекция (план -> разделы)
  python gen.py prac T3.P1           практическое
  python gen.py sr T2.SR             самостоятельная работа
  python gen.py test T1.L1           10 вопросов теста по готовой лекции
  python gen.py slides T1.L1         слайды (.md) по готовой лекции
  python gen.py fix T1.L1 3 "замечание"   переделать раздел №3
  python gen.py batch lec --status rp     все недостающие лекции единиц status=rp
  python gen.py usage                сводка расходов из usage.csv

Переменные окружения: AITUNNEL_API_KEY, AITUNNEL_BASE_URL, AITUNNEL_MODEL, AITUNNEL_EXTRA_BODY (JSON).
"""
import argparse
import csv
import hashlib
import json
import os
import random
import re
import shutil
import sys
import time
from datetime import datetime

import requests

from common import (CACHE, DEFAULT_PASSPORT, OUT, ROOT, Passport, header_block,
                    load_prompts, out_path, passport_digest, unit_slice)

# ---- настройки (СВЕРИТЬ с документацией и кабинетом AITUNNEL) ----
BASE_URL = os.getenv("AITUNNEL_BASE_URL", "https://api.aitunnel.ru/v1")
API_KEY = os.getenv("AITUNNEL_API_KEY", "")
MODEL = os.getenv("AITUNNEL_MODEL", "deepseek-v4-flash-0731")
# Параметр отключения мышления зависит от провайдера: возьмите из документации AITUNNEL,
# например AITUNNEL_EXTRA_BODY='{"...": ...}'. Без него мышление может тратить токены (см. колонку reasoning в usage.csv).
# По умолчанию мышление выключено (проверено 21.12: {"reasoning": {"effort": "none"}} даёт reasoning=0).
EXTRA_BODY = json.loads(os.getenv("AITUNNEL_EXTRA_BODY", '{"reasoning": {"effort": "none"}}'))
# ₽ за 1 млн токенов: (кэш-ввод, ввод, вывод). Цифры из 02_Состояние, сверить в кабинете.
PRICES = {"deepseek-v4-flash-0731": (3.0, 12.0, 36.0)}
MAX_TOK = {"lec-plan": 1500, "lec-sec": 3500, "prac": 7000, "sr": 3500,
           "test": 3500, "slides": 4000, "fix": 3500}
SEC_PER_HOUR = 1.5      # разделов лекции на академический час
TEMP = 0.4
FORCE = False
TRUNC = "\n<!-- TRUNCATED -->"

PROMPTS = load_prompts()


def render(name, **kw):
    t = PROMPTS[name]
    for k, v in kw.items():
        t = t.replace("{{" + k + "}}", str(v))
    return t


def system_msg(p):
    # Неизменный префикс: роль + правила + паспорт. Тема идёт только в user-сообщении.
    return render("system", PASSPORT=passport_digest(p))


def log_usage(kind, uid, usage):
    cached = usage.get("prompt_cache_hit_tokens") or \
        (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
    pin = usage.get("prompt_tokens", 0)
    out = usage.get("completion_tokens", 0)
    reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
    pc, pi, po = PRICES.get(MODEL, (0, 0, 0))
    cost = ((pin - cached) * pi + cached * pc + out * po) / 1e6
    f = ROOT / "usage.csv"
    new = not f.exists()
    with f.open("a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["ts", "kind", "id", "model", "in", "cached", "out", "reasoning", "cost_rub"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), kind, uid, MODEL,
                    pin, cached, out, reasoning, round(cost, 4)])
    print(f"    [{kind} {uid}] in={pin} (кэш {cached}) out={out} (мышление {reasoning}) ≈ {cost:.3f} ₽")


def call(system, user, kind, uid):
    payload = {"model": MODEL, "temperature": TEMP,
               "max_tokens": MAX_TOK[kind],
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user}], **EXTRA_BODY}
    key = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:24]
    cf = CACHE / f"{key}.json"
    if cf.exists() and not FORCE:
        return json.loads(cf.read_text(encoding="utf-8"))["text"]
    if not API_KEY:
        sys.exit("Не задан AITUNNEL_API_KEY")
    for attempt in range(4):
        try:
            r = requests.post(f"{BASE_URL}/chat/completions",
                              headers={"Authorization": f"Bearer {API_KEY}"},
                              json=payload, timeout=600)
        except requests.RequestException as e:
            err = str(e)
        else:
            if r.status_code == 200:
                break
            if r.status_code != 429 and r.status_code < 500:
                sys.exit(f"HTTP {r.status_code}: {r.text[:500]}")
            err = f"HTTP {r.status_code}"
        if attempt == 3:
            sys.exit(f"Запрос не удался: {err}")
        wait = 5 * 2 ** attempt
        print(f"    {err}, повтор через {wait} с")
        time.sleep(wait)
    data = r.json()
    ch = data["choices"][0]
    text = ch["message"].get("content") or ""
    log_usage(kind, uid, data.get("usage", {}))
    if ch.get("finish_reason") == "length":
        print("    ВНИМАНИЕ: ответ обрезан по max_tokens, в кэш не пишу")
        return text + TRUNC
    CACHE.mkdir(exist_ok=True)
    cf.write_text(json.dumps({"text": text}, ensure_ascii=False), encoding="utf-8")
    return text


def clean_body(t):
    """Убрать заголовок раздела, который модель могла добавить, остальные #/## понизить до ###."""
    t = re.sub(r"\A\s*#{1,2}[^\n]*\n", "", t)
    return re.sub(r"(?m)^#{1,2}(?=\s)", "###", t).strip()


def save(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(f"  -> {path.relative_to(ROOT)}")


def need(p, uid, typ):
    if uid not in p.units:
        sys.exit(f"Нет единицы {uid} в паспорте")
    if p.units[uid]["type"] != typ:
        sys.exit(f"{uid}: тип {p.units[uid]['type']}, ожидался {typ}")
    return p.units[uid]


# ---------------- лекция ----------------
def parse_plan(txt):
    res = []
    for ln in txt.splitlines():
        m = re.match(r"\s*\d+[.)]\s+(.+)", ln)
        if m:
            res.append(m.group(1).replace("**", "").strip())
    return res


def gen_lec(p, uid, replan=False):
    u = need(p, uid, "lec")
    out = out_path(uid)
    if out.exists() and not FORCE:
        return print(f"{uid}: уже есть, пропуск (--force чтобы пересоздать)")
    print(f"{uid}: лекция")
    sysm, sl = system_msg(p), unit_slice(p, uid)
    plan_f = CACHE / f"{uid}.plan.md"   # план можно править руками до генерации разделов
    if replan or FORCE or not plan_f.exists():
        n = max(4, round(u["h"] * SEC_PER_HOUR))
        plan = call(sysm, render("lec_plan", UNIT=sl, N=n), "lec-plan", uid)
        if TRUNC in plan:
            sys.exit("План обрезан по max_tokens: поднимите lec-plan в MAX_TOK и запустите снова")
        save(plan_f, plan)
    items = parse_plan(plan_f.read_text(encoding="utf-8"))
    if len(items) < 3:
        sys.exit(f"План {plan_f} разобран плохо ({len(items)} пунктов). Поправьте руками или --replan")
    plan_txt = "\n".join(f"{i}. {t}" for i, t in enumerate(items, 1))
    parts = [header_block(p, uid)]
    for i, line in enumerate(items, 1):
        title = re.split(r"\s+[—-]\s+", line, maxsplit=1)[0].strip()
        body = call(sysm, render("lec_section", UNIT=sl, PLAN=plan_txt, I=i, TITLE=title), "lec-sec", uid)
        body = clean_body(body)
        if i < len(items):   # итоги и контрольные вопросы бывают только в последнем разделе
            body = re.split(r"(?m)^###\s*(?:Итоги|Контрольные вопросы)", body)[0].strip()
        parts.append(f"## {i}. {title}\n\n{body}\n")
    save(out, "\n".join(parts))


# ---------------- практическое / СР ----------------
def gen_simple(p, uid, typ):
    u = need(p, uid, typ)
    out = out_path(uid)
    if out.exists() and not FORCE:
        return print(f"{uid}: уже есть, пропуск")
    print(f"{uid}: {typ}")
    body = call(system_msg(p), render(typ, UNIT=unit_slice(p, uid), H=u["h"]), typ, uid)
    body = re.sub(r"\A\s*#\s[^\n]*\n", "", body).strip()   # заголовок первого уровня добавляет скрипт
    save(out, header_block(p, uid) + body + "\n")


# ---------------- тест ----------------
def parse_json(raw):
    a, b = raw.find("["), raw.rfind("]")
    if a < 0 or b < 0:
        raise ValueError("нет JSON-массива")
    return json.loads(raw[a:b + 1])


def gen_test(p, uid, n=10):
    u = need(p, uid, "lec")
    lec = out_path(uid)
    if not lec.exists():
        return print(f"{uid}: нет лекции, тест не делаю")
    jf = out_path(uid, "test.json")
    if jf.exists() and not FORCE:
        return print(f"{uid}: тест уже есть, пропуск")
    print(f"{uid}: тест")
    raw = call(system_msg(p), render("test", UNIT=unit_slice(p, uid), N=n,
                                     LECTURE=lec.read_text(encoding="utf-8")[:30000]), "test", uid)
    try:
        qs = parse_json(raw)
        for q in qs:
            assert len(q["options"]) == 4 and 0 <= int(q["correct"]) < 4
    except Exception as e:
        save(CACHE / f"{uid}.test.raw.txt", raw)
        return print(f"  ОШИБКА разбора JSON ({e}); сырой ответ в cache/{uid}.test.raw.txt")
    rng = random.Random(uid)   # перемешиваем варианты, чтобы не зависеть от привычек модели
    for q in qs:
        idx = list(range(4))
        rng.shuffle(idx)
        q["options"] = [q["options"][i] for i in idx]
        q["correct"] = idx.index(int(q["correct"]))
    save(jf, json.dumps(qs, ensure_ascii=False, indent=1))
    L = [f"# Тест к {uid}. {u['title']}\n"]
    for i, q in enumerate(qs, 1):
        L.append(f"**{i}. {q['q']}**\n")
        L += [f"{'абвг'[j]}) {o}" for j, o in enumerate(q["options"])]
        L.append("")
    L.append("## Ключ\n")
    L += [f"{i}. {'абвг'[q['correct']]} ({q.get('zu', '')}) — {q.get('explanation', '')}"
          for i, q in enumerate(qs, 1)]
    save(out_path(uid, "test.md"), "\n".join(L) + "\n")


# ---------------- слайды ----------------
def gen_slides(p, uid):
    need(p, uid, "lec")
    lec = out_path(uid)
    if not lec.exists():
        return print(f"{uid}: нет лекции")
    out = out_path(uid, "slides.md")
    if out.exists() and not FORCE:
        return print(f"{uid}: слайды уже есть, пропуск")
    print(f"{uid}: слайды")
    save(out, call(system_msg(p), render("slides", UNIT=unit_slice(p, uid),
                                         LECTURE=lec.read_text(encoding="utf-8")[:30000]),
                   "slides", uid).strip() + "\n")


# ---------------- переделка раздела ----------------
def gen_fix(p, uid, n, remark):
    f = out_path(uid)
    if not f.exists():
        sys.exit(f"Нет файла {f}")
    parts = re.split(r"(?m)^(?=## )", f.read_text(encoding="utf-8"))   # parts[0] = шапка
    if not 1 <= n < len(parts):
        sys.exit(f"Разделов (## ): {len(parts) - 1}, а запрошен №{n}")
    heading, _, body = parts[n].partition("\n")
    titles = "\n".join(x.split("\n", 1)[0] for x in parts[1:])
    print(f"{uid}: переделка раздела {n}")
    new = call(system_msg(p), render("fix", UNIT=unit_slice(p, uid), TITLES=titles, HEADING=heading,
                                     SECTION=body.strip(), REMARK=remark), "fix", uid)
    shutil.copy(f, f.with_name(f.name + ".bak"))
    parts[n] = f"{heading}\n\n{clean_body(new)}\n\n"
    save(f, "".join(parts))


# ---------------- batch / usage ----------------
def cmd_batch(p, a):
    ids = [i for i in p.order if p.units[i]["type"] == (a.kind if a.kind in ("lec", "prac", "sr") else "lec")]
    if a.theme:
        ids = [i for i in ids if p.units[i]["theme"] == a.theme]
    if a.status:
        ids = [i for i in ids if p.units[i].get("status") == a.status]
    if a.kind == "test":
        ids = [i for i in ids if out_path(i).exists()]
    done = {"lec": "md", "prac": "md", "sr": "md", "test": "test.json"}[a.kind]
    ids = [i for i in ids if not out_path(i, done).exists() or FORCE][:a.limit or None]
    print(f"К генерации: {len(ids)}: {', '.join(ids)}")
    for i in ids:
        run_one(p, a.kind, i, a)


def cmd_usage():
    f = ROOT / "usage.csv"
    if not f.exists():
        return print("usage.csv пуст")
    agg = {}
    for r in csv.DictReader(f.open(encoding="utf-8")):
        s = agg.setdefault(r["kind"], [0, 0, 0, 0, 0, 0.0])
        s[0] += 1
        for k, name in enumerate(["in", "cached", "out", "reasoning"], 1):
            s[k] += int(r[name])
        s[5] += float(r["cost_rub"])
    print(f"{'вид':10}{'запр.':>6}{'вход':>10}{'кэш':>10}{'выход':>9}{'мышл.':>8}{'₽':>9}")
    for k, s in agg.items():
        print(f"{k:10}{s[0]:6}{s[1]:10}{s[2]:10}{s[3]:9}{s[4]:8}{s[5]:9.2f}")
    print(f"{'ИТОГО':10}{sum(s[0] for s in agg.values()):6}{'':37}{sum(s[5] for s in agg.values()):9.2f}")


def run_one(p, kind, uid, a):
    if kind == "lec":
        gen_lec(p, uid, getattr(a, "replan", False))
    elif kind in ("prac", "sr"):
        gen_simple(p, uid, kind)
    elif kind == "test":
        gen_test(p, uid)
    elif kind == "slides":
        gen_slides(p, uid)


def main():
    global FORCE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--passport", default=str(DEFAULT_PASSPORT))
    ap.add_argument("--force", action="store_true", help="пересоздать, игнорируя файлы и кэш")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for k in ("lec", "prac", "sr", "test", "slides"):
        s = sub.add_parser(k)
        s.add_argument("ids", nargs="+")
        if k == "lec":
            s.add_argument("--replan", action="store_true")
    s = sub.add_parser("fix")
    s.add_argument("id")
    s.add_argument("section", type=int)
    s.add_argument("remark")
    s = sub.add_parser("batch")
    s.add_argument("kind", choices=["lec", "prac", "sr", "test"])
    s.add_argument("--theme")
    s.add_argument("--status", choices=["rp", "adapted"])
    s.add_argument("--limit", type=int)
    sub.add_parser("usage")
    a = ap.parse_args()
    FORCE = a.force
    OUT.mkdir(exist_ok=True)
    CACHE.mkdir(exist_ok=True)
    if a.cmd == "usage":
        return cmd_usage()
    if not EXTRA_BODY:
        print("Примечание: AITUNNEL_EXTRA_BODY не задан, мышление не отключено (проверьте колонку reasoning).")
    p = Passport(a.passport)
    if a.cmd == "fix":
        gen_fix(p, a.id, a.section, a.remark)
    elif a.cmd == "batch":
        cmd_batch(p, a)
    else:
        for uid in a.ids:
            run_one(p, a.cmd, uid, a)


if __name__ == "__main__":
    main()
