"""Клиент ЕМИАС: HTTP-запросы к api-eip + хранение/обновление токенов SUDIR."""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import requests

log = logging.getLogger("emias")

API_BASE = "https://emias.info/api-eip"
WEB_BASE = "https://emias.info"
SUDIR_REDIRECT_URL = "https://emias.info/sudir-web"

# Коды ошибок, которые считаем "уже записан к этой специальности"
SAME_SPECIALITY_CODES = {"SA_SAME_SPECIALITY_IS_NOT_AVAILABLE"}


class EmiasError(Exception):
    def __init__(self, code, description, status=None):
        self.code = code
        self.description = description
        self.status = status
        super().__init__(f"[{code}] {description}")

    @property
    def is_same_speciality(self):
        return self.code in SAME_SPECIALITY_CODES


class TokenStore:
    """Файловое хранилище токенов (chmod 600)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> dict:
        with self._lock:
            if self.path.exists():
                try:
                    return json.loads(self.path.read_text(encoding="utf-8"))
                except Exception:
                    return {}
            return {}

    def save(self, tokens: dict):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(tokens, ensure_ascii=False), encoding="utf-8")
            try:
                self.path.chmod(0o600)
            except Exception:
                pass


class EmiasClient:
    def __init__(self, token_path: str | Path, proxy: str | None = None):
        self.store = TokenStore(token_path)
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/158.0.0.0 Safari/537.36"),
        })
        if proxy:
            self._session.proxies.update({"http": proxy, "https": proxy})
        self._lock = threading.Lock()
        self._tokens = self.store.load()
        self.token_dead = False  # True, когда refresh-токен больше не работает
        self.network_down = False  # True, когда сеть/туннель до ЕМИАС недоступны

    # ---- токены ----
    @property
    def access_token(self):
        return self._tokens.get("access_token")

    @property
    def refresh_token(self):
        return self._tokens.get("refresh_token")

    def has_tokens(self) -> bool:
        return bool(self.access_token and self.refresh_token)

    def clear_tokens(self):
        self._tokens = {}
        self.store.save({})

    def exchange_code(self, code: str) -> dict:
        """Обменять SUDIR authorization code на токены."""
        r = self._session.post(
            f"{WEB_BASE}/web-api/getTokens/",
            json={"code": code, "redirectUrl": SUDIR_REDIRECT_URL},
            timeout=30,
        )
        data = self._json_or_raise(r, "LOGIN_FAILED")
        self._tokens = {
            "access_token": data.get("access_token"),
            "refresh_token": data.get("refresh_token"),
            "id_token": data.get("id_token"),
        }
        self.store.save(self._tokens)
        self.token_dead = False
        return self._tokens

    def set_tokens(self, tokens: dict):
        """Сохранить готовые токены (получены из браузера после входа)."""
        self._tokens = {
            "access_token": tokens.get("access_token"),
            "refresh_token": tokens.get("refresh_token"),
            "id_token": tokens.get("id_token"),
        }
        self.store.save(self._tokens)
        self.token_dead = False

    def refresh(self) -> dict:
        rt = self.refresh_token
        if not rt:
            self.token_dead = True
            raise EmiasError("NO_REFRESH", "нет refresh_token")
        try:
            r = self._session.post(
                f"{WEB_BASE}/web-api/refreshTokens/",
                json={"refreshToken": rt},
                timeout=30,
            )
        except requests.RequestException:
            raise  # сеть — токен не помечаем мёртвым
        data = self._json_or_raise(r, "REFRESH_FAILED")
        if not data.get("access_token"):
            self.token_dead = True
            raise EmiasError("REFRESH_FAILED", "пустой access_token в ответе refresh")
        self._tokens["access_token"] = data["access_token"]
        if data.get("refresh_token"):
            self._tokens["refresh_token"] = data["refresh_token"]
        self.store.save(self._tokens)
        self.token_dead = False
        return self._tokens

    # ---- HTTP ----
    def _headers(self):
        return {
            "EI-Token": self.access_token or "",
            "X-App": "portal",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _json_or_raise(r: requests.Response, fallback_code: str) -> dict:
        try:
            return r.json()
        except ValueError:
            return {"error": {"code": fallback_code, "description": r.text[:300]}}

    # Коды ошибок, которые считаем транзиентными (бэкенд ЕМИАС периодически падает)
    TRANSIENT_CODES = {"SA_SERVER_ERROR", "LK_SERVER_ERROR", "SERVER_ERROR",
                       "SA_APPOINTMENT_ERROR"}

    def _request(self, method: str, path: str, json_body=None, params=None, retries: int = 4):
        url = API_BASE + path
        last_exc = None
        for attempt in range(retries):
            try:
                with self._lock:
                    r = self._session.request(
                        method, url, headers=self._headers(),
                        json=json_body, params=params, timeout=30,
                    )
                if r.status_code == 401 and self.refresh_token:
                    # токен протух — обновляем один раз и повторяем
                    self.refresh()
                    with self._lock:
                        r = self._session.request(
                            method, url, headers=self._headers(),
                            json=json_body, params=params, timeout=30,
                        )
                result = self._handle(r)
                self.network_down = False
                return result
            except requests.RequestException as e:
                last_exc = e
                log.warning("сетевая ошибка %s (попытка %d): %s", path, attempt + 1, e)
                time.sleep(1.5 * (attempt + 1))
            except EmiasError as e:
                if (e.status is not None and e.status >= 500) or e.code in self.TRANSIENT_CODES:
                    last_exc = e
                    log.warning("транзиентная ошибка %s (%s), попытка %d", e.code, path, attempt + 1)
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
        if isinstance(last_exc, EmiasError):
            raise last_exc
        self.network_down = True
        raise EmiasError("NETWORK", str(last_exc))

    def _handle(self, r: requests.Response):
        data = self._json_or_raise(r, "HTTP_ERROR")
        if 200 <= r.status_code < 300:
            if r.status_code == 204:
                return None
            return data
        err = data.get("error", {}) if isinstance(data, dict) else {}
        code = err.get("code", "HTTP_ERROR")
        desc = err.get("description", r.text[:300])
        if code == "SUDIR_TOKEN_EXPIRED":
            self.token_dead = True
        raise EmiasError(code, desc, r.status_code)

    # ---- API ----
    def get_policies(self) -> list[dict]:
        """Список полисов ОМС (все пациенты: взрослые + дети)."""
        data = self._request("GET", "/v2/policy/list")
        return data.get("payload", {}).get("policies", []) if data else []

    def get_purposes(self, oms: str, birth: str):
        """Список целей обращения и специальностей."""
        return self._request(
            "GET", "/v7/inquiryPurpose/getInquiryPurpose",
            params={"omsNumber": oms, "birthDate": birth, "isMainPage": "false",
                    "lpuTypeId": "40", "isReferral": "false"},
        )

    def get_doctors(self, oms: str, birth: str, speciality_id=None, appointment_id=None,
                    lpu_type_ids=None, inquiry_purpose_id=None, reception_form="personal"):
        """Список врачей. Либо speciality_id (новая запись), либо appointment_id (перенос)."""
        body = {"omsNumber": oms, "birthDate": birth, "purposeReceptionForm": reception_form}
        if appointment_id is not None:
            body["appointmentId"] = int(appointment_id)
        else:
            body["specialityId"] = [str(speciality_id)]
            if lpu_type_ids:
                body["lpuTypeId"] = list(lpu_type_ids)
            if inquiry_purpose_id is not None:
                body["inquiryPurposeId"] = int(inquiry_purpose_id)
        return self._request("POST", "/v5/saOrchestrator/getDoctorsInfo", json_body=body)

    def get_schedule(self, oms: str, birth: str, available_resource_id, complex_resource_id,
                     date_from: str, date_to: str, inquiry_purpose_id=None, appointment_id=None):
        body = {
            "omsNumber": oms, "birthDate": birth,
            "availableResourceId": int(available_resource_id),
            "complexResourceId": int(complex_resource_id),
            "period": {"dateFrom": date_from, "dateTo": date_to},
        }
        if appointment_id is not None:
            body["appointmentId"] = int(appointment_id)
        elif inquiry_purpose_id is not None:
            body["inquiryPurposeId"] = int(inquiry_purpose_id)
        return self._request("POST", "/v4/saOrchestrator/getAvailableResourceScheduleInfo", json_body=body)

    def list_appointments(self, oms: str, birth: str):
        body = {"omsNumber": oms, "birthDate": birth}
        return self._request("POST", "/v10/saOrchestrator/getAppointmentReceptionsByPatient", json_body=body)

    def create_appointment(self, oms, birth, available_resource_id, complex_resource_id,
                           start_time, end_time, reception_type_id, inquiry_purpose_code, inquiry_purpose_id):
        body = {
            "omsNumber": oms, "birthDate": birth,
            "availableResourceId": int(available_resource_id),
            "complexResourceId": int(complex_resource_id),
            "startTime": start_time, "endTime": end_time,
            "receptionTypeId": reception_type_id,
            "inquiryPurposeCode": inquiry_purpose_code,
            "inquiryPurposeId": int(inquiry_purpose_id),
        }
        return self._request("POST", "/v4/saOrchestrator/createAppointment", json_body=body)

    def shift_appointment(self, oms, birth, available_resource_id, complex_resource_id,
                          start_time, end_time, appointment_id, reception_type_id):
        body = {
            "omsNumber": oms, "birthDate": birth,
            "availableResourceId": int(available_resource_id),
            "complexResourceId": int(complex_resource_id),
            "startTime": start_time, "endTime": end_time,
            "appointmentId": int(appointment_id),
            "receptionTypeId": reception_type_id,
        }
        return self._request("POST", "/v4/saOrchestrator/shiftAppointment", json_body=body)

    def cancel_appointment(self, oms, birth, appointment_id):
        body = {"omsNumber": oms, "birthDate": birth, "appointmentId": int(appointment_id)}
        return self._request("POST", "/v5/saOrchestrator/cancelAppointment", json_body=body)
