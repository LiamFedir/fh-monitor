"""Freelancehunt -> Telegram monitor.

Read-only: uses only GET requests to the Freelancehunt API v2 and never
places bids or sends anything on the exchange on the user's behalf.
Secrets come from environment variables and are never printed.
"""

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SEEN_PATH = ROOT / "seen.json"
SEEN_LIMIT = 5000

FH_API = "https://api.freelancehunt.com/v2"
TG_API = "https://api.telegram.org"
TIMEOUT = 30


def log(msg):
    print(msg, flush=True)


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        log(f"ERROR: environment variable {name} is not set")
        sys.exit(1)
    return value


# ---------------------------------------------------------------- helpers

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def phrase_regex(phrases):
    """Match any phrase as a prefix of a word (left word boundary only),
    so 'накрут' matches 'накрутка', and 'ставки' does not match 'доставки'."""
    parts = [re.escape(p.strip().lower()) for p in phrases if p.strip()]
    if not parts:
        return None
    return re.compile(r"(?<!\w)(?:" + "|".join(parts) + ")", re.IGNORECASE)


def parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------- Freelancehunt (GET only)

class FreelancehuntClient:
    def __init__(self, token):
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Accept-Language": "ru",
            "User-Agent": "fh-monitor (read-only)",
        })

    def get(self, path, params=None):
        url = f"{FH_API}{path}"
        for attempt in range(3):
            try:
                r = self.session.get(url, params=params, timeout=TIMEOUT)
            except requests.RequestException as e:
                log(f"Freelancehunt {path}: network error {type(e).__name__}, attempt {attempt + 1}")
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                log(f"Freelancehunt {path}: HTTP {r.status_code}, attempt {attempt + 1}")
                time.sleep(10 * (attempt + 1))
                continue
            if r.status_code != 200:
                log(f"Freelancehunt {path}: HTTP {r.status_code}")
                if r.status_code in (401, 403):
                    log("Check that FH_TOKEN is valid.")
                sys.exit(1)
            return r.json()
        log(f"Freelancehunt {path}: giving up after retries")
        sys.exit(1)

    def skills(self):
        data = self.get("/skills").get("data", [])
        result = []
        for item in data:
            attrs = item.get("attributes") or {}
            name = item.get("name") or attrs.get("name") or ""
            if item.get("id") is not None and name:
                result.append((int(item["id"]), name))
        return result

    def projects(self, skill_ids, max_pages, max_age_minutes=None):
        params = {}
        if skill_ids:
            params["filter[skill_id]"] = ",".join(str(i) for i in skill_ids)
        for page in range(1, max_pages + 1):
            params["page[number]"] = page
            payload = self.get("/projects", params)
            items = payload.get("data") or []
            yield from items
            if not items:
                break
            if max_age_minutes:
                # stop paging once the whole page is older than the age limit
                dates = [parse_dt((i.get("attributes") or {}).get("published_at")) for i in items]
                dates = [d for d in dates if d]
                now = datetime.now(timezone.utc)
                if dates and all((now - d).total_seconds() > max_age_minutes * 60 for d in dates):
                    break


# ---------------------------------------------------------------- Telegram

def send_telegram(token, chat_id, text):
    url = f"{TG_API}/bot{token}/sendMessage"
    body = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    for attempt in range(3):
        try:
            r = requests.post(url, json=body, timeout=TIMEOUT)
        except requests.RequestException as e:
            # Do not print the exception itself: it may contain the URL with the bot token.
            log(f"Telegram: network error {type(e).__name__}, attempt {attempt + 1}")
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code == 200:
            return True
        if r.status_code == 429:
            retry = 5
            try:
                retry = int(r.json().get("parameters", {}).get("retry_after", 5))
            except ValueError:
                pass
            log(f"Telegram: rate limited, waiting {retry}s")
            time.sleep(retry + 1)
            continue
        description = ""
        try:
            description = r.json().get("description", "")
        except ValueError:
            pass
        log(f"Telegram: HTTP {r.status_code} {description}")
        return False
    return False


# ---------------------------------------------------------------- formatting

def plural_ru(n, one, few, many):
    n = abs(n) % 100
    if 11 <= n <= 19:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def format_budget(budget):
    if not budget or not budget.get("amount"):
        return "договорной"
    amount = budget.get("amount")
    try:
        amount = f"{int(float(amount)):,}".replace(",", " ")
    except (TypeError, ValueError):
        pass
    return f"{amount} {budget.get('currency', '')}".strip()


