"""Общие функции: загрузка паспорта, пути, срезы паспорта для промптов."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "out"
CACHE = ROOT / "cache"
DEFAULT_PASSPORT = ROOT / "passport" / "opbd.yaml"
TYPE_RU = {"lec": "Лекция", "prac": "Практическое занятие", "sr": "Самостоятельная работа"}


class Passport:
    def __init__(self, path):
        self.d = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        self.units, self.order = {}, []
        for th in self.d["themes"]:
            for u in th["units"]:
                u = dict(u, theme=th["id"], theme_title=th["title"])
                self.units[u["id"]] = u
                self.order.append(u["id"])

    def zu_text(self, code):
        return self.d["знать"].get(code) or self.d["уметь"].get(code) or "?"

    def neighbors(self, uid):
        """Предыдущая и следующая единицы того же вида в той же теме."""
        u = self.units[uid]
        same = [x for x in self.order
                if self.units[x]["theme"] == u["theme"] and self.units[x]["type"] == u["type"]]
        i = same.index(uid)
        prev = self.units[same[i - 1]]["title"] if i > 0 else "—"
        nxt = self.units[same[i + 1]]["title"] if i < len(same) - 1 else "—"
        return prev, nxt


def passport_digest(p):
    """Неизменный блок паспорта для системного сообщения (префикс, кэшируется)."""
    d = p.d
    L = [f"Дисциплина: {d['code']} {d['name']}",
         f"Специальность: {d['specialty']}",
         f"СУБД: {d['tech']['dbms']}",
         f"Приложения: {d['tech']['app_lang']}",
         f"Сквозной проект: {d['tech']['through_project']}",
         "", "Уметь:"]
    L += [f"- {k}: {v}" for k, v in d["уметь"].items()]
    L += ["Знать:"] + [f"- {k}: {v}" for k, v in d["знать"].items()]
    L += ["", "Компетенции (только эти коды):"] + [f"- {k}: {v}" for k, v in d["competences"].items()]
    L += ["", "Структура дисциплины:"]
    for th in d["themes"]:
        L.append(f"{th['id']}. {th['title']}")
        for u in th["units"]:
            L.append(f"  {u['id']} [{TYPE_RU[u['type']]}, {u['h']} ч] {u['title']}")
    return "\n".join(L)


def unit_slice(p, uid):
    """Срез паспорта по одной единице: идёт в конец запроса."""
    u = p.units[uid]
    prev, nxt = p.neighbors(uid)
    zu = "; ".join(f"{c} — {p.zu_text(c)}" for c in u["zu"])
    L = [f"ЕДИНИЦА: {uid} ({TYPE_RU[u['type']]}, {u['h']} ч)",
         f"Название: {u['title']}",
         f"Тема: {u['theme']}. {u['theme_title']}",
         f"Привязка (знать/уметь): {zu}"]
    if u.get("brief"):
        L.append(f"Содержание: {u['brief']}")
    L += [f"Предыдущая единица того же вида (не повторять): {prev}",
          f"Следующая (не забегать вперёд): {nxt}"]
    return "\n".join(L)


def header_block(p, uid):
    """Шапка файла собирается скриптом из паспорта, модель её не пишет."""
    u, d = p.units[uid], p.d
    zu = "; ".join(f"{c} — {p.zu_text(c)}" for c in u["zu"])
    comp = ", ".join(d["competences"].keys())
    return (f"# {uid}. {u['title']}\n\n"
            f"> {d['code']} {d['name']} · тема {u['theme']}. {u['theme_title']} · "
            f"{TYPE_RU[u['type']]}, {u['h']} ч\n\n"
            f"**Знать/уметь:** {zu}\n\n"
            f"**Компетенции:** {comp}\n\n")


def out_path(uid, kind="md"):
    """kind: md | test.json | test.md | slides.md"""
    return OUT / f"{uid}.{kind}"


def load_prompts():
    """prompts.md: разделы вида '@@ имя'."""
    txt = (ROOT / "prompts.md").read_text(encoding="utf-8")
    parts = re.split(r"(?m)^@@ (\w+)\s*$", txt)
    return {parts[i]: parts[i + 1].strip() for i in range(1, len(parts), 2)}
