"""Однократный вход в mos.ru (SUDIR) через Playwright.

Получает authorization code из редиректа на emias.info/sudir-web?code=...
SMS-код запрашивается через колбэк sms_provider() -> str (блокируется, пока бот
не передаст код из Telegram).
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from urllib.parse import urlparse, parse_qs

log = logging.getLogger("auth")

SUDIR_AUTH_URL = (
    "https://login.mos.ru/sps/oauth/ae"
    "?scope=openid+profile"
    "&client_id=emias.info.web"
    "&redirect_uri=https://emias.info/sudir-web"
    "&response_type=code"
    "&access_type=offline"
    "&prompt=login"
)


class LoginError(Exception):
    pass


def _visible_inputs(page):
    return page.locator("input:visible")


def _fill_first(page, candidates, value):
    """Пробует заполнить первый найденный input по списку селекторов/плейсхолдеров."""
    for sel in candidates:
        loc = page.locator(sel)
        if loc.count() > 0 and loc.first.is_visible():
            loc.first.fill(value)
            return True
    return False


def _click_first(page, candidates):
    for sel in candidates:
        loc = page.locator(sel)
        if loc.count() > 0 and loc.first.is_visible():
            loc.first.click()
            return True
    return False


def extract_code_from_url(url: str) -> str | None:
    if "/sudir-web" in url or "emias.info/sudir" in url:
        q = parse_qs(urlparse(url).query)
        if "code" in q:
            return q["code"][0]
    return None


def _find_sms_input(page):
    """Ищет поле для SMS-кода (видимый input, не логин/пароль/чекбокс)."""
    for loc in page.locator("input:visible").all():
        t = (loc.get_attribute("type") or "").lower()
        i = (loc.get_attribute("id") or "").lower()
        n = (loc.get_attribute("name") or "").lower()
        ph = (loc.get_attribute("placeholder") or "").lower()
        if t == "checkbox" or i in ("login", "password") or n in ("login", "password"):
            continue
        if t == "tel" or "sms" in ph or "код" in ph or (loc.get_attribute("inputmode") or "") == "numeric":
            return loc
    for loc in page.locator("input:visible").all():
        t = (loc.get_attribute("type") or "").lower()
        i = (loc.get_attribute("id") or "").lower()
        n = (loc.get_attribute("name") or "").lower()
        if t == "checkbox" or i in ("login", "password") or n in ("login", "password"):
            continue
        return loc
    return None


def _click_submit(page):
    """Жмёт кнопку отправки формы (type=submit, иначе «Войти»/«Подтвердить»)."""
    if page.locator("button[type=submit]").count() > 0:
        page.click("button[type=submit]")
    else:
        page.click("button:has-text('одтвердить'), button:has-text('Войти')")


def _is_challenge(text: str) -> bool:
    """Экран антифрода/блокировки mos.ru (требует подтверждения)."""
    low = (text or "").lower()
    return any(k in low for k in (
        "заблокирована", "подозрительн", "продолжите вход",
        "вход в сервис не осуществлен", "не удалось войти",
    ))


def _collect_links(page) -> list[str]:
    hrefs = []
    for a in page.locator("a[href]:visible").all():
        h = a.get_attribute("href")
        if h:
            hrefs.append(h)
    return hrefs


def _tokens_from_page(page) -> dict | None:
    """Забирает токены из localStorage браузера (после того как sudir-web их обменял)."""
    try:
        raw = page.evaluate("localStorage.getItem('persist:sessionAuth')")
    except Exception:
        return None
    if not raw:
        return None
    try:
        p = json.loads(raw)
    except Exception:
        return None

    def clean(k):
        v = p.get(k)
        try:
            return json.loads(v)
        except Exception:
            return v

    at, rt = clean("accessToken"), clean("refreshToken")
    if at and rt:
        return {"access_token": at, "refresh_token": rt, "id_token": clean("idToken")}
    return None


def sudir_login(login: str, password: str, sms_provider, headless: bool = False,
                dump_path: str | None = None, proxy: str | None = None,
                challenge_provider=None) -> str:
    """Возвращает authorization code.

    Работает в headed-режиме под Xvfb (headless Chrome распознаётся mos.ru и
    блокирует учётную запись).
    """
    from playwright.sync_api import sync_playwright

    pw_proxy = None
    if proxy:
        # Playwright не понимает суффикс 'h' (remote DNS); для socks5 DNS и так remote
        pw_proxy = {"server": proxy.replace("socks5h://", "socks5://")}

    with sync_playwright() as p:
        env = dict(os.environ)
        env.setdefault("DISPLAY", ":99")  # Xvfb
        # Постоянный профиль Chrome: mos.ru запоминает «доверенное устройство»
        # по cookie/отпечатку и перестаёт блокировать вход как подозрительный.
        profile_dir = os.path.expanduser(
            os.environ.get("EMIAS_CHROME_PROFILE", "~/.emias-chrome-profile")
        )
        ctx = p.chromium.launch_persistent_context(
            profile_dir, channel="chrome", headless=headless, env=env, proxy=pw_proxy,
            viewport={"width": 1280, "height": 800},
        )
        # скрываем признаки автоматизации
        ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        page = ctx.new_page()

        def dump(step):
            if dump_path:
                try:
                    txt = page.inner_text("body")
                    with open(dump_path, "a", encoding="utf-8") as f:
                        f.write(f"\n===== {step} | {page.url} =====\n")
                        f.write("TEXT: " + txt.replace("\n", " | ")[:1500] + "\n")
                        for loc in page.locator("input:visible").all():
                            f.write(f"  INPUT type={loc.get_attribute('type')} id={loc.get_attribute('id')} "
                                    f"name={loc.get_attribute('name')} ph={loc.get_attribute('placeholder')}\n")
                        for b in page.locator("button:visible").all():
                            t = (b.inner_text() or "").strip().replace("\n", " ")
                            if t:
                                f.write(f"  BUTTON {t[:60]}\n")
                except Exception:
                    pass

        page.goto(SUDIR_AUTH_URL, wait_until="domcontentloaded", timeout=60000)
        # Если постоянный профиль запомнил аккаунт, mos.ru показывает только пароль
        # (без поля логина). Ждём любое из полей и заполняем, что есть.
        page.wait_for_selector("input#password, input#login", timeout=30000)
        page.wait_for_timeout(random.randint(500, 1200))
        if page.locator("input#login").count() > 0:
            page.fill("input#login", "")
            page.type("input#login", login, delay=random.randint(60, 120))
            page.wait_for_timeout(random.randint(300, 700))
        page.fill("input#password", "")
        page.type("input#password", password, delay=random.randint(60, 120))
        dump("filled")

        # кнопка «Войти» (небольшая пауза, как у человека)
        page.wait_for_timeout(random.randint(400, 900))
        if page.locator("button[type=submit]").count() > 0:
            page.click("button[type=submit]")
        else:
            page.click("button:has-text('Войти')")
        log.info("отправлена форма входа")
        page.wait_for_timeout(3000)
        dump("after_submit")

        captured_code = None
        challenge_reported = False
        for _ in range(90):  # до ~90 c
            code = extract_code_from_url(page.url)
            if code:
                captured_code = code
            # браузер дошёл до приложения — забираем токены из localStorage
            if "emias.info/app" in page.url:
                tokens = _tokens_from_page(page)
                if tokens:
                    dump("tokens")
                    ctx.close()
                    log.info("токены получены из браузера")
                    return {"tokens": tokens}
            sms_input = _find_sms_input(page)
            if sms_input is not None:
                dump("sms_input_found")
                sms = sms_provider()  # блокируется до получения кода из Telegram
                sms_input.fill(sms)
                _click_submit(page)
                log.info("отправлен SMS-код")
                page.wait_for_timeout(1000)
                continue

            # экран антифрода/блокировки — показываем пользователю и ждём ответа
            if not challenge_reported:
                try:
                    txt = page.inner_text("body")
                except Exception:
                    txt = ""
                if _is_challenge(txt):
                    challenge_reported = True
                    dump("challenge")
                    if challenge_provider:
                        links = _collect_links(page)
                        resp = (challenge_provider(txt, links) or "").strip()
                        if re.fullmatch(r"\d{4,6}", resp):
                            # пользователь прислал код (SMS) — вводим, если поле появилось
                            sms = _find_sms_input(page)
                            if sms is not None:
                                sms.fill(resp)
                                _click_submit(page)
                                log.info("введён код из ответа на challenge")
                        elif resp.lower().startswith("http"):
                            page.goto(resp, wait_until="domcontentloaded", timeout=60000)
                            log.info("переход по ссылке из ответа на challenge")
            page.wait_for_timeout(1000)

        dump("after_sms")
        # последняя попытка вытащить токены из приложения
        if "emias.info/app" in page.url:
            tokens = _tokens_from_page(page)
            if tokens:
                ctx.close()
                return {"tokens": tokens}
        ctx.close()
        if captured_code:
            return {"code": captured_code}
        raise LoginError("не удалось получить authorization code (проверьте логин/пароль/код SMS)")


if __name__ == "__main__":
    # ручной прогон: логин и пароль из аргументов, SMS — из stdin
    import sys
    logging.basicConfig(level=logging.INFO)
    lg = sys.argv[1]
    pw = sys.argv[2]
    dump = sys.argv[3] if len(sys.argv) > 3 else "/tmp/emias_login_dump.html"
    res = sudir_login(lg, pw, sms_provider=lambda: input("SMS code: "), dump_path=dump)
    print("RESULT:", "tokens" if res.get("tokens") else "code")
