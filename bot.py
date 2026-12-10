"""Telegram-бот: whitelist, /start /stop, диалог выбора и запуск записи."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import re
import socket
import subprocess
import threading
from dataclasses import asdict
from datetime import datetime, timedelta

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

from emias import EmiasClient, EmiasError
from engine import (
    Specialty, Doctor, Slot,
    build_specialities, resolve_doctors, free_slots_for_doctors,
    find_consecutive_n, list_existing, shift_target, execute_action, fmt_slot,
)
from auth import sudir_login

log = logging.getLogger("bot")

# кнопки меню
BTN_ANY_DOCTOR = "Любой врач"


class LoginManager:
    def __init__(self, client: EmiasClient, config):
        self.client = client
        self.config = config
        self._sms = queue.Queue()
        self._challenge = queue.Queue()
        self.events = queue.Queue()  # уведомления для Telegram (ok/err/challenge)
        self.thread = None
        self.active = False
        self.challenge_active = False
        self.last_error = None
        self.phone = None
        self.password = None

    def start(self, phone=None, password=None):
        if self.active or self.client.has_tokens():
            return
        self.phone = phone or self.config.get("mosru_login")
        self.password = password if password is not None else self.config.get("mosru_password")
        self.active = True
        self.last_error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            res = sudir_login(
                self.phone, self.password,
                sms_provider=lambda: self._sms.get(),
                proxy=self.config.get("proxy"),
                dump_path="/tmp/emias_login_dump.html",
                challenge_provider=self._challenge_provider,
            )
            if res.get("tokens"):
                self.client.set_tokens(res["tokens"])
            else:
                self.client.exchange_code(res["code"])
            self.events.put("✅ Вход в ЕМИАС выполнен. Нажмите /start, чтобы записаться.")
            log.info("логин в ЕМИАС выполнен")
        except Exception as e:
            self.last_error = e
            self.events.put(f"⚠️ Вход не удался: {e}\nПопробуйте /login ещё раз.")
            log.exception("логин не удался")
        finally:
            self.active = False

    def provide_sms(self, code: str):
        self._sms.put(code)

    def provide_challenge(self, resp: str):
        self._challenge.put(resp)

    def _challenge_provider(self, text: str, links: list[str]) -> str:
        """Сообщает пользователю о проверке mos.ru и ждёт его ответа (код/ссылка)."""
        self.challenge_active = True
        msg = "⚠️ mos.ru требует подтверждение входа.\n\n" + (text[:500] or "(текст недоступен)")
        if links:
            msg += "\n\nСсылки:\n" + "\n".join(links[:6])
        msg += "\n\nОтветьте: SMS-код (4–6 цифр), ссылку для перехода или «отмена»."
        self.events.put(msg)
        try:
            resp = self._challenge.get(timeout=600)  # до 10 минут
        except queue.Empty:
            resp = ""
        self.challenge_active = False
        return resp or ""


class EmiasBot:
    def __init__(self, client: EmiasClient, config):
        self.client = client
        self.config = config
        self.login = LoginManager(client, config)
        self.states: dict[int, dict] = {}        # chat_id -> диалоговое состояние
        self.missions: dict[int, list] = {}      # chat_id -> список активных задач
        self.login_dialog: dict[int, dict] = {}  # chat_id -> шаг входа (phone/password)
        self._next_mid = 1                       # счётчик id задач
        self._token_dead_notified = False        # чтобы не спамить о мёртвом токене
        self._network_down_count = 0             # подряд неудачных попыток из-за сети
        self.missions_file = "missions.json"     # персистентность активных задач
        self._load_state()

    # ---------- whitelist ----------
    def allowed(self, update: Update) -> bool:
        uid = update.effective_user.id if update.effective_user else None
        return uid in self.config.whitelist

    # ---------- хелперы ----------
    def _policy_to_patient(self, policy: dict) -> dict:
        """Превращает полис из /v2/policy/list в пациента движка."""
        return {
            "key": policy["omsNumber"],
            "oms": policy["omsNumber"],
            "birth": policy.get("birthDate", ""),
            "name": policy.get("policyName") or policy["omsNumber"],
            "permission": policy.get("permissionType", "CHILD"),
        }

    def patient_buttons(self, policies: list[dict], selected: list[dict]):
        """Кнопки выбора пациентов: взрослые отдельно, дети — можно несколько."""
        sel_keys = {p["key"] for p in selected}
        adults = [p for p in policies if p.get("permissionType") == "PERSONAL"]
        children = [p for p in policies if p.get("permissionType") != "PERSONAL"]
        rows = []
        for p in adults:
            name = p.get("policyName") or p["omsNumber"]
            mark = "✅ " if p["omsNumber"] in sel_keys else ""
            rows.append([InlineKeyboardButton(f"{mark}👤 {name}", callback_data=f"patient:{p['omsNumber']}")])
        for i in range(0, len(children), 2):
            row = []
            for p in children[i:i + 2]:
                name = p.get("policyName") or p["omsNumber"]
                mark = "✅ " if p["omsNumber"] in sel_keys else ""
                row.append(InlineKeyboardButton(f"{mark}👶 {name}", callback_data=f"patient:{p['omsNumber']}"))
            rows.append(row)
        rows.append([InlineKeyboardButton("✅ Выбрать этих", callback_data="patient:done")])
        return InlineKeyboardMarkup(rows)

    def specialty_buttons(self, specs: list[Specialty]):
        rows = []
        for i in range(0, len(specs), 2):
            row = [InlineKeyboardButton(s.name, callback_data=f"spec:{s.code}") for s in specs[i:i+2]]
            rows.append(row)
        rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="back:patient")])
        return InlineKeyboardMarkup(rows)

    def doctor_buttons(self, doctors: list[Doctor], selected: set[str] | None = None):
        selected = selected or set()
        surnames = sorted({d.full_name for d in doctors if d.full_name})
        rows = []
        for i in range(0, len(surnames), 2):
            row = []
            for n in surnames[i:i+2]:
                label = ("✅ " if n.split()[0].lower() in selected else "") + n
                row.append(InlineKeyboardButton(label, callback_data=f"doc:{n}"))
            rows.append(row)
        rows.append([InlineKeyboardButton(BTN_ANY_DOCTOR, callback_data="doc:any"),
                     InlineKeyboardButton("✅ Выбрать этих", callback_data="doc:done")])
        rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="back:specialty")])
        return InlineKeyboardMarkup(rows)

    def back_button(self, target: str):
        return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data=f"back:{target}")]])

    async def send(self, update: Update, text: str, keyboard=None):
        if update.callback_query:
            await update.callback_query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        else:
            await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    # ---------- команды ----------
    async def cmd_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self.allowed(update):
            return
        cid = update.effective_chat.id
        if not self.client.has_tokens():
            self.client.clear_tokens()
            self.login_dialog[cid] = {"step": "phone"}
            default = self.config.get("mosru_login") or "—"
            await update.effective_message.reply_text(
                f"🔐 Для работы нужен вход в mos.ru.\n"
                f"Введите номер телефона (или «-», чтобы использовать {default}):"
            )
            return
        try:
            policies = self.client.get_policies()
        except EmiasError as e:
            await update.effective_message.reply_text(f"⚠️ Ошибка загрузки полисов: {e}")
            return
        if not policies:
            await update.effective_message.reply_text("Нет доступных полисов ОМС.")
            return
        st = {"step": "patient", "mission": {"policies": policies, "patients": []}}
        self.states[cid] = st
        await update.effective_message.reply_text(
            "👥 Кого записать? Взрослый — только один и отдельно; дети — можно несколько:",
            reply_markup=self.patient_buttons(policies, [])
        )

    async def cmd_stop(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self.allowed(update):
            return
        cid = update.effective_chat.id
        self.states.pop(cid, None)
        self.missions.pop(cid, None)
        self._save_state()
        await update.effective_message.reply_text("⏹ Остановлено. Все текущие задачи отменены.")

    def _token_status(self) -> str:
        """Реальная проверка токена (не просто наличие строки)."""
        if not self.client.has_tokens():
            return "нет (нужен вход)"
        try:
            self.client.get_policies()
            return "✅ валиден"
        except EmiasError as e:
            if e.code == "NETWORK":
                return "⚠️ сеть/туннель — не проверить"
            return f"⚠️ протух/невалиден ({e.code}) — нужен /login"

    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self.allowed(update):
            return
        cid = update.effective_chat.id
        self._ensure_xvfb()
        self._ensure_tunnel()
        lines = []
        lines.append("Токен ЕМИАС: " + self._token_status())
        lines.append(f"Интервал проверки слотов: {self.config.poll_interval_sec} с")
        missions = self.missions.get(cid, [])
        if missions:
            lines.append(f"Активных задач: {len(missions)}")
            for m in missions:
                names = ", ".join(p["name"] for p in m["patients"])
                dr = m["day_from"][8:10] + "." + m["day_from"][5:7]
                if m["day_to"] != m["day_from"]:
                    dr += "–" + m["day_to"][8:10] + "." + m["day_to"][5:7]
                wins = ", ".join(f"{a}-{b}" for a, b in m["windows"])
                booked = ", ".join(m["patient_map"][k]["name"] for k in m["booked"]) or "никто"
                lines.append(f"  #{m['id']} {names}: {dr} {wins} | записано: {booked}"
                             f" | подтверждение: {'да' if m.get('pending_plan') else 'нет'}")
        else:
            lines.append("Активных задач поиска нет")
        st = self.states.get(cid, {}).get("step")
        if st:
            lines.append(f"Шаг диалога: {st}")
        await update.effective_message.reply_text("\n".join(lines))

    async def cmd_login(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self.allowed(update):
            return
        cid = update.effective_chat.id
        # Не сбрасываем токены, пока сессия валидна.
        if self.client.has_tokens():
            self._ensure_xvfb()
            self._ensure_tunnel()
            try:
                self.client.get_policies()
            except EmiasError as e:
                if e.code == "NETWORK":
                    await update.effective_message.reply_text(
                        "⚠️ Не удалось проверить сессию (сеть/туннель). Токены не сброшены — повторите позже."
                    )
                    return
                log.warning("login: сессия невалидна (%s) — входим заново", e.code)
            else:
                await update.effective_message.reply_text(
                    "✅ Уже выполнен вход в ЕМИАС — сессия валидна. Используйте /start."
                )
                return
        # токенов нет или они невалидны — полный вход
        self.client.clear_tokens()
        self.login_dialog[cid] = {"step": "phone"}
        default = self.config.get("mosru_login") or "—"
        await update.effective_message.reply_text(
            f"🔐 Введите номер телефона mos.ru (или «-», чтобы использовать {default}):"
        )

    # ---------- callback (кнопки) ----------
    async def on_callback(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self.allowed(update):
            return
        q = update.callback_query
        await q.answer()
        data = q.data
        log.info("callback user=%s data=%r", update.effective_user.id, data)
        cid = update.effective_chat.id
        if data.startswith("poll:"):
            _, mid, val = data.split(":", 2)
            await self._on_poll_confirm(update, ctx, mid, val)
            return
        st = self.states.get(cid)
        if not st:
            await q.edit_message_text("Нажмите /start")
            return

        if data.startswith("patient:"):
            await self._on_patient(update, st, data.split(":", 1)[1])
        elif data.startswith("spec:"):
            await self._on_specialty(update, st, data.split(":", 1)[1])
        elif data.startswith("doc:"):
            await self._on_doctor(update, st, data.split(":", 1)[1])
        elif data.startswith("back:"):
            await self._on_back(update, st, data.split(":", 1)[1])

    async def _on_back(self, update, st, target):
        m = st["mission"]
        if target == "patient":
            st["step"] = "patient"
            await self.send(update, "👥 Кого записать? Взрослый — только один и отдельно; дети — можно несколько:",
                            keyboard=self.patient_buttons(m.get("policies", []), m.get("patients", [])))
        elif target == "specialty":
            st["step"] = "specialty"
            await self.send(update, "🩺 Выберите специальность:",
                            keyboard=self.specialty_buttons(m.get("specs", [])))
        elif target == "doctor":
            st["step"] = "doctor"
            await self.send(update, "👨‍⚕️ Выберите одного или нескольких врачей (повторный тап снимает выбор):",
                            keyboard=self.doctor_buttons(m.get("doctors", []), set(m.get("surnames", []))))
        elif target == "day":
            st["step"] = "day"
            await self.send(update, "📅 Укажите день (ДД.ММ.ГГГГ) или диапазон (ДД.ММ.ГГГГ-ДД.ММ.ГГГГ):",
                            keyboard=self.back_button("doctor"))

    async def _on_patient(self, update, st, val):
        policies = st["mission"].get("policies", [])
        patients = st["mission"].get("patients", [])
        if val == "done":
            if not patients:
                await self.send(update, "Сначала выберите пациента.")
                return
            first = patients[0]
            try:
                purposes = self.client.get_purposes(first["oms"], first["birth"])
                specs = build_specialities(purposes)
            except EmiasError as e:
                await self.send(update, f"⚠️ Ошибка загрузки специальностей: {e}")
                self.states.pop(update.effective_chat.id, None)
                return
            st["mission"]["patients"] = patients
            st["mission"]["specs"] = specs
            st["step"] = "specialty"
            await self.send(update, "🩺 Выберите специальность:", keyboard=self.specialty_buttons(specs))
            return

        policy = next((p for p in policies if p["omsNumber"] == val), None)
        if not policy:
            return
        patient = self._policy_to_patient(policy)
        if patient["permission"] == "PERSONAL":
            # взрослый — только один и отдельно
            patients = [patient]
        else:
            # ребёнок: убираем взрослых, переключаем этого ребёнка
            patients = [p for p in patients if p["permission"] != "PERSONAL"]
            if patient["key"] in [p["key"] for p in patients]:
                patients = [p for p in patients if p["key"] != patient["key"]]
            else:
                patients.append(patient)
        st["mission"]["patients"] = patients
        await self.send(update,
                        "👥 Кого записать? Взрослый — только один и отдельно; дети — можно несколько:",
                        keyboard=self.patient_buttons(policies, patients))

    async def _on_specialty(self, update, st, code):
        specs = st["mission"]["specs"]
        spec = next((s for s in specs if s.code == code), None)
        if not spec:
            return
        st["mission"]["specialty"] = spec
        # врачи
        patients = st["mission"]["patients"]
        try:
            doctors, conflicts = resolve_doctors(self.client, patients, spec)
        except EmiasError as e:
            await self.send(update, f"⚠️ Ошибка загрузки врачей: {e}")
            return
        st["mission"]["doctors"] = doctors
        st["mission"]["conflicts"] = conflicts
        if not doctors:
            await self.send(update, "😔 По этой специальности нет доступных врачей.")
            return
        st["step"] = "doctor"
        await self.send(update, "👨‍⚕️ Выберите врача (можно несколько фамилий на следующих шагах):",
                        keyboard=self.doctor_buttons(doctors))

    async def _on_doctor(self, update, st, val):
        surnames = st["mission"].get("surnames", [])
        if val == "any":
            st["mission"]["surnames"] = []
            st["step"] = "day"
            await self.send(update, "📅 Укажите день (ДД.ММ.ГГГГ) или диапазон (ДД.ММ.ГГГГ-ДД.ММ.ГГГГ):",
                            keyboard=self.back_button("doctor"))
            return
        if val == "done":
            st["step"] = "day"
            await self.send(update, "📅 Укажите день (ДД.ММ.ГГГГ) или диапазон (ДД.ММ.ГГГГ-ДД.ММ.ГГГГ):",
                            keyboard=self.back_button("doctor"))
            return
        # val = полное ФИО; берём фамилию (первое слово) и переключаем выбор
        surname = val.split()[0].lower()
        if surname in surnames:
            surnames.remove(surname)
        else:
            surnames.append(surname)
        st["mission"]["surnames"] = surnames
        doctors = st["mission"].get("doctors", [])
        await self.send(update, "👨‍⚕️ Выберите одного или нескольких врачей (повторный тап снимает выбор):",
                        keyboard=self.doctor_buttons(doctors, set(surnames)))

    # ---------- текст ----------
    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self.allowed(update):
            return
        cid = update.effective_chat.id
        text = (update.effective_message.text or "").strip()
        log.info("text user=%s text=%r", update.effective_user.id, text[:120])

        # диалог входа в mos.ru: телефон -> пароль
        if cid in self.login_dialog:
            await self._handle_login_input(update, ctx, text)
            return

        # ответ на проверку mos.ru (антифрод): код/ссылка/отмена
        if self.login.challenge_active:
            self.login.provide_challenge(text)
            await update.effective_message.reply_text("Принято, обрабатываю…")
            return

        # SMS-код для уже запущенного логина
        if self.login.active and re.fullmatch(r"\d{4,6}", text):
            self.login.provide_sms(text)
            await update.effective_message.reply_text("Код принят, вхожу…")
            return

        st = self.states.get(cid)
        if not st:
            await update.effective_message.reply_text("Нажмите /start, чтобы начать.")
            return

        step = st.get("step")
        if step == "day":
            days = self._parse_days(text)
            if not days:
                await update.effective_message.reply_text(
                    "Не понял дату. Формат: ДД.ММ.ГГГГ или диапазон ДД.ММ.ГГГГ-ДД.ММ.ГГГГ "
                    "(например 2.12.2026 или 2.12.2026-4.12.2026).",
                    reply_markup=self.back_button("doctor")
                )
                return
            st["mission"]["days"] = days
            st["step"] = "windows"
            await update.effective_message.reply_text(
                "⏰ Укажите 1–2 временных окна через запятую.\n"
                "Форматы: 09:00-11:00, 15:00-17:00   |   16.30-20.00   |   1630-2000",
                reply_markup=self.back_button("day")
            )
        elif step == "windows":
            windows = self._parse_windows(text)
            if not windows:
                await update.effective_message.reply_text(
                    "Формат: 1–2 интервала через запятую (ЧЧ:ММ-ЧЧ:ММ, ЧЧ.ММ-ЧЧ.ММ или ЧЧММ-ЧЧММ).",
                    reply_markup=self.back_button("day")
                )
                return
            st["mission"]["windows"] = windows
            await self._run_plan(update, ctx, st)
        else:
            await update.effective_message.reply_text("Используйте кнопки меню или /start.")

    async def _handle_login_input(self, update: Update, ctx, text: str):
        cid = update.effective_chat.id
        d = self.login_dialog.get(cid)
        if not d:
            return
        if d["step"] == "phone":
            phone = text.strip()
            if phone in ("", "-", "ок", "ok"):
                phone = self.config.get("mosru_login") or ""
            if not re.fullmatch(r"\d{10,12}", phone or ""):
                await update.effective_message.reply_text("Введите номер телефона (10–12 цифр):")
                return
            d["phone"] = phone
            d["step"] = "password"
            sent = await update.effective_message.reply_text("🔑 Введите пароль mos.ru:")
            d["prompt_msg_id"] = sent.message_id
        elif d["step"] == "password":
            d["password"] = text
            phone = d["phone"]
            prompt_msg_id = d.get("prompt_msg_id")
            self.login_dialog.pop(cid, None)
            self.login.start(phone=phone, password=text)
            # удаляем из переписки сообщение с паролем и сам промпт
            try:
                await update.effective_message.delete()
            except Exception as e:
                log.warning("не удалось удалить сообщение с паролем: %s", e)
            if prompt_msg_id:
                try:
                    await ctx.bot.delete_message(cid, prompt_msg_id)
                except Exception as e:
                    log.warning("не удалось удалить промпт входа: %s", e)
            await ctx.bot.send_message(
                cid, "⏳ Выполняю вход… Если придёт SMS-код — пришлите его сюда (только цифры)."
            )

    def _parse_single_day(self, text: str):
        """Возвращает (date, has_year) или None."""
        m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", text)
        if not m:
            return None
        d, mo = int(m.group(1)), int(m.group(2))
        has_year = bool(m.group(3))
        y = int(m.group(3)) if has_year else datetime.now().year
        if y < 100:
            y += 2000
        try:
            dt = datetime(y, mo, d)
        except ValueError:
            return None
        return dt.date(), has_year

    def _parse_days(self, text: str):
        """День или диапазон: ДД.ММ.ГГГГ либо ДД.ММ.ГГГГ-ДД.ММ.ГГГГ. Возвращает (date_from, date_to)."""
        parts = [p.strip() for p in text.split("-") if p.strip()]
        if not (1 <= len(parts) <= 2):
            return None
        parsed = [self._parse_single_day(p) for p in parts]
        if any(x is None for x in parsed):
            return None
        days = [d for d, _ in parsed]
        has_years = [hy for _, hy in parsed]
        # если год не указан и начало в прошлом — сдвигаем весь диапазон на следующий год
        if not has_years[0] and days[0] < datetime.now().date():
            days = [self._next_year(d) for d in days]
        if len(days) == 1:
            return (days[0], days[0])
        d1, d2 = days
        if d2 < d1:
            d1, d2 = d2, d1
        return (d1, d2)

    @staticmethod
    def _next_year(d):
        try:
            return d.replace(year=d.year + 1)
        except ValueError:
            return datetime(d.year + 1, 2, 28).date()

    def _parse_time_range(self, s: str):
        mm = re.fullmatch(r"(\d{1,2})[:.](\d{2})\s*-\s*(\d{1,2})[:.](\d{2})", s)
        if mm:
            h1, m1, h2, m2 = map(int, mm.groups())
        else:
            mm = re.fullmatch(r"(\d{3,4})\s*-\s*(\d{3,4})", s)
            if not mm:
                return None
            a, b = mm.groups()
            h1, m1 = int(a.zfill(4)[:2]), int(a.zfill(4)[2:])
            h2, m2 = int(b.zfill(4)[:2]), int(b.zfill(4)[2:])
        if not (0 <= h1 < 24 and 0 <= h2 < 24 and 0 <= m1 < 60 and 0 <= m2 < 60):
            return None
        return (f"{h1:02d}:{m1:02d}", f"{h2:02d}:{m2:02d}")

    def _parse_windows(self, text: str) -> list[tuple[str, str]] | None:
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if not (1 <= len(parts) <= 2):
            return None
        out = []
        for p in parts:
            r = self._parse_time_range(p)
            if not r:
                return None
            out.append(r)
        return out

    # ---------- миссия и поллинг ----------
    async def _run_plan(self, update, ctx, st):
        cid = update.effective_chat.id
        m = st["mission"]
        spec: Specialty = m["specialty"]
        patients = m["patients"]
        surnames = m.get("surnames") or []
        day_from, day_to = m["days"]
        windows = m["windows"]

        doctors = [d for d in m["doctors"] if (not surnames) or d.surname in surnames]
        conflicts = dict(m["conflicts"])

        # id записи для переноса (для пациентов с конфликтом)
        shift_ids = {}
        for c in patients:
            if conflicts.get(c["key"]):
                appts = list_existing(self.client, c)
                tgt = shift_target(appts, spec)
                if tgt:
                    shift_ids[c["key"]] = tgt.get("id")
                else:
                    conflicts[c["key"]] = False

        mid = self._next_mid
        self._next_mid += 1
        mission = {
            "id": mid,
            "patients": patients,
            "patient_map": {p["key"]: p for p in patients},
            "specialty": spec,
            "doctors": doctors,
            "day_from": day_from.strftime("%Y-%m-%d"),
            "day_to": day_to.strftime("%Y-%m-%d"),
            "windows": windows,
            "conflicts": conflicts,
            "shift_ids": shift_ids,
            "booked": {},
            "pending_plan": None,
        }
        self.missions.setdefault(cid, []).append(mission)
        self.states.pop(cid, None)
        self._save_state()

        names = ", ".join(p["name"] for p in patients)
        dr = day_from.strftime("%d.%m") if day_from == day_to else f"{day_from.strftime('%d.%m')}–{day_to.strftime('%d.%m')}"
        doc_names = ", ".join(d.full_name for d in doctors) or "любой"
        wins = ", ".join(f"{a}-{b}" for a, b in windows)
        await update.effective_message.reply_text(
            f"🔎 Ищу свободные слоты для: {names}\n"
            f"👨‍⚕️ Врач: {doc_names}\n"
            f"📅 {dr} | окна: {wins}\n"
            f"⏳ Проверяю раз в {self.config.poll_interval_sec} с — сообщу, как найду."
        )
        await self._poll_mission(ctx, cid, mission)

    def _mk_action(self, patient_key, doc, slot, m):
        kind = "shift" if m["conflicts"].get(patient_key) else "create"
        return {"patient_key": patient_key, "doctor": doc, "slot": slot, "kind": kind,
                "appointment_id": m["shift_ids"].get(patient_key)}

    def _fmt_slot(self, slot):
        d = slot.start[:10]
        return f"{d[8:10]}.{d[5:7]} {fmt_slot(slot)}"

    async def _poll_mission(self, ctx, cid, m):
        spec = m["specialty"]
        patients = m["patients"]
        remaining = [c for c in patients if c["key"] not in m["booked"]]
        if not remaining:
            self._remove_mission(cid, m)
            return

        first = remaining[0]
        appt_id = m["shift_ids"].get(first["key"]) if m["conflicts"].get(first["key"]) else None
        free = free_slots_for_doctors(self.client, first, m["doctors"], m["day_from"], m["day_to"],
                                      m["windows"], spec.purpose_id, appt_id)
        log.info("poll mission %s: remaining=%s, free=%d",
                 cid, [c["key"] for c in remaining], len(free))
        if not free:
            return  # продолжаем искать (молча)

        if len(remaining) >= 2:
            res = find_consecutive_n(free, len(remaining))
            if res:
                doc, slots = res
                actions = [self._mk_action(remaining[i]["key"], doc, slots[i], m)
                           for i in range(len(remaining))]
                await self._execute_or_confirm(ctx, cid, m, actions)
            else:
                # подряд не нашлось — записываем одного (без конфликта, если есть)
                doc, slot = free[0]
                pat = next((c for c in remaining if not m["conflicts"].get(c["key"])), remaining[0])
                await self._execute_or_confirm(ctx, cid, m, [self._mk_action(pat["key"], doc, slot, m)])
            return

        # один оставшийся пациент
        pat = remaining[0]
        if m["booked"]:
            sibling_slot = next(iter(m["booked"].values()))
            adjacent = [x for x in free if x[1].start == sibling_slot.end or x[1].end == sibling_slot.start]
            if adjacent:
                doc, slot = adjacent[0]
                await self._execute_or_confirm(ctx, cid, m, [self._mk_action(pat["key"], doc, slot, m)])
            else:
                doc, slot = free[0]
                await self._ask_confirm_slot(ctx, cid, m, [self._mk_action(pat["key"], doc, slot, m)],
                                             note="слот есть, но не рядом с уже записанным")
        else:
            doc, slot = free[0]
            await self._execute_or_confirm(ctx, cid, m, [self._mk_action(pat["key"], doc, slot, m)])

    def _remove_mission(self, cid, m):
        lst = self.missions.get(cid)
        if lst and m in lst:
            lst.remove(m)
        if not lst:
            self.missions.pop(cid, None)
        self._save_state()

    # ---------- персистентность миссий ----------
    def _serialize_mission(self, m):
        plan = None
        if m.get("pending_plan"):
            plan = [{
                "patient_key": a["patient_key"],
                "doctor": asdict(a["doctor"]),
                "slot": asdict(a["slot"]),
                "kind": a["kind"],
                "appointment_id": a.get("appointment_id"),
            } for a in m["pending_plan"]]
        return {
            "id": m["id"],
            "patients": m["patients"],
            "specialty": asdict(m["specialty"]),
            "doctors": [asdict(d) for d in m["doctors"]],
            "day_from": m["day_from"],
            "day_to": m["day_to"],
            "windows": [list(w) for w in m["windows"]],
            "conflicts": m["conflicts"],
            "shift_ids": m["shift_ids"],
            "booked": {k: asdict(s) for k, s in m["booked"].items()},
            "pending_plan": plan,
        }

    def _deserialize_mission(self, d):
        plan = None
        if d.get("pending_plan"):
            plan = [{
                "patient_key": a["patient_key"],
                "doctor": Doctor(**a["doctor"]),
                "slot": Slot(**a["slot"]),
                "kind": a["kind"],
                "appointment_id": a.get("appointment_id"),
            } for a in d["pending_plan"]]
        return {
            "id": d["id"],
            "patients": d["patients"],
            "patient_map": {p["key"]: p for p in d["patients"]},
            "specialty": Specialty(**d["specialty"]),
            "doctors": [Doctor(**x) for x in d["doctors"]],
            "day_from": d["day_from"],
            "day_to": d["day_to"],
            "windows": [tuple(w) for w in d["windows"]],
            "conflicts": d["conflicts"],
            "shift_ids": d["shift_ids"],
            "booked": {k: Slot(**s) for k, s in d["booked"].items()},
            "pending_plan": plan,
        }

    def _save_state(self):
        try:
            data = {
                "missions": {str(cid): [self._serialize_mission(m) for m in ms]
                             for cid, ms in self.missions.items()},
                "next_mid": self._next_mid,
            }
            tmp = self.missions_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.missions_file)
        except Exception:
            log.exception("не удалось сохранить состояние миссий")

    def _load_state(self):
        try:
            if not os.path.exists(self.missions_file):
                return
            with open(self.missions_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            for cid, ms in data.get("missions", {}).items():
                self.missions[int(cid)] = [self._deserialize_mission(m) for m in ms]
            self._next_mid = max(self._next_mid, int(data.get("next_mid", 1)))
            if self.missions:
                log.info("восстановлено миссий: %d",
                         sum(len(ms) for ms in self.missions.values()))
        except Exception:
            log.exception("не удалось загрузить состояние миссий")

    async def _execute_or_confirm(self, ctx, cid, m, actions):
        if any(a["kind"] == "shift" for a in actions):
            await self._ask_confirm_slot(ctx, cid, m, actions)
        else:
            await self._execute_actions(ctx, cid, m, actions)

    async def _ask_confirm_slot(self, ctx, cid, m, actions, note=None):
        m["pending_plan"] = actions
        self._save_state()
        lines = []
        for a in actions:
            c = m["patient_map"][a["patient_key"]]
            tag = "ПЕРЕНОС" if a["kind"] == "shift" else "запись"
            lines.append(f"• {c['name']}: {tag} → {a['doctor'].full_name} {self._fmt_slot(a['slot'])}")
        extra = f"\n\nℹ️ {note}" if note else ""
        await ctx.bot.send_message(cid, "⚠️ Подтвердите:\n" + "\n".join(lines) + extra,
                                   reply_markup=self.poll_confirm_buttons(m["id"]),
                                   parse_mode=ParseMode.HTML)

    async def _execute_actions(self, ctx, cid, m, actions):
        dry = self.config.dry_run
        spec = m["specialty"]
        results = []
        for a in actions:
            c = m["patient_map"][a["patient_key"]]
            results.append(execute_action(self.client, c, spec, a["doctor"], a["slot"], a["kind"],
                                          a.get("appointment_id"), dry))
            m["booked"][a["patient_key"]] = a["slot"]
        m["pending_plan"] = None
        self._save_state()
        if set(m["booked"]) >= {p["key"] for p in m["patients"]}:
            self._remove_mission(cid, m)
            await ctx.bot.send_message(cid, "✅ Готово:\n" + "\n".join(f"• {r}" for r in results),
                                       parse_mode=ParseMode.HTML)
        else:
            rest = [p["name"] for p in m["patients"] if p["key"] not in m["booked"]]
            await ctx.bot.send_message(cid, "✅ " + "\n".join(f"• {r}" for r in results) +
                                       f"\n⏳ Продолжаю искать для: {', '.join(rest)}.",
                                       parse_mode=ParseMode.HTML)

    # ---------- поллинг ----------
    def _ensure_xvfb(self):
        """Запускает виртуальный дисплей Xvfb :99 (нужен для headed-входа в mos.ru)."""
        r = subprocess.run(["pgrep", "-f", "Xvfb :99"], capture_output=True)
        if r.returncode == 0:
            return
        logf = open("/tmp/xvfb.log", "a")
        subprocess.Popen(["Xvfb", ":99", "-screen", "0", "1280x800x24", "-ac"],
                         stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        log.warning("Xvfb :99 запущен")

    def _ensure_tunnel(self) -> bool:
        """Поднимает SSH-SOCKS-туннель, если он упал (возвращает True, если жив/поднят)."""
        t = self.config.get("tunnel") or {}
        local = int(t.get("local_port", 1080))
        host = t.get("host")
        user = t.get("user")
        if not host or not user:
            return False
        try:
            s = socket.create_connection(("127.0.0.1", local), timeout=3)
            s.close()
            return True  # туннель жив
        except OSError:
            pass
        port = int(t.get("port", 22))
        logf = open("/tmp/socks-tunnel.log", "a")
        subprocess.Popen(
            ["ssh", "-N", "-D", f"127.0.0.1:{local}", "-p", str(port),
             "-o", "ExitOnForwardFailure=yes",
             "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
             f"{user}@{host}"],
            stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
        )
        log.warning("SOCKS-туннель был упал — перезапущен (%s@%s:%s)", user, host, port)
        return True

    async def poll_missions(self, ctx: ContextTypes.DEFAULT_TYPE):
        self._ensure_xvfb()
        self._ensure_tunnel()
        # токен умер — сообщаем один раз, а не молчим неделями
        if self.client.token_dead and not self._token_dead_notified:
            self._token_dead_notified = True
            for uid in self.config.whitelist:
                try:
                    await ctx.bot.send_message(
                        uid, "⚠️ Токен ЕМИАС протух — поиск не работает. Отправьте /login."
                    )
                except Exception as e:
                    log.warning("не удалось уведомить %s: %s", uid, e)
        elif not self.client.token_dead:
            self._token_dead_notified = False
        # сеть/туннель недоступны дольше ~3 минут — сообщаем один раз
        if self.client.network_down:
            self._network_down_count += 1
            if self._network_down_count == 3:
                for uid in self.config.whitelist:
                    try:
                        await ctx.bot.send_message(
                            uid, "⚠️ Сеть/туннель до ЕМИАС недоступны — поиск приостановлен. "
                                 "Бот продолжает пытаться восстановить туннель."
                        )
                    except Exception as e:
                        log.warning("не удалось уведомить %s: %s", uid, e)
        else:
            self._network_down_count = 0
        for cid, missions in list(self.missions.items()):
            for m in list(missions):
                if m.get("pending_plan"):
                    continue  # ждём подтверждения
                try:
                    await self._poll_mission(ctx, cid, m)
                except Exception:
                    log.exception("poll mission %s", cid)

    def poll_confirm_buttons(self, mid):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Подтвердить", callback_data=f"poll:{mid}:yes"),
             InlineKeyboardButton("❌ Отмена", callback_data=f"poll:{mid}:no")]])

    async def _on_poll_confirm(self, update, ctx, mid, val):
        cid = update.effective_chat.id
        m = next((x for x in self.missions.get(cid, []) if str(x.get("id")) == mid), None)
        if not m:
            await update.callback_query.answer("Задача уже завершена")
            return
        plan = m.get("pending_plan")
        if val != "yes" or not plan:
            m["pending_plan"] = None
            self._save_state()
            await update.callback_query.edit_message_text("⏳ Продолжаю искать…")
            return
        m["pending_plan"] = None
        await update.callback_query.edit_message_text("⏳ Выполняю…")
        await self._execute_actions(ctx, cid, m, plan)


    async def watch_login_events(self, ctx: ContextTypes.DEFAULT_TYPE):
        """Отправляет пользователю уведомления о завершении входа (ok/err)."""
        while True:
            try:
                msg = self.login.events.get_nowait()
            except queue.Empty:
                break
            for uid in self.config.whitelist:
                try:
                    await ctx.bot.send_message(uid, msg)
                except Exception as e:
                    log.warning("не удалось уведомить %s: %s", uid, e)


# ---------- сборка приложения ----------
def build_application(client: EmiasClient, config) -> Application:
    bot = EmiasBot(client, config)
    app = Application.builder().token(config.bot_token).build()
    app.add_handler(CommandHandler("start", bot.cmd_start))
    app.add_handler(CommandHandler("stop", bot.cmd_stop))
    app.add_handler(CommandHandler("status", bot.cmd_status))
    app.add_handler(CommandHandler("login", bot.cmd_login))
    app.add_handler(CallbackQueryHandler(bot.on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.on_text))
    job_queue = app.job_queue
    job_queue.run_repeating(bot.poll_missions, interval=config.poll_interval_sec, first=10)
    job_queue.run_repeating(bot.watch_login_events, interval=3, first=1)
    app.bot_data["emias_bot"] = bot
    return app
