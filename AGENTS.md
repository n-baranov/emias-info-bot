# AGENTS.md — контекст проекта для агентов и разработчиков

Telegram-бот для автоматической записи детей к врачам на портале ЕМИАС
(Москва, `emias.info`). Весь код на Python 3, без секретов в репозитории.

## Архитектура

```
Telegram (пользователь) ⇄ [зарубежный сервер: бот] ⇄ Telegram API
                                   │
                                   │  SSH-SOCKS-туннель (ssh -D 127.0.0.1:1080)
                                   ▼
                         [российский сервер: только sshd] ⇄ emias.info
```

Портал ЕМИАС блокирует зарубежные IP, поэтому запросы к нему идут через
SSH-SOCKS-туннель к российскому серверу. Прокси задаётся в конфиге (`proxy`).

Файлы:
- `main.py` — точка входа, меню команд (`set_my_commands`), запуск поллинга.
- `bot.py` — Telegram-бот: диалог, whitelist, «миссии» поиска слотов, поллинг.
- `engine.py` — доменная логика: парсинг специальностей/врачей/слотов, план и
  выполнение записи (`create`/`shift`), поиск соседних слотов.
- `emias.py` — HTTP-клиент ЕМИАС + хранение/обновление токенов.
- `auth.py` — Playwright-вход в mos.ru (SUDIR): телефон → пароль → SMS-код.
- `tunnel.py` — поднимает SSH-SOCKS-туннель (параметры из `config.json`).
- `config.py` — загрузка конфига; `config.json` (секреты, не в git) +
  `config.example.json` (шаблон).

## ЕМИАС: API и авторизация

Базовый URL API: `https://emias.info/api-eip`. Авторизация — заголовок
`EI-Token: <access_token>` + `X-App: portal`.

Вход (SUDIR/OAuth):
1. Playwright открывает authorize-URL `login.mos.ru/sps/oauth/ae?...` (клиент
   `emias.info.web`, redirect `emias.info/sudir-web`), заполняет `#login` +
   `#password`, жмёт «Войти»; при необходимости — SMS-код.
2. После редиректа на `.../sudir-web?code=...` берётся `code`.
3. `POST /web-api/getTokens/` с `{code, redirectUrl}` → `access_token`,
   `refresh_token`, `id_token`.
4. `access_token` используется как `EI-Token`. Обновление:
   `POST /web-api/refreshTokens/` с `{refreshToken}` (refresh-токен ротируется).

Ключевые эндпоинты (метод + пример payload):
- `GET /v7/inquiryPurpose/getInquiryPurpose?omsNumber&birthDate&...` — цели
  обращения и специальности.
- `POST /v5/saOrchestrator/getDoctorsInfo` — `{omsNumber, birthDate,
  specialityId:[code], lpuTypeId:[...], inquiryPurposeId, purposeReceptionForm}`
  → врачи, сгруппированные по ЛПУ, у каждого `id` (availableResourceId),
  `complexResource[]`, `receptionType[]`, `mainDoctor`.
- `POST /v4/saOrchestrator/getAvailableResourceScheduleInfo` — `{omsNumber,
  birthDate, availableResourceId, complexResourceId, period:{dateFrom,dateTo},
  inquiryPurposeId|appointmentId}` → `scheduleOfDay[].scheduleBySlot[].slot[]`
  (слоты по 12 минут: `startTime`/`endTime` ISO с `+03:00`).
- `POST /v4/saOrchestrator/createAppointment` — `{omsNumber, birthDate,
  availableResourceId, complexResourceId, startTime, endTime, receptionTypeId,
  inquiryPurposeCode, inquiryPurposeId}`.
- `POST /v4/saOrchestrator/shiftAppointment` — то же + `appointmentId`
  (перенос существующей записи на новый слот/врача).
- `POST /v5/saOrchestrator/cancelAppointment` — `{omsNumber, birthDate,
  appointmentId}`.
- `POST /v10/saOrchestrator/getAppointmentReceptionsByPatient` — `{omsNumber,
  birthDate}` → текущие записи пациента.

## Важные нюансы (получены из реверс-инжиниринга)

