#!/usr/bin/env python3
"""checks.py: автопроверки готовых файлов без модели. Отчёт: out/checks.md.

  python checks.py                 все файлы в out/
  python checks.py T3.P1 T1.L1     только эти единицы
  python checks.py --no-sql        без запуска SQL (PostgreSQL не нужен)

SQL выполняется на PostgreSQL: PG_DSN, по умолчанию postgresql://postgres:postgres@localhost:5432/postgres
Нужны: pip install pyyaml "psycopg[binary]"
Поднять сервер: docker run -d --name pgchk -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16
"""
import argparse
import hashlib
import json
import os
import re
import sys
import uuid

from common import DEFAULT_PASSPORT, OUT, Passport, out_path

PG_DSN = os.getenv("PG_DSN", "postgresql://postgres:postgres@localhost:5432/postgres")
MIN_WORDS_PER_H = {"lec": 350}           # лекция: минимум слов на академический час
MIN_WORDS = {"prac": 400, "sr": 150}
MAX_WORDS_PER_H = 1500
SIM_LIMIT = 0.25                          # доля общих 5-грамм между двумя файлами
REQUIRED = {
    "prac": ["Цель работы", "Теоретическая справка", "Задания", "Критерии оценки",
             "Контрольные вопросы", "Эталонные решения"],
    "sr": ["Цель", "Задание", "Требования к результату", "Критерии оценки"],
}
EXEC_TAGS = {"setup", "run", "solution"}
# (регэксп, уровень, сообщение)
NORM_REFS = [(r"ГОСТ", "ERR", "ГОСТ в тексте (в паспорте нет, выдумка вероятна)"),
             (r"\bФЗ\b|Федеральн\w+ закон", "ERR", "ссылка на закон"),
             (r"СанПиН", "ERR", "СанПиН"),
             (r"[Пп]риказ\w*\s+(?:Минобр|Министер|N|№)", "ERR", "ссылка на приказ"),
             (r"ISO[/ ]?(?:IEC)?\s*\d+|ANSI|RFC\s*\d+", "WARN", "ссылка на международный стандарт, проверить")]
DIALECT = [(r"\bTOP\s+\d+", "T-SQL TOP"), (r"\bIDENTITY\s*\(", "T-SQL IDENTITY"),
           (r"\bISNULL\s*\(", "T-SQL ISNULL"), (r"\bGETDATE\s*\(", "T-SQL GETDATE"),
           (r"AUTO_INCREMENT", "MySQL AUTO_INCREMENT"), (r"\bNVARCHAR\b", "T-SQL NVARCHAR"),
           (r"xBase|FoxPro|dBase", "xBase")]
JUNK = r"(?im)^(конечно|вот |надеюсь|как языковая модель|разумеется)|\{\{|TODO|<!-- TRUNCATED"


class Block:
    def __init__(self, lang, tags, code, line):
        self.lang, self.tags, self.code, self.line = lang, tags, code, line


def parse_blocks(text):
    res = []
    for m in re.finditer(r"(?ms)^```([^\s`]*)[ \t]*([^\n]*)\n(.*?)^```[ \t]*$", text):
        res.append(Block(m.group(1).lower(), set(m.group(2).lower().split()), m.group(3),
                         text[:m.start()].count("\n") + 1))
    return res


def words(t):
    return len(re.findall(r"\w+", re.sub(r"(?s)```.*?```", " ", t)))


def headings(text):
    return re.findall(r"(?m)^## (.+)$", text)


# ---------------- SQL ----------------
def run_sql(blocks, errs):
    try:
        import psycopg
        admin = psycopg.connect(PG_DSN, autocommit=True)
    except Exception as e:
        errs.append(("ERR", f"SQL не проверен: нет соединения с PostgreSQL ({str(e).splitlines()[0]})"))
        return
    scen, cur = [], None
    for b in blocks:
        if b.lang != "sql" or not (b.tags & EXEC_TAGS):
            continue
        if "setup" in b.tags or cur is None:
            cur = []
            scen.append(cur)
        cur.append(b)
    for sc in scen:
        name = "chk_" + uuid.uuid4().hex[:10]
        roles = {r for b in sc for r in re.findall(r'(?i)CREATE\s+(?:ROLE|USER)\s+"?(\w+)', b.code)}
        for r in roles:
            try:
                admin.execute(f'DROP ROLE IF EXISTS "{r}"')
            except Exception:
                pass
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            conn = psycopg.connect(PG_DSN, dbname=name, autocommit=True, options="-c statement_timeout=10000")
            for b in sc:
                try:
                    conn.execute(b.code)
                except Exception as e:
                    errs.append(("ERR", f"SQL строка {b.line}: {str(e).splitlines()[0]}"))
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
            conn.close()
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            for r in roles:
                try:
                    admin.execute(f'DROP ROLE IF EXISTS "{r}"')
                except Exception:
                    pass
    admin.close()


