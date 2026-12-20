"""Directed task links. Keep the saved rule untouched until explicit save."""
from __future__ import annotations

MODES = {"preferred": "Желательная связь", "required": "Обязательная связь"}


def current(tasks):
    for item in tasks:
        if item.get("requires_any"):
            return item["name"], tuple(item["requires_any"]), item.get("dependency_mode")
    return ()


def describe(name, rule):
    if not rule or (name != rule[0] and name not in rule[1]):
        return "Основная задача."
    duty, anchors, mode = rule
    role = ("Зависит от любой из задач «" + "», «".join(anchors) + "»."
            if len(anchors) > 1 else f"Зависит от задачи «{anchors[0]}».")
    if name != duty:
        role = f"Основная задача. От неё зависит «{duty}»."
    return role + "\n" + MODES.get(mode, "Прежнее правило смены") + "."


def start(name, tasks):
    rule = current(tasks)
    as_duty = bool(rule and name == rule[0])
    selected = list(rule[1]) if as_duty else [rule[0]] if rule and name in rule[1] else []
    return {"name": name, "before": rule, "as_duty": as_duty, "selected": selected,
            "mode": rule[2] if rule else "preferred", "page": 0}


def proposal(state):
    name, selected = state["name"], state["selected"]
    if not selected:
        return None
    if state["as_duty"]:
        return name, selected
    previous = state["before"]
    anchors = list(previous[1]) if previous and previous[0] == selected[0] else []
    if name not in anchors:
        anchors.append(name)
    return selected[0], anchors


def apply(state, action, arg, tasks):
    if state["before"] != current(tasks):
        raise ValueError("Связь уже изменена. Откройте задачу заново.")
    if action == "dpage":
        state["page"] = int(arg)
    elif action == "dmode":
        if arg not in MODES:
            raise ValueError("Выберите правило связи.")
        state["mode"] = arg
    elif action == "dflip":
        state["as_duty"] = not state["as_duty"]
        if state["mode"] is None:
            state["mode"] = "preferred"
        if len(state["selected"]) > 1:
            state["selected"] = []
        state["page"] = 0
    elif action == "danchor":
        other = next((t["name"] for t in tasks if str(t["position"]) == arg and t["enabled"]), None)
        if not other or other == state["name"]:
            raise ValueError("Выберите другую задачу из списка.")
        if other in state["selected"]:
            state["selected"].remove(other)
        elif state["as_duty"]:
            state["selected"].append(other)
        else:
            state["selected"] = [other]


def save(registry, actor_id, service_id, state, clear):
    previous = state["before"]
    name = state["name"]
    involved = previous and (name == previous[0] or name in previous[1])
    if previous and not involved and (clear or not proposal(state) or proposal(state)[0] != previous[0]):
        raise ValueError(f"В служении уже есть зависимая задача «{previous[0]}». Откройте её настройки.")
    if clear:
        if not involved:
            raise ValueError("Связь уже удалена.")
        duty = previous[0]
        anchors = [] if name == duty else [item for item in previous[1] if item != name]
    else:
        proposed = proposal(state)
        if not proposed:
            raise ValueError("Сначала выберите задачу.")
        duty, anchors = proposed
    if previous and previous[0] != duty and len(previous[1]) > 1:
        raise ValueError("Связь включает несколько основных задач. Сначала настройте их в зависимой задаче.")
    registry.set_task_dependency(
        actor_id, service_id, duty, anchors,
        mode=previous[2] if clear else state["mode"],
        replace_duty=previous[0] if previous and previous[0] != duty else None,
        expected_dependency=previous,
    )