- Слоты по 12 минут; «подряд» = `slot2.start == slot1.end`.
- «Участковый врач» (bookable-код `200`) для детей отдаёт врачей с reception-
  специальностями «Врач-педиатр» (`44`) / «Врач-педиатр участковый» (`759`).
- Если ребёнок уже записан к той же специальности, `getDoctorsInfo(specialityId)`
  возвращает 400 `SA_SAME_SPECIALITY_IS_NOT_AVAILABLE`. Для списка врачей и
  расписания в режиме переноса передают `appointmentId` вместо `specialityId`/
  `inquiryPurposeId`.
- Бэкенд периодически падает транзиентными ошибками (`SA_SERVER_ERROR`,
  `LK_SERVER_ERROR`, `SA_APPOINTMENT_ERROR`) — клиент ретраит их (см.
  `EmiasClient._request`).
- Geo-блок: с зарубежного IP `emias.info` отвечает 403 «Доступ заблокирован»
  даже браузеру; `login.mos.ru` и Telegram при этом доступны.
- Антифрод mos.ru: первый вход с нового устройства помечается «подозрительной
  активностью» и временно блокирует учётку. `auth.py` использует **постоянный
  профиль Chrome** (`~/.emias-chrome-profile`, `launch_persistent_context`), чтобы
  после первого успешного входа mos.ru считал бота доверенным устройством. Вход
  выполняется в headed-режиме под Xvfb (`DISPLAY=:99`, поднимается `_ensure_xvfb`).

## Логика бронирования (в `bot.py`/`engine.py`)

- Пациенты берутся динамически из ЕМИАС (`GET /v2/policy/list`): все полисы ОМС
  (взрослые `permissionType=PERSONAL`, дети `CHILD`). В диалоге можно выбрать
  **одного взрослого** или **одного/нескольких детей** — смешивать нельзя
  (разные врачи).
- Каждый `/start` создаёт **отдельную задачу** («миссию»); взрослый и дети ищутся
  параллельными миссиями.
- Диалог: пациент(ы) → специальность → врач(и) по фамилии → день или диапазон дат
  → 1–2 временных окна.
- Парсинг: дата `ДД.ММ[.ГГГГ]` или диапазон `ДД.ММ[.ГГГГ]-ДД.ММ[.ГГГГ]`; окна
  `ЧЧ:ММ-ЧЧ:ММ`, `ЧЧ.ММ-ЧЧ.ММ` или `ЧЧММ-ЧЧММ`, 1–2 окна через запятую.
- После выбора создаётся миссия — её опрашивает JobQueue раз в
  `poll_interval_sec` (по умолчанию 60 с). Если слотов нет, бот продолжает
  искать и сообщает при появлении.
- Несколько детей: ищутся соседние слоты подряд у одного врача
  (`find_consecutive_n`). Если подряд нет — записывают одного и продолжают искать
  соседний для остальных (не рядом — бот спрашивает).
- Если у пациента уже есть запись к той же специальности — это перенос
  (`shiftAppointment`), выполняется только после подтверждения в Telegram.
  Если к другой специальности — создаётся новая запись (`createAppointment`),
  старая остаётся.
- `dry_run: true` — бот показывает план, но ничего не записывает.

## Конфигурация и секреты

Все секреты — только в `config.json` на сервере (права 600, в `.gitignore`):
токен бота, whitelist Telegram-id, логин mos.ru, параметры SSH-туннеля и прокси.
Пациенты в конфиг не вписываются — они загружаются из ЕМИАС. `config.example.json`
— шаблон с плейсхолдерами.

## Деплой

См. `README.md`. Кратко: на зарубежном сервере — `python3 -m venv .venv`,
`.venv/bin/pip install -r requirements.txt`, `cp config.example.json config.json`
(заполнить), настроить SSH-ключ к российскому серверу, затем `./start_tmux.sh`.
На российском сервере код не нужен — только sshd и ключ.

## Тесты

```bash
.venv/bin/python test_engine.py    # логика движка
.venv/bin/python test_parsers.py   # парсинг дат и окон
```
