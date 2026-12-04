"""Юнит-тесты чистых функций движка (без сети)."""
from engine import (build_specialities, parse_slots, slot_in_windows, slot_in_range,
                    find_consecutive_pair, find_consecutive_n, shift_target,
                    Slot, Doctor, Specialty)

PURPOSES = {"payload": [
    {"inquiryPurposeCode": 362, "inquiryPurposeId": 97, "title": "Вакцинация, в т.ч. от гриппа",
     "lpuTypeId": [39, 40, 62, 68, 70], "receptionForm": {"code": "personalOrTelemedicine"},
     "groupMedicalSpeciality": [
         {"code": "flu_vaccination", "title": "Вакцинация от гриппа", "specialities": [{"code": "2021", "name": "Вакцинация от гриппа"}]},
         {"code": "theraupetist", "title": "Участковый врач", "specialities": [{"code": "200", "name": "Участковый врач"}]},
     ]},
    {"inquiryPurposeCode": 350, "inquiryPurposeId": 88, "title": "Симптомы простуды",
     "lpuTypeId": [39, 40, 62, 68, 70], "receptionForm": {"code": "personalOrTelemedicine"},
     "groupMedicalSpeciality": [
         {"code": "theraupetist", "title": "Участковый врач", "specialities": [{"code": "200", "name": "Участковый врач"}]},
     ]},
    {"inquiryPurposeCode": 351, "inquiryPurposeId": 89, "title": "Плохое самочувствие или боль",
     "lpuTypeId": [39, 40, 62, 68, 70], "receptionForm": {"code": "personalOrTelemedicine"},
     "groupMedicalSpeciality": [
         {"code": "theraupetist", "title": "Участковый врач", "specialities": [{"code": "200", "name": "Участковый врач"}]},
         {"code": "otorhinolaryngology", "title": "Оториноларинголог", "specialities": [{"code": "603", "name": "Оториноларинголог"}]},
     ]},
]}


def test_specialities():
    specs = build_specialities(PURPOSES)
    by_code = {s.code: s for s in specs}
    assert by_code["200"].purpose_id == 88, "Участковый врач должен брать цель 350 (не вакцинация)"
    assert by_code["603"].purpose_id == 89
    assert by_code["2021"].purpose_id == 97
    print("test_specialities OK")


def test_slots_and_windows():
    payload = {"payload": {"scheduleOfDay": [{"date": "2026-12-08", "scheduleBySlot": [{
        "complexResourceId": 607237138, "cabinetNumber": "208",
        "slot": [
            {"startTime": "2026-12-08T16:36:00+03:00", "endTime": "2026-12-08T16:48:00+03:00"},
            {"startTime": "2026-12-08T16:48:00+03:00", "endTime": "2026-12-08T17:00:00+03:00"},
            {"startTime": "2026-12-08T17:12:00+03:00", "endTime": "2026-12-08T17:24:00+03:00"},
        ]}]}]}}
    slots = parse_slots(payload, "2026-12-08")
    assert len(slots) == 3
    # окно 16:30-17:00 -> только первые два
    in_win = [s for s in slots if slot_in_windows(s, [("16:30", "17:00")])]
    assert len(in_win) == 2, [s.start for s in in_win]
    # окно 17:00-18:00 -> только третий
    in_win2 = [s for s in slots if slot_in_windows(s, [("17:00", "18:00")])]
    assert len(in_win2) == 1
    print("test_slots_and_windows OK")


def test_consecutive():
    d = Doctor(resource_id=1, complex_resource_ids=[123456789], reception_type_id=2063,
               surname="тестова", full_name="Тестова А.Б.", speciality_name="", lpu_name="")
    mk = lambda a, b: (d, Slot(start=a, end=b, complex_resource_id=123456789))
    free = [mk("2026-12-08T16:36:00+03:00", "2026-12-08T16:48:00+03:00"),
            mk("2026-12-08T16:48:00+03:00", "2026-12-08T17:00:00+03:00"),
            mk("2026-12-08T17:12:00+03:00", "2026-12-08T17:24:00+03:00")]
    doc, s1, s2 = find_consecutive_pair(free)
    assert s1.start.endswith("16:36:00+03:00") and s2.start.endswith("16:48:00+03:00")
    # без соседних — None
    free2 = [mk("2026-12-08T16:36:00+03:00", "2026-12-08T16:48:00+03:00"),
             mk("2026-12-08T17:12:00+03:00", "2026-12-08T17:24:00+03:00")]
    assert find_consecutive_pair(free2) is None
    print("test_consecutive OK")


def test_shift_target():
    spec = Specialty(code="200", name="Участковый врач", purpose_code=350, purpose_id=88,
                     lpu_type_ids=[39, 40, 62, 68, 70])
    appts = [
        {"id": 1, "enableShift": True, "toDoctor": {"specialityName": "Врач-педиатр участковый", "doctorFio": "Иванова И.И."}},
    ]
    t = shift_target(appts, spec)
    assert t and t["id"] == 1
    # нет подходящей -> None
    assert shift_target([], spec) is None
    print("test_shift_target OK")


def test_slot_in_range():
    s0412 = Slot(start="2026-12-04T09:00:00+03:00", end="2026-12-04T09:12:00+03:00", complex_resource_id=1)
    s1112 = Slot(start="2026-12-11T09:00:00+03:00", end="2026-12-11T09:12:00+03:00", complex_resource_id=1)
    assert slot_in_range(s0412, "2026-12-04", "2026-12-04") is True
    assert slot_in_range(s1112, "2026-12-04", "2026-12-04") is False
    assert slot_in_range(s1112, "2026-12-04", "2026-12-11") is True
    assert slot_in_range(s0412, "2026-12-05", "2026-12-11") is False
    print("test_slot_in_range OK")


def test_consecutive_n():
    d = Doctor(resource_id=1, complex_resource_ids=[123456789], reception_type_id=2063,
               surname="тестова", full_name="Тестова А.Б.", speciality_name="", lpu_name="")
    mk = lambda a, b: (d, Slot(start=a, end=b, complex_resource_id=123456789))
    free = [mk("2026-12-08T08:00:00+03:00", "2026-12-08T08:12:00+03:00"),
            mk("2026-12-08T08:12:00+03:00", "2026-12-08T08:24:00+03:00"),
            mk("2026-12-08T08:24:00+03:00", "2026-12-08T08:36:00+03:00")]
    doc, slots = find_consecutive_n(free, 3)
    assert doc and len(slots) == 3
    assert find_consecutive_n(free, 4) is None
    print("test_consecutive_n OK")


if __name__ == "__main__":
    test_specialities()
    test_slots_and_windows()
    test_consecutive()
    test_shift_target()
    test_slot_in_range()
    test_consecutive_n()
    print("ALL OK")
