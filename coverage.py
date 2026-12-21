#!/usr/bin/env python3
"""Матрица покрытия по паспорту дисциплины.

Запуск:  python coverage.py passport/opbd.yaml [out_dir]
Нужен:   pip install pyyaml
Результат: out/coverage.md (таблицы для ворот 1) и код возврата 1, если есть ошибки.
Наличие файлов материалов ищется как <out_dir>/<id>.md (например out/T3.L1.md).
"""
import sys
from collections import defaultdict
from pathlib import Path

import yaml

TYPE_TO_HOURS = {"lec": "theory", "prac": "practice", "sr": "sr"}


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: coverage.py passport.yaml [out_dir]")
    p = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8"))
    out_dir = Path(sys.argv[2] if len(sys.argv) > 2 else "out")
    errors, warns = [], []

    know = {**p["знать"], **p["уметь"]}
    units = [u for t in p["themes"] for u in t["units"]]

    # 1. Уникальность id и корректность zu
    ids = [u["id"] for u in units]
    for i in set(ids):
        if ids.count(i) > 1:
            errors.append(f"дубль id: {i}")
    allowed = {"id", "type", "h", "title", "title_rp", "zu", "status", "brief"}
    for u in units:
        # лишний ключ = почти всегда запятая в незакавыченном title внутри {...}
        extra = set(u) - allowed
        if extra:
            errors.append(f"{u.get('id')}: лишние ключи {sorted(map(str, extra))} "
                          f"(вероятно, запятая в title без кавычек), title='{u.get('title')}'")
        if not u.get("zu"):
            errors.append(f"{u['id']}: пустой zu")
        for z in u.get("zu", []):
            if z not in know:
                errors.append(f"{u['id']}: неизвестный код {z}")
        if u.get("status") == "adapted" and not u.get("title_rp"):
            errors.append(f"{u['id']}: adapted без title_rp")
        if u["type"] not in TYPE_TO_HOURS:
            errors.append(f"{u['id']}: неизвестный type {u['type']}")

    # 2. Часы: по темам и по видам
    for t in p["themes"]:
        s = sum(u["h"] for u in t["units"])
        if s != t["hours"]:
            errors.append(f"{t['id']}: часы темы {t['hours']} != сумма единиц {s}")
    by_type = defaultdict(int)
    for u in units:
        by_type[TYPE_TO_HOURS[u["type"]]] += u["h"]
    h = p["hours"]
    for k in ("theory", "practice", "sr"):
        if by_type[k] != h[k]:
            errors.append(f"часы {k}: паспорт {h[k]} != сумма {by_type[k]}")
    other = sum(o["h"] for o in p.get("other_hours", []))
    if other != h["consult"] + h["exam"]:
        errors.append(f"консультации+экзамен: {other} != {h['consult'] + h['exam']}")
    total = sum(by_type.values()) + other
    if total != h["total"]:
        errors.append(f"всего часов: {total} != {h['total']}")

    # 3. Покрытие З/У
    cover = defaultdict(list)
    for u in units:
        for z in u.get("zu", []):
            cover[z].append(u)
    for z in know:
        if not cover[z]:
            errors.append(f"{z} не покрыто ни одной единицей")
        elif not any(u["type"] == "lec" for u in cover[z]):
            warns.append(f"{z}: нет лекции")
        # умения должны отрабатываться практикой, знания желательно проверять практикой
        if z.startswith("У") and not any(u["type"] == "prac" for u in cover[z]):
            errors.append(f"{z}: умение без практического занятия")
        if z.startswith("З") and not any(u["type"] == "prac" for u in cover[z]):
            warns.append(f"{z}: нет практического (проверять тестом/вопросом)")

    # 4. Файлы материалов
    def has(uid):
        return "да" if (out_dir / f"{uid}.md").exists() else "-"

    # 5. Отчёт
    L = [f"# Матрица покрытия: {p['code']} {p['name']}", ""]
    L += ["## Ошибки", *([f"- {e}" for e in errors] or ["- нет"]), ""]
    L += ["## Предупреждения", *([f"- {w}" for w in warns] or ["- нет"]), ""]
    L += ["## З/У -> единицы (для ворот 1: проверь привязку zu)", "",
          "| Код | Формулировка | Лекции | Практические | СР |", "|---|---|---|---|---|"]
    for z, txt in know.items():
        c = cover[z]
        col = lambda ty: ", ".join(u["id"] for u in c if u["type"] == ty) or "—"
        L.append(f"| {z} | {txt} | {col('lec')} | {col('prac')} | {col('sr')} |")
    L += ["", "## Единицы -> З/У", "",
          "| id | Вид | Ч | Статус | З/У | Название | Файл |", "|---|---|---|---|---|---|---|"]
    for u in units:
        L.append(f"| {u['id']} | {u['type']} | {u['h']} | {u.get('status', '')} | "
                 f"{', '.join(u.get('zu', []))} | {u['title']} | {has(u['id'])} |")
    L += ["", f"Часы: теория {by_type['theory']}, практ. {by_type['practice']}, "
          f"СР {by_type['sr']}, прочее {other}, всего {total}."]

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "coverage.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"единиц {len(units)}, ошибок {len(errors)}, предупреждений {len(warns)} -> {out_dir / 'coverage.md'}")
    for e in errors:
        print("ОШИБКА:", e)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