def format_age(published, now):
    if not published:
        return "неизвестно"
    minutes = max(0, int((now - published).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} {plural_ru(minutes, 'минуту', 'минуты', 'минут')} назад"
    hours, mins = divmod(minutes, 60)
    return f"{minutes} мин назад ({hours} ч {mins} мин)"


def format_deadline(expired, now, tz):
    if not expired:
        return "не указан"
    left = expired - now
    local = expired.astimezone(tz).strftime("%d.%m.%Y %H:%M")
    days = left.days
    if left.total_seconds() <= 0:
        return f"до {local} (истёк)"
    if days >= 1:
        return f"до {local} (ещё {days} {plural_ru(days, 'день', 'дня', 'дней')})"
    hours = int(left.total_seconds() // 3600)
    return f"до {local} (ещё {hours} ч)"


def clean_description(attrs, limit):
    text = attrs.get("description") or ""
    if not text and attrs.get("description_html"):
        text = re.sub(r"<[^>]+>", " ", attrs["description_html"])
        text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def project_url(item):
    links = item.get("links") or (item.get("attributes") or {}).get("links") or {}
    web = (links.get("self") or {}).get("web")
    return web or f"https://freelancehunt.com/project/{item.get('id')}.html"


def format_message(item, now, desc_len, tz):
    attrs = item.get("attributes") or {}
    published = parse_dt(attrs.get("published_at"))
    expired = parse_dt(attrs.get("expired_at"))
    name = html.escape(attrs.get("name") or "Без названия")
    skills = ", ".join(s.get("name", "") for s in attrs.get("skills") or [])
    lines = [
        f"<b>{name}</b>",
        "",
        f"💰 Бюджет: {html.escape(format_budget(attrs.get('budget')))}",
        f"⏳ Срок приёма ставок: {html.escape(format_deadline(expired, now, tz))}",
        f"🙋 Ставок: {attrs.get('bid_count', 0)}",
        f"🕒 Опубликован: {format_age(published, now)}",
    ]
    if skills:
        lines.append(f"🏷 {html.escape(skills)}")
    desc = clean_description(attrs, desc_len)
    if desc:
        lines += ["", html.escape(desc)]
    url = project_url(item)
    lines += ["", f'🔗 <a href="{html.escape(url, quote=True)}">Открыть проект</a>']
    return "\n".join(lines)


# ---------------------------------------------------------------- filtering

def resolve_skill_ids(client, config):
    explicit = [int(i) for i in config.get("skill_ids") or []]  # list or {"id": "name"}
    if explicit:
        return explicit, None
    matcher = phrase_regex(config.get("skill_keywords") or [])
    if matcher is None:
        return [], None
    matched = [(sid, name) for sid, name in client.skills() if matcher.search(name)]
    log("Matched skills: " + "; ".join(f"{sid}={name}" for sid, name in matched))
    if not matched:
        log("WARNING: no skills matched skill_keywords, checking all projects by keywords instead")
    return [sid for sid, _ in matched], matcher


def check_project(item, config, stop_re, skill_ids, skill_matcher, now):
    """Return None if the project passes, otherwise (reason_key, detail)."""
    attrs = item.get("attributes") or {}
    bids = attrs.get("bid_count") or 0
    if bids > int(config.get("max_bids", 15)):
        return "bids", f"ставок {bids}"

    max_age = config.get("max_age_minutes")
    published = parse_dt(attrs.get("published_at"))
    if max_age and published and (now - published).total_seconds() > int(max_age) * 60:
        return "age", f"опубликован {int((now - published).total_seconds() // 60)} мин назад"

    if config.get("only_with_budget") and not (attrs.get("budget") or {}).get("amount"):
        return "budget", "без бюджета"

    allowed_status = config.get("status_ids") or []
    status = (attrs.get("status") or {}).get("id")
    if allowed_status and status is not None and status not in allowed_status:
        return "status", f"статус {status}"

    project_skills = attrs.get("skills") or []
    if skill_ids:
        if project_skills and not any(s.get("id") in skill_ids for s in project_skills):
            return "skills", ", ".join(s.get("name", "") for s in project_skills)
    elif skill_matcher and not any(skill_matcher.search(s.get("name", "")) for s in project_skills):
        return "skills", ", ".join(s.get("name", "") for s in project_skills)

    if stop_re:
        text = f"{attrs.get('name', '')}\n{attrs.get('description', '') or attrs.get('description_html', '')}"
        m = stop_re.search(text)
        if m:
            return "stop", f"стоп-слово «{m.group(0)}»"
    return None


# ---------------------------------------------------------------- main

SKIP_LABELS = {
    "skills": "категория",
    "bids": "ставки",
    "stop": "стоп-слова",
    "seen": "уже отправлен",
    "age": "слишком старый",
    "budget": "без бюджета",
    "status": "статус",
}

TEST_MESSAGE = "Монитор работает ✅"


def test_message():
    ok = send_telegram(env("TG_TOKEN"), env("TG_CHAT_ID"), TEST_MESSAGE)
    if ok:
        log("Test message sent to Telegram")
    else:
        log("ERROR: test message was not delivered, see the Telegram error above")
        sys.exit(1)


def list_skills():
    client = FreelancehuntClient(env("FH_TOKEN"))
    for sid, name in sorted(client.skills(), key=lambda s: s[1].lower()):
        print(f"{sid}\t{name}")


def main():
    if "--list-skills" in sys.argv:
        list_skills()
        return
    if "--test-message" in sys.argv:
        test_message()
        return

    dry_run = "--dry-run" in sys.argv
    fh_token = env("FH_TOKEN")
    tg_token = chat_id = None
    if not dry_run:
        tg_token = env("TG_TOKEN")
        chat_id = env("TG_CHAT_ID")

    config = load_json(CONFIG_PATH, {})
    seen_list = [int(x) for x in load_json(SEEN_PATH, [])]
    seen = set(seen_list)

    client = FreelancehuntClient(fh_token)
    skill_ids, skill_matcher = resolve_skill_ids(client, config)
    stop_re = phrase_regex(config.get("stop_words") or [])
    desc_len = int(config.get("description_length", 300))
    now = datetime.now(timezone.utc)
    tz = ZoneInfo(config.get("timezone", "Europe/Kyiv"))

    candidates = []
    total = 0
    skipped = {key: 0 for key in SKIP_LABELS}
    for item in client.projects(skill_ids, int(config.get("max_pages", 3)),
                                int(config.get("max_age_minutes") or 0)):
        total += 1
        pid = int(item.get("id"))
        name = (item.get("attributes") or {}).get("name", "")
        if pid in seen or any(pid == c[0] for c in candidates):
            skipped["seen"] += 1
            log(f"skip {pid}: уже отправлен | {name}")
            continue
        rejected = check_project(item, config, stop_re, skill_ids, skill_matcher, now)
        if rejected:
            key, detail = rejected
            skipped[key] += 1
            log(f"skip {pid}: {SKIP_LABELS[key]} ({detail}) | {name}")
            continue
        candidates.append((pid, item))

    # oldest first so the newest ends up at the bottom of the chat
    candidates.sort(key=lambda c: parse_dt((c[1].get("attributes") or {}).get("published_at"))
                    or now)

    sent = failed = 0
    for pid, item in candidates:
        text = format_message(item, now, desc_len, tz)
        if dry_run:
            log("----\n" + text)
            continue
        if send_telegram(tg_token, chat_id, text):
            seen_list.append(pid)
            seen.add(pid)
            sent += 1
            time.sleep(1)
        else:
            failed += 1
            log(f"Failed to send project {pid}, will retry next run")

    if not dry_run:
        with open(SEEN_PATH, "w", encoding="utf-8") as f:
            json.dump(seen_list[-SEEN_LIMIT:], f)
            f.write("\n")

    log("")
    log("===== ИТОГ ЗАПУСКА =====")
    log(f"Получено с API:   {total}")
    log(f"Отсеяно всего:    {sum(skipped.values())}")
    for key, label in SKIP_LABELS.items():
        log(f"  - {label + ':':<17} {skipped[key]}")
    log(f"Подходящих:       {len(candidates)}")
    if dry_run:
        log("Отправлено:       0 (dry_run, в Telegram не отправлялось)")
    else:
        log(f"Отправлено:       {sent}")
        if failed:
            log(f"Ошибок отправки:  {failed}")
    if failed:
        sys.exit(1)  # make the run red so delivery problems are visible


if __name__ == "__main__":
    main()
