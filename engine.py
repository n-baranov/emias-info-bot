"""Движок бронирования: специальности, врачи, слоты, план и выполнение записи."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from emias import EmiasClient, EmiasError

log = logging.getLogger("engine")


# ---------- модели ----------
@dataclass
class Specialty:
    code: str
    name: str
    purpose_code: int
    purpose_id: int
    lpu_type_ids: list[int]
    reception_form: str = "personal"


@dataclass
class Doctor:
    resource_id: int
    complex_resource_ids: list[int]
    reception_type_id: int
    surname: str
    full_name: str
    speciality_name: str
    lpu_name: str
    lpu_id: int = 0


@dataclass
class Slot:
    start: str          # ISO "2026-12-03T13:00:00+03:00"
    end: str
    complex_resource_id: int
    cabinet: str = ""


# ---------- парсинг ----------
def build_specialities(purposes_payload: dict) -> list[Specialty]:
    """Собирает плоский список специальностей из getInquiryPurpose.

    Для каждой специальности выбираем самую «общую» цель обращения
    (с наибольшим числом специальностей), чтобы запись шла по корректной цели.
    """
    payload = purposes_payload.get("payload", [])
    # спец.код -> {name, purposes: [{code,id,lpu,form,title}]}
    agg: dict[str, dict] = {}
    for p in payload:
        purpose_code = p.get("inquiryPurposeCode")
        purpose_id = p.get("inquiryPurposeId")
        lpu = p.get("lpuTypeId") or []
        form = (p.get("receptionForm") or {}).get("code", "personalOrTelemedicine")
        form = "personal" if form == "personalOrTelemedicine" else form
        title = p.get("title", "")
        for grp in p.get("groupMedicalSpeciality", []):
            for sp in grp.get("specialities", []):
                code = str(sp.get("code"))
                name = sp.get("name") or grp.get("title", code)
                rec = agg.setdefault(code, {"name": name, "purposes": []})
                rec["purposes"].append({
                    "purpose_code": purpose_code, "purpose_id": purpose_id,
                    "lpu": lpu, "form": form, "title": title,
                })
    # цели, которые не годятся для «обычной» записи
    EXCLUDE = ("вакцин", "справк", "мсэ", "экспертиз", "санатор", "документ", "рецепт")
    out = []
    for code, rec in agg.items():
        cands = rec["purposes"]
        best = next((x for x in cands if not any(e in x["title"].lower() for e in EXCLUDE)), cands[0])
        out.append(Specialty(
            code=code, name=rec["name"],
            purpose_code=best["purpose_code"], purpose_id=best["purpose_id"],
            lpu_type_ids=best["lpu"], reception_form=best["form"],
        ))
    # стабильный порядок по коду
    out.sort(key=lambda s: int(s.code) if s.code.isdigit() else 10**9)
    return out


def parse_doctors(doctors_payload: dict) -> list[Doctor]:
    docs = []
    for lp in doctors_payload.get("payload", {}).get("doctorsInfo", []):
        lpu_name = lp.get("lpuShortName", "")
        lpu_id = lp.get("lpuId", 0)
        for ar in lp.get("availableResources", []):
            md = ar.get("mainDoctor") or {}
            # reception_type_id: primary, иначе первый
            rts = ar.get("receptionType") or []
            rt = next((r for r in rts if r.get("primary") == "1"), rts[0] if rts else {})
            rt_code = rt.get("code")
            complex_ids = [c.get("id") for c in ar.get("complexResource", []) if c.get("id")]
            surname = md.get("lastName") or ""
            full_name = " ".join(x for x in [surname, md.get("firstName", ""), md.get("secondName", "")] if x).strip()
            docs.append(Doctor(
                resource_id=ar.get("id"),
                complex_resource_ids=complex_ids,
                reception_type_id=rt_code,
                surname=surname.lower(),
                full_name=full_name or ar.get("name", ""),
                speciality_name=ar.get("arSpecialityName") or md.get("specialityName", ""),
                lpu_name=lpu_name,
                lpu_id=lpu_id,
            ))
    return docs


def parse_slots(schedule_payload: dict, day: str | None = None) -> list[Slot]:
    slots = []
    for d in schedule_payload.get("payload", {}).get("scheduleOfDay", []):
        if day and d.get("date") != day:
            continue
        for sbs in d.get("scheduleBySlot", []):
            crid = sbs.get("complexResourceId")
            cab = sbs.get("cabinetNumber", "")
            for sl in sbs.get("slot", []):
                slots.append(Slot(start=sl.get("startTime"), end=sl.get("endTime"),
                                  complex_resource_id=crid, cabinet=str(cab)))
    return slots


# ---------- расписание ----------
def hhmm(iso: str) -> str:
    return iso[11:16] if len(iso) >= 16 else iso


def slot_in_windows(slot: Slot, windows: list[tuple[str, str]]) -> bool:
    t = hhmm(slot.start)
    for ws, we in windows:
        if ws <= t < we:
            return True
    return False


def slot_in_range(slot: Slot, date_from: str, date_to: str) -> bool:
    """True, если дата слота (YYYY-MM-DD) в диапазоне [date_from, date_to]."""
    d = slot.start[:10]
    return date_from <= d <= date_to


def get_doctor_slots(client: EmiasClient, child: dict, doctor: Doctor, date_from: str,
                     date_to: str, inquiry_purpose_id=None, appointment_id=None) -> list[Slot]:
    slots: list[Slot] = []
    ids = doctor.complex_resource_ids or [None]
    for crid in ids:
        try:
            payload = client.get_schedule(
                child["oms"], child["birth"], doctor.resource_id, crid,
                date_from, date_to, inquiry_purpose_id, appointment_id,
            )
            slots.extend(parse_slots(payload))
        except EmiasError as e:
            log.warning("schedule %s crid=%s: %s", doctor.resource_id, crid, e)
    return slots


def free_slots_for_doctors(client, child, doctors, date_from, date_to, windows,
                           inquiry_purpose_id, appointment_id=None) -> list[tuple[Doctor, Slot]]:
    """Возвращает [(doctor, slot)] свободных слотов в окнах (по диапазону дат), отсортированных по времени.

    API расписания может вернуть слоты за пределами запрошенного периода —
    поэтому дополнительно фильтруем по дате (date_from <= date <= date_to).
    """
    found = []
    for doc in doctors:
        for slot in get_doctor_slots(client, child, doc, date_from, date_to,
                                     inquiry_purpose_id, appointment_id):
            if not slot_in_range(slot, date_from, date_to):
                continue
            if slot_in_windows(slot, windows):
                found.append((doc, slot))
    found.sort(key=lambda x: x[1].start)
    return found


def find_consecutive_n(pairs: list[tuple[Doctor, Slot]], n: int):
    """Ищет n соседних слотов подряд у одного врача. Возвращает (doc, [slot...]) или None."""
    if n < 2:
        return None
    by_doc: dict[int, list[Slot]] = {}
    for doc, slot in pairs:
        by_doc.setdefault(doc.resource_id, []).append(slot)
    for rid, slots in by_doc.items():
        slots.sort(key=lambda s: s.start)
        for i in range(len(slots) - n + 1):
            if all(slots[i + j].end == slots[i + j + 1].start for j in range(n - 1)):
                doc = next(d for d, _ in pairs if d.resource_id == rid)
                return doc, slots[i:i + n]
    return None


def find_consecutive_pair(pairs: list[tuple[Doctor, Slot]]) -> Optional[tuple[Doctor, Slot, Slot]]:
    """Ищет два соседних слота (slot2.start == slot1.end) у одного врача."""
    res = find_consecutive_n(pairs, 2)
    if not res:
        return None
    doc, slots = res
    return doc, slots[0], slots[1]


# псевдонимы: bookable-специальность -> ключевые слова в reception-специальности
SPECIALITY_ALIASES = {
    "200": ["педиатр"],                 # Участковый врач
    "603": ["оториноларинголог", "отоларинголог", "лор"],
    "6": ["офтальмолог"],
    "715": ["хирург"],
    "2021": ["вакцин"],
    "2002": ["здоров"],
}


def shift_target(appts: list[dict], specialty: Specialty) -> dict | None:
    """Находит активную запись, которую следует перенести (для shiftAppointment)."""
    active = [a for a in appts if a.get("enableShift")]
    if not active:
        active = list(appts)
    if not active:
        return None
    aliases = SPECIALITY_ALIASES.get(specialty.code, [specialty.name.lower()])
    for a in active:
        nm = ((a.get("toDoctor") or {}).get("specialityName") or "").lower()
        if any(al in nm for al in aliases):
            return a
    return active[0]


# ---------- существующие записи ----------
def list_existing(client: EmiasClient, child: dict) -> list[dict]:
    data = client.list_appointments(child["oms"], child["birth"])
    return data.get("payload", {}).get("appointment", []) if data else []


def detect_conflict(client: EmiasClient, child: dict, specialty: Specialty) -> bool:
    """True, если у ребёнка уже есть запись к этой специальности (нужен перенос)."""
    try:
        client.get_doctors(
            child["oms"], child["birth"],
            speciality_id=specialty.code, lpu_type_ids=specialty.lpu_type_ids,
            inquiry_purpose_id=specialty.purpose_id, reception_form=specialty.reception_form,
        )
        return False
    except EmiasError as e:
        if e.is_same_speciality:
            return True
        raise


def resolve_doctors(client: EmiasClient, children: list[dict], specialty: Specialty,
                    surname_filter: list[str] | None = None) -> tuple[list[Doctor], dict[str, bool]]:
    """Возвращает (список врачей, {child_key: конфликт_той_же_специальности}).

    Список врачей берём по первому ребёнку; если у него конфликт — по его
    существующей записи (режим переноса).
    """
    conflicts: dict[str, bool] = {}
    doctors: list[Doctor] = []
    # 1) конфликты + попытка получить врачей по специальности
    for i, child in enumerate(children):
        try:
            payload = client.get_doctors(
                child["oms"], child["birth"],
                speciality_id=specialty.code, lpu_type_ids=specialty.lpu_type_ids,
                inquiry_purpose_id=specialty.purpose_id, reception_form=specialty.reception_form,
            )
            conflicts[child["key"]] = False
            if not doctors:
                doctors = parse_doctors(payload)
        except EmiasError as e:
            if e.is_same_speciality:
                conflicts[child["key"]] = True
            else:
                raise
    # 2) если врачей нет (все/первый конфликтуют) — берём по записи первого ребёнка
    if not doctors:
        first = children[0]
        appts = list_existing(client, first)
        if not appts:
            return [], conflicts
        payload = client.get_doctors(
            first["oms"], first["birth"], appointment_id=appts[0]["id"],
            reception_form=specialty.reception_form,
        )
        doctors = parse_doctors(payload)
    # 3) фильтр по фамилиям
    if surname_filter:
        want = {s.strip().lower() for s in surname_filter}
        doctors = [d for d in doctors if d.surname in want]
    # убираем дубли по resource_id
    seen = set()
    uniq = []
    for d in doctors:
        if d.resource_id not in seen:
            seen.add(d.resource_id)
            uniq.append(d)
    return uniq, conflicts


# ---------- выполнение ----------
KIND_LABEL = {"create": "Запись", "shift": "Перенос записи"}


def execute_action(client: EmiasClient, child: dict, specialty: Specialty,
                   doctor: Doctor, slot: Slot, kind: str,
                   appointment_id: int | None = None, dry_run: bool = False):
    """kind: 'create' или 'shift'. Возвращает описание результата."""
    label = KIND_LABEL.get(kind, kind)
    if dry_run:
        msg = f"[DRY-RUN] {label} {child['name']} -> {doctor.full_name} {slot.start} ({slot.cabinet})"
        log.info("dry_run: %s", msg)
        return msg
    log.info("execute %s: %s -> %s %s (appt=%s, crid=%s, rt=%s)",
             kind, child["name"], doctor.full_name, slot.start, appointment_id,
             slot.complex_resource_id, doctor.reception_type_id)
    if kind == "create":
        client.create_appointment(
            child["oms"], child["birth"], doctor.resource_id, slot.complex_resource_id,
            slot.start, slot.end, doctor.reception_type_id,
            specialty.purpose_code, specialty.purpose_id,
        )
    elif kind == "shift":
        client.shift_appointment(
            child["oms"], child["birth"], doctor.resource_id, slot.complex_resource_id,
            slot.start, slot.end, appointment_id, doctor.reception_type_id,
        )
    else:
        raise ValueError(f"unknown kind {kind}")
    log.info("execute OK: %s %s -> %s", kind, child["name"], slot.start)
    return f"{label} {child['name']} -> {doctor.full_name} {slot.start}"


def fmt_slot(slot: Slot) -> str:
    return f"{hhmm(slot.start)}–{hhmm(slot.end)}" + (f" (каб.{slot.cabinet})" if slot.cabinet else "")