def style_check(text):
    """Мягкие предупреждения о форме лекции."""
    w, run, in_code = [], 0, False
    lines = [l for l in text.splitlines() if l.strip()]
    lst = sum(1 for l in lines if re.match(r"\s*([-*]|\d+\.)\s", l))
    if lst / max(len(lines), 1) > 0.5:
        w.append("больше половины строк — списки")
    if re.search(r"\b(SELECT|INSERT|CREATE TABLE)\b", text) and not re.search(r"(?m)^```sql", text):
        w.append("SQL упомянут, но нет блока ```sql")
    for l in text.splitlines():
        if l.startswith("```"):
            in_code = not in_code
            run = 0
        elif in_code or l.startswith("|") or re.match(r"\s*([-*]|\d+\.)\s", l) or l.startswith("#"):
            run = 0
        else:
            run += len(l.split())
            if run > 900:
                w.append("900+ слов подряд без таблицы, списка или кода")
                break
    return w

# ---------------- проверки файлов ----------------
def check_doc(p, uid, text, no_sql):
    u = p.units[uid]
    typ, errs = u["type"], []
    n = words(text)
    # длина
    if typ == "lec":
        if n < MIN_WORDS_PER_H["lec"] * u["h"]:
            errs.append(("WARN", f"короткая лекция: {n} слов при {u['h']} ч (минимум {MIN_WORDS_PER_H['lec'] * u['h']})"))
        if n > MAX_WORDS_PER_H * u["h"]:
            errs.append(("WARN", f"слишком длинно: {n} слов"))
    elif n < MIN_WORDS[typ]:
        errs.append(("WARN", f"коротко: {n} слов (минимум {MIN_WORDS[typ]})"))
    # структура
    hs = headings(text)
    if "**Знать/уметь:**" not in text or "**Компетенции:**" not in text:
        errs.append(("ERR", "нет шапки (знать/уметь, компетенции)"))
    if typ == "lec":
        if len(hs) < 4:
            errs.append(("ERR", f"разделов {len(hs)}, нужно не меньше 4"))
        if not hs or "контрольные вопросы" not in hs[-1].lower():
            errs.append(("ERR", "последний раздел не «Итоги и контрольные вопросы»"))
        if len(hs) != len(set(h.lower() for h in hs)):
            errs.append(("ERR", "повторяются заголовки разделов"))
        for msg in style_check(text):
            errs.append(("WARN", msg))
    else:
        for req in REQUIRED[typ]:
            if not any(h.startswith(req) for h in hs):
                errs.append(("ERR", f"нет раздела «{req}»"))
        extra = [h for h in hs if not any(h.startswith(r) for r in REQUIRED[typ])]
        if extra:
            errs.append(("WARN", f"лишние разделы ##: {extra}"))
    # коды ОК/ПК
    allowed = {re.sub(r"\s+", " ", k) for k in p.d["competences"]}
    for m in set(re.findall(r"(?:ОК|ПК)\s*\d+(?:\.\d+)?", text)):
        code = re.sub(r"\s+", " ", re.sub(r"(ОК|ПК)\s*", r"\1 ", m))
        if code not in allowed:
            errs.append(("ERR", f"код {code} отсутствует в паспорте"))
    # нормативные ссылки, диалект, мусор
    for rx, lvl, msg in NORM_REFS:
        if re.search(rx, text):
            errs.append((lvl, msg))
    for b in parse_blocks(text):
        if b.lang == "sql":
            for rx, msg in DIALECT:
                if re.search(rx, b.code, re.I):
                    errs.append(("WARN", f"диалект ({msg}), строка {b.line}"))
            if re.search(r"(?m)^\s*\\[a-zA-Z]", b.code):
                errs.append(("ERR", f"psql-метакоманда в блоке sql, строка {b.line}"))
    if re.search(JUNK, text):
        errs.append(("ERR", "служебный мусор: вступление модели, {{ }}, TODO или обрезка (TRUNCATED)"))
    # практические: задания и решения
    if typ == "prac":
        tasks = len(re.findall(r"(?m)^### Задание", text))
        sols = sum(1 for b in parse_blocks(text) if "solution" in b.tags)
        if tasks == 0:
            errs.append(("ERR", "нет заданий (### Задание N)"))
        elif sols < tasks and "sql" in text:
            errs.append(("WARN", f"решений solution {sols}, заданий {tasks}"))
    # выполнение SQL
    if not no_sql:
        run_sql(parse_blocks(text), errs)
    return errs


def norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[*_`«»\"']", "", s.lower().replace("ё", "е"))).strip()


def check_test(p, uid, qs, lecture):
    errs, lec, seen, longest = [], norm(lecture), set(), 0
    zu = set(p.units[uid]["zu"])
    for i, q in enumerate(qs, 1):
        miss = [k for k in ("q", "options", "correct", "zu", "evidence", "explanation") if k not in q]
        if miss:
            errs.append(("ERR", f"вопрос {i}: нет полей {miss}"))
            continue
        if len(set(map(norm, q["options"]))) != 4:
            errs.append(("ERR", f"вопрос {i}: варианты повторяются"))
        if q["zu"] not in zu:
            errs.append(("ERR", f"вопрос {i}: zu {q['zu']} не из привязки единицы {sorted(zu)}"))
        if norm(q["evidence"]) not in lec:
            errs.append(("ERR", f"вопрос {i}: цитата evidence не найдена в лекции (вопрос не по тексту)"))
        k = norm(q["q"])
        if k in seen:
            errs.append(("ERR", f"вопрос {i}: дубль"))
        seen.add(k)
        if len(q["options"][q["correct"]]) == max(map(len, q["options"])):
            longest += 1
        if re.search(r"(?i)все вышеперечисленн|ни один из", " ".join(q["options"])):
            errs.append(("WARN", f"вопрос {i}: вариант «все/ни один из перечисленных»"))
    if len(qs) and longest / len(qs) > 0.6:
        errs.append(("WARN", f"верный ответ самый длинный в {longest} из {len(qs)} вопросов (подсказка)"))
    if len(qs) < 8:
        errs.append(("WARN", f"вопросов {len(qs)}"))
    return errs


def check_slides(text):
    errs = []
    sl = [s for s in re.split(r"(?m)^---\s*$", text) if s.strip()]
    if not 8 <= len(sl) <= 30:
        errs.append(("WARN", f"слайдов {len(sl)}"))
    for i, s in enumerate(sl, 1):
        if not re.match(r"\s*# ", s):
            errs.append(("ERR", f"слайд {i}: нет заголовка"))
        if len(re.findall(r"(?m)^- ", s)) > 6:
            errs.append(("WARN", f"слайд {i}: больше 6 пунктов"))
        if "Notes:" not in s:
            errs.append(("WARN", f"слайд {i}: нет Notes"))
    return errs


def shingles(text):
    w = re.findall(r"\w+", re.sub(r"(?s)```.*?```", " ", text).lower())
    return {hash(tuple(w[i:i + 5])) for i in range(len(w) - 4)}


def check_dups(texts):
    """texts: {uid: text}. Повторы абзацев и сильное пересечение между файлами."""
    res = {u: [] for u in texts}
    seen = {}
    for uid, t in texts.items():
        for para in re.split(r"\n\s*\n", t):
            if len(para) < 80 or para.lstrip().startswith((">", "**", "#", "|", "```")):
                continue
            h = hashlib.md5(norm(para).encode()).hexdigest()
            if h in seen and seen[h] != uid:
                res[uid].append(("WARN", f"абзац повторяет файл {seen[h]}: «{para[:50].strip()}…»"))
            seen.setdefault(h, uid)
    sh = {u: shingles(t) for u, t in texts.items()}
    ids = list(texts)
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if not sh[a] or not sh[b]:
                continue
            j = len(sh[a] & sh[b]) / min(len(sh[a]), len(sh[b]))
            if j > SIM_LIMIT:
                res[b].append(("WARN", f"{j:.0%} текста совпадает с {a}"))
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--passport", default=str(DEFAULT_PASSPORT))
    ap.add_argument("--no-sql", action="store_true")
    a = ap.parse_args()
    p = Passport(a.passport)
    ids = a.ids or p.order
    report, texts = {}, {}
    for uid in ids:
        if uid not in p.units:
            sys.exit(f"Нет единицы {uid}")
        f = out_path(uid)
        if f.exists():
            texts[uid] = f.read_text(encoding="utf-8")
            report[uid] = check_doc(p, uid, texts[uid], a.no_sql)
        tf = out_path(uid, "test.json")
        if tf.exists() and f.exists():
            try:
                report[uid + " (тест)"] = check_test(p, uid, json.loads(tf.read_text(encoding="utf-8")), texts[uid])
            except Exception as e:
                report[uid + " (тест)"] = [("ERR", f"JSON не читается: {e}")]
        sf = out_path(uid, "slides.md")
        if sf.exists():
            report[uid + " (слайды)"] = check_slides(sf.read_text(encoding="utf-8"))
    for uid, errs in check_dups(texts).items():
        report[uid] = report.get(uid, []) + errs
    # отчёт
    n_err = sum(1 for v in report.values() for l, _ in v if l == "ERR")
    n_warn = sum(1 for v in report.values() for l, _ in v if l == "WARN")
    L = [f"# Проверки: файлов {len(report)}, ошибок {n_err}, предупреждений {n_warn}\n",
         "| Файл | ERR | WARN |", "|---|---|---|"]
    for k, v in report.items():
        L.append(f"| {k} | {sum(l == 'ERR' for l, _ in v)} | {sum(l == 'WARN' for l, _ in v)} |")
    for k, v in report.items():
        if v:
            L += ["", f"## {k}"] + [f"- {l}: {m}" for l, m in v]
    OUT.mkdir(exist_ok=True)
    (OUT / "checks.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print(L[0])
    for k, v in report.items():
        for l, m in v:
            print(f"  {k}: {l}: {m}")
    print("Отчёт: out/checks.md")
    sys.exit(1 if n_err else 0)


if __name__ == "__main__":
    main()
