#!/usr/bin/env python3
"""
Yad2 car watcher - checks a Yad2 search and sends only NEW listings to Telegram.

Usage:
  python yad2_watcher.py            # one check (GitHub Actions runs this)
  python yad2_watcher.py --dry-run  # print new listings instead of sending
  python yad2_watcher.py --test     # send a Telegram test message

Config comes from environment variables (or a .env file next to the script):
  YAD2_SEARCH_URLS   yad2 search URL(s), several separated by | or spaces
  TG_BOT_TOKEN       Telegram bot token
  TG_CHAT_ID         Telegram chat id
  STATE_FILE         listings already seen + price  (default seen.json)
  STREAK_FILE        consecutive problem counter    (default problem_streak.json)
  ALERT_AFTER        problems in a row before alert (default 6)
  STATS_FILE         counters for the daily summary (default daily_stats.json)
  SUMMARY_HOUR       Israel hour after which the daily summary is sent (default 20)
  MAX_PAGES          result pages to read           (default 1)
  BROWSER_CHANNEL    e.g. "chrome" to use an installed Google Chrome
  USER_AGENT         optional UA override (default: let Chrome send its own)
  HEADLESS           "0" to run a real (headful) window - needs a display
                     (e.g. xvfb-run on CI). Default "1" = headless.
"""
import argparse
import html as html_lib
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("yad2")

ITEM_URL = "https://www.yad2.co.il/vehicles/item/{token}"
NEXT_DATA_RE = re.compile(
    r'<script[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S
)
# Patches applied to every page before it runs: hide the automation tells
# (webdriver flag, empty plugin list, SwiftShader WebGL renderer) that bot
# protection looks for. The UA is NOT overridden by default - see _context().
# Real headful Chrome already reports a correct plugin list, languages,
# window.chrome and WebGL renderer - faking those (as the old headless-era
# script did) is itself a bot tell. So we only normalize the one true
# automation signal: navigator.webdriver, which a real browser reports as
# false (not undefined). Set STEALTH_RAW=1 to inject nothing (used to probe
# the untouched fingerprint).
STEALTH_JS = r"""
Object.defineProperty(navigator, 'webdriver', {get: () => false});
// A real user has language fallbacks, not just one; keep it consistent with
// the Accept-Language header set on the context.
Object.defineProperty(navigator, 'languages', {get: () => ['he-IL','he','en-US','en']});
// On a GPU-less CI runner WebGL reports "SwiftShader" (a datacenter tell).
// Mask it with a GPU string consistent with the Linux Chrome UA, on both
// WebGL1 and WebGL2.
try {
  const V = 37445, R = 37446;
  const vendor = 'Google Inc. (Intel)';
  const renderer = 'ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), OpenGL 4.6)';
  for (const C of [self.WebGLRenderingContext, self.WebGL2RenderingContext]) {
    if (!C) continue;
    const gp = C.prototype.getParameter;
    C.prototype.getParameter = function(p){
      if (p === V) return vendor;
      if (p === R) return renderer;
      return gp.call(this, p);
    };
  }
} catch (e) {}
"""

# Reports what the page actually exposes, including any Selenium/automation
# leftovers (cdc_*, __webdriver_*, etc.). Used only when DEBUG_DUMP is set.
FINGERPRINT_JS = r"""
() => {
  let glV = null, glR = null;
  try {
    const gl = document.createElement('canvas').getContext('webgl');
    const dbg = gl && gl.getExtension('WEBGL_debug_renderer_info');
    if (dbg) { glV = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL);
               glR = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL); }
  } catch (e) {}
  const re = /cdc_|\$cdc|webdriver|selenium|driver_|_Selenium|__nightmare|domAutomation|\$chrome_async/i;
  const autoWin = Object.getOwnPropertyNames(window).filter(k => re.test(k));
  const autoDoc = Object.getOwnPropertyNames(document).filter(k => re.test(k));
  return {
    webdriver: navigator.webdriver,
    userAgent: navigator.userAgent,
    languages: navigator.languages,
    plugins: navigator.plugins.length,
    mimeTypes: navigator.mimeTypes.length,
    chrome: typeof window.chrome,
    chromeRuntime: typeof (window.chrome && window.chrome.runtime),
    glVendor: glV,
    glRenderer: glR,
    hardwareConcurrency: navigator.hardwareConcurrency,
    deviceMemory: navigator.deviceMemory,
    automationKeysWindow: autoWin,
    automationKeysDocument: autoDoc,
  };
}
"""
KEEP_DAYS = 60
OLD_AD_DAYS = 2          # a "new" ad created longer ago than this gets a label
ISRAEL = ZoneInfo("Asia/Jerusalem")


class CheckProblem(Exception):
    """The check could not be completed; skip this run and count it."""


class BlockedError(CheckProblem):
    """Yad2 returned a captcha / bot-protection page."""


class EmptyResultError(CheckProblem):
    """Page loaded but no listings were found - likely a yad2 site change."""


# ---------------------------------------------------------------- config
def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def cfg(name: str, default: str | None = None) -> str:
    val = os.environ.get(name, default)
    if val is None:
        sys.exit(f"Missing required env var: {name}")
    return val


# ---------------------------------------------------------------- browser
class Browser:
    """One headless Chrome for the whole run (passes Radware's JS check)."""

    def __init__(self) -> None:
        self._pw = None
        self._ctx = None

    def _context(self):
        if self._ctx is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            headless = os.environ.get("HEADLESS", "1") != "0"
            args = ["--disable-blink-features=AutomationControlled", "--lang=he-IL"]
            if headless:
                args.insert(0, "--headless=new")  # new headless: no "HeadlessChrome" tell
            browser = self._pw.chromium.launch(
                headless=headless,
                channel=os.environ.get("BROWSER_CHANNEL") or None,
                args=args,
            )
            ctx = dict(locale="he-IL", timezone_id="Asia/Jerusalem",
                       viewport={"width": 1366, "height": 900},
                       extra_http_headers={
                           "Accept-Language": "he-IL,he;q=0.9,en-US;q=0.8,en;q=0.7"})
            ua = os.environ.get("USER_AGENT")   # unset by default: let real Chrome
            if ua:                              # send its own UA + matching client
                ctx["user_agent"] = ua          # hints; a mismatch is a bot signal
            self._ctx = browser.new_context(**ctx)
            if not os.environ.get("STEALTH_RAW"):
                self._ctx.add_init_script(STEALTH_JS)
            self._warm_up()
        return self._ctx

    @staticmethod
    def _act_human(page) -> None:
        """Move the mouse, pause and scroll like a person, so Radware's
        behavioural signals look human before we navigate deeper."""
        try:
            for _ in range(random.randint(3, 6)):
                page.mouse.move(random.randint(80, 1280), random.randint(80, 820),
                                steps=random.randint(6, 18))
                page.wait_for_timeout(random.randint(150, 500))
            for _ in range(random.randint(2, 4)):
                page.mouse.wheel(0, random.randint(250, 1100))
                page.wait_for_timeout(random.randint(350, 900))
        except Exception:
            pass

    def _warm_up(self) -> None:
        """Hit the homepage first so Radware's JS challenge runs and stores its
        clearance cookie on the context before we request a deep search URL,
        acting like a person while we're there."""
        try:
            page = self._ctx.new_page()
            try:
                page.goto("https://www.yad2.co.il/",
                          wait_until="domcontentloaded", timeout=60000)
                self._act_human(page)
                page.wait_for_timeout(int(random.uniform(2500, 4500)))
                if os.environ.get("DEBUG_DUMP"):
                    try:
                        fp = page.evaluate(FINGERPRINT_JS)
                        log.info("DEBUG fingerprint:\n%s",
                                 json.dumps(fp, ensure_ascii=False, indent=2))
                    except Exception as e:
                        log.warning("fingerprint probe failed: %s", e)
            finally:
                page.close()
        except Exception as e:
            log.warning("Warm-up navigation failed: %s", e)

    def close(self) -> None:
        try:
            if self._ctx is not None:
                self._ctx.browser.close()
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = self._ctx = None

    def _get_once(self, url: str) -> str:
        page = self._context().new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector("script#__NEXT_DATA__", state="attached", timeout=45000)
            except Exception:
                pass
            html = page.content()
        finally:
            page.close()
        if "__NEXT_DATA__" not in html:
            raise BlockedError(f"Yad2 bot protection blocked {url}")
        return html

    def get(self, url: str, retries: int = 1) -> str:
        """Load url; on a captcha, restart the browser once and retry."""
        for attempt in range(retries + 1):
            try:
                return self._get_once(url)
            except BlockedError:
                if attempt >= retries:
                    raise
                log.warning("Captcha on attempt %d, restarting browser and retrying", attempt + 1)
                self.close()
                time.sleep(random.uniform(20, 40))
        raise BlockedError(url)


# ---------------------------------------------------------------- parsing
def _get(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def extract_items(page_html: str) -> dict[str, dict]:
    """Find every listing object (has 'token' + car fields) inside __NEXT_DATA__."""
    m = NEXT_DATA_RE.search(page_html)
    if not m:
        return {}
    data = json.loads(m.group(1))
    found: dict[str, dict] = {}

    def walk(o):
        if isinstance(o, dict):
            tok = o.get("token")
            if isinstance(tok, str) and ("price" in o or "manufacturer" in o):
                found[tok] = o
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return found


def parse_created(created_at) -> datetime | None:
    """yad2 'createdAt' is Israel local time, e.g. '2026-10-07T17:36:31'."""
    if not isinstance(created_at, str):
        return None
    try:
        return datetime.fromisoformat(created_at[:19]).replace(tzinfo=ISRAEL)
    except ValueError:
        return None


def normalize(token: str, it: dict) -> dict:
    title = " ".join(
        x for x in (
            _get(it, "manufacturer", "text"),
            _get(it, "model", "text"),
            _get(it, "subModel", "text"),
        ) if x
    ) or "רכב"
    price = it.get("price")
    created = parse_created(it.get("createdAt"))
    hid = _get(it, "hand", "id")
    # "text" is already a full label ("יד ראשונה"), so it is shown as-is;
    # fall back to "יד <n>" only when no text is present.
    hand = _get(it, "hand", "text") or (f"יד {hid}" if hid else None)
    year = _get(it, "vehicleDates", "yearOfProduction")
    month = _get(it, "vehicleDates", "monthOfProduction", "id")
    # The feed has no on-road date, only production month/year.
    production = f"ייצור {month}/{year}" if year and month else (
        f"ייצור {year}" if year else None)
    return {
        "token": token,
        "title": title,
        "year": year,
        "production": production,
        "km": it.get("km"),   # not in the feed; filled from the item page later
        "test": None,         # next-test date, filled from the item page
        "on_road": None,      # on-road date, filled from the item page
        "hand": hand,
        "price_value": price if isinstance(price, (int, float)) else None,
        "price": f"₪{price:,}" if isinstance(price, (int, float)) else "לא צוין",
        "area": _get(it, "address", "area", "text") or _get(it, "address", "city", "text"),
        "url": ITEM_URL.format(token=token),
        "created": created,
        "published": created.strftime("%d/%m/%Y %H:%M") if created else None,
    }


ONROAD_RE = re.compile(r"עליי?ה\s*לכביש\s*(\d{1,2}/\d{2,4})")


def extract_detail(item_html: str) -> dict:
    """From a listing's own page: mileage, next-test date, on-road date.
    km and test come from structured fields; on-road only from the free-text
    description (yad2 has no structured field for it), so it may be missing."""
    m = NEXT_DATA_RE.search(item_html)
    if not m:
        return {}
    data = json.loads(m.group(1))
    obj = None
    for q in _get(data, "props", "pageProps", "dehydratedState", "queries") or []:
        d = _get(q, "state", "data")
        if isinstance(d, dict) and "km" in d:
            obj = d
            break
    if obj is None:
        return {}
    km = obj.get("km")
    test = None
    test_raw = _get(obj, "vehicleDates", "testDate")
    if isinstance(test_raw, str):
        try:
            test = datetime.fromisoformat(test_raw[:19]).strftime("%m/%Y")
        except ValueError:
            pass
    desc = obj.get("description") or _get(obj, "metaData", "description") or ""
    mo = ONROAD_RE.search(desc)
    return {
        "km": km if isinstance(km, int) else None,
        "test": test,
        "on_road": mo.group(1) if mo else None,
    }


def add_detail(browser: Browser, c: dict) -> None:
    """Fetch one listing's page and fill in km / test / on-road (best-effort);
    a blocked or failed detail page just leaves those fields empty."""
    try:
        html = browser.get(ITEM_URL.format(token=c["token"]))
    except Exception as e:
        log.warning("Detail fetch failed for %s: %s", c["token"], e)
        return
    d = extract_detail(html)
    if d.get("km") is not None:
        c["km"] = d["km"]
    c["test"] = d.get("test")
    c["on_road"] = d.get("on_road")
    time.sleep(random.uniform(2, 5))  # be polite between page loads


def with_page(url: str, page: int) -> str:
    if page == 1:
        return url
    url = re.sub(r"([?&])page=\d+&?", r"\1", url).rstrip("?&")
    return f"{url}{'&' if '?' in url else '?'}page={page}"


def search(browser: Browser, url: str, max_pages: int) -> dict[str, dict]:
    results: dict[str, dict] = {}
    for page in range(1, max_pages + 1):
        try:
            html = browser.get(with_page(url, page))
        except BlockedError:
            if page == 1:
                raise
            log.warning("Page %d blocked; using the %d listings already found", page, len(results))
            break
        items = extract_items(html)
        log.info("Page %d: %d listings", page, len(items))
        if page == 1 and not items:
            raise EmptyResultError(f"Page loaded but no listings found for {url}")
        new_on_page = {k: v for k, v in items.items() if k not in results}
        if not new_on_page:
            break
        results.update(new_on_page)
        time.sleep(random.uniform(3, 7))  # be polite
    return {t: normalize(t, it) for t, it in results.items()}


# ---------------------------------------------------------------- state
def load_json(path: Path):
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def load_state(path: Path) -> dict[str, dict] | None:
    """seen.json: {listing id: {"first_seen": iso time, "price": last price}}.
    Older files stored only the time; those entries get price None."""
    raw = load_json(path)
    if raw is None:
        return None
    return {k: (v if isinstance(v, dict) else {"first_seen": v, "price": None})
            for k, v in raw.items()}


def save_state(path: Path, state: dict[str, dict], keep: set[str] = frozenset()) -> None:
    """Drop entries first seen more than KEEP_DAYS ago, but never ones still on
    yad2 (keep), so they aren't re-sent."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    write_json(path, {k: v for k, v in state.items()
                      if v["first_seen"] >= cutoff or k in keep})


# ---------------------------------------------------------------- telegram
def tg_api(method: str, retries: int = 2, **params) -> dict:
    """Call the Telegram Bot API, waiting and retrying on rate limits."""
    url = f"https://api.telegram.org/bot{cfg('TG_BOT_TOKEN')}/{method}"
    for attempt in range(retries + 1):
        try:
            data = requests.post(url, json=params, timeout=30).json()
        except (requests.RequestException, ValueError) as e:
            if attempt >= retries:
                raise RuntimeError(f"Telegram {method} failed: {e}") from e
            time.sleep(5)
            continue
        if data.get("ok"):
            return data
        retry_after = _get(data, "parameters", "retry_after")
        if data.get("error_code") == 429 and retry_after and attempt < retries:
            log.warning("Telegram rate limit, waiting %ss", retry_after)
            time.sleep(int(retry_after) + 1)
            continue
        raise RuntimeError(f"Telegram {method} failed: {data}")
    raise RuntimeError(f"Telegram {method} failed")


def send_message(text: str) -> None:
    tg_api("sendMessage", chat_id=cfg("TG_CHAT_ID"), text=text,
           parse_mode="HTML", disable_web_page_preview=False)


def format_listing(c: dict, old_price: int | None = None) -> str:
    details = " · ".join(str(x) for x in (
        c.get("production") or c["year"],
        f'{c["km"]:,} ק"מ' if isinstance(c["km"], int) else None,
        c["hand"],
        f'עלייה {c["on_road"]}' if c.get("on_road") else None,
        f'טסט עד {c["test"]}' if c.get("test") else None,
        c["area"],
    ) if x)
    published = f"\n🕒 פורסם: {c['published']}" if c.get("published") else ""
    if old_price is not None:  # price drop on a car already sent
        head = (f"🔻 <b>ירידת מחיר</b> של ₪{old_price - c['price_value']:,} "
                f"(היה ₪{old_price:,})\n")
    else:
        head = ""
        age = ad_age_days(c)
        if age is not None and age >= OLD_AD_DAYS:
            head = f"📥 מודעה ישנה שנכנסה לחיפוש (פורסמה לפני {age} ימים)\n"
    return (f"{head}🚗 <b>{html_lib.escape(c['title'])}</b>\n💰 {c['price']}\n"
            f"{html_lib.escape(details)}{published}\n{c['url']}")


def ad_age_days(c: dict) -> int | None:
    if not c.get("created"):
        return None
    return (datetime.now(ISRAEL) - c["created"]).days


# ---------------------------------------------------------------- main
def run_once(dry_run: bool) -> tuple[int, int, int]:
    """One check. Returns (new listings, price drops, listings on yad2)."""
    urls = [u for u in re.split(r"[\s|]+", cfg("YAD2_SEARCH_URLS")) if u]
    state_path = Path(cfg("STATE_FILE", "seen.json"))
    max_pages = int(cfg("MAX_PAGES", "1"))

    browser = Browser()
    try:
        current: dict[str, dict] = {}
        for url in urls:
            current.update(search(browser, url, max_pages))
        log.info("Found %d listings in total", len(current))

        state = load_state(state_path)
        now = datetime.now(timezone.utc).isoformat()

        if state is None:  # first run: remember everything, just confirm it works
            if not dry_run:
                send_message(f"✅ מעקב יד2 פעיל. {len(current)} מודעות קיימות נשמרו - "
                             f"תקבל הודעה רק על מודעות חדשות.")
            save_state(state_path, {t: {"first_seen": now, "price": c["price_value"]}
                                    for t, c in current.items()})
            log.info("First run - seeded %d listings", len(current))
            return 0, 0, len(current)

        new, drops, changed = [], [], False
        for t, c in current.items():
            if t not in state:
                new.append(c)
                continue
            old = state[t]["price"]
            cur = c["price_value"]
            if old is not None and cur is not None and cur < old:
                drops.append((c, old))
            elif cur is not None and cur != old:
                state[t]["price"] = cur  # price went up (or wasn't stored): just remember
                changed = True

        # Only the listings we're about to send need km / test / on-road, and
        # those come from each listing's own page - fetch while the browser is up.
        for c in new:
            add_detail(browser, c)
        for c, _ in drops:
            add_detail(browser, c)
    finally:
        browser.close()

    if not new and not drops:
        log.info("No new listings or price drops")
        if changed:
            save_state(state_path, state, keep=set(current))
        return 0, 0, len(current)

    if dry_run:
        for c in new:
            print(f"NEW  {c['title']} | {c['price']} | km={c['km']} | "
                  f"עלייה={c.get('on_road')} | טסט={c.get('test')} | {c['url']}")
        for c, old in drops:
            print(f"DROP {c['title']} | ₪{old:,} -> {c['price']} | km={c['km']} | {c['url']}")
        return len(new), len(drops), len(current)

    parts = []
    if new:
        parts.append(f"🚗 {len(new)} מודעות חדשות")
    if drops:
        parts.append(f"🔻 {len(drops)} ירידות מחיר")
    send_message("<b>יד2: " + " · ".join(parts) + "</b>")
    try:
        # Each car is marked right after its own message, so a Telegram failure
        # midway never causes duplicates on the next run.
        for c in new:  # one message per car -> link preview with photo
            send_message(format_listing(c))
            state[c["token"]] = {"first_seen": now, "price": c["price_value"]}
            time.sleep(1)
        for c, old in drops:
            send_message(format_listing(c, old_price=old))
            state[c["token"]]["price"] = c["price_value"]
            time.sleep(1)
    finally:
        save_state(state_path, state, keep=set(current))
    log.info("Sent %d new listings and %d price drops", len(new), len(drops))
    return len(new), len(drops), len(current)


def track_problems(problem: CheckProblem | None) -> None:
    """Count skipped runs in a row; alert on Telegram once it reaches ALERT_AFTER."""
    path = Path(cfg("STREAK_FILE", "problem_streak.json"))
    if problem is None:
        if path.exists():
            path.unlink()
        return
    streak = (load_json(path) or {}).get("count", 0) + 1
    write_json(path, {"count": streak, "last": type(problem).__name__})
    log.warning("%s - skipped (%d problem run(s) in a row)", problem, streak)
    alert_after = int(cfg("ALERT_AFTER", "6"))
    # Alert at the threshold, then again every ALERT_AFTER runs while it stays
    # broken - so a persistent block keeps reminding you instead of going silent
    # after one message (the old "!=" fired exactly once, ever).
    if streak < alert_after or (streak - alert_after) % alert_after != 0:
        return
    if isinstance(problem, EmptyResultError):
        text = (f"⚠️ יד2 נטען אבל לא נמצאו מודעות {streak} פעמים ברצף. "
                "ייתכן שהאתר השתנה ויש לעדכן את המעקב.")
    else:
        text = f"⚠️ יד2 חוסם את הבדיקה כבר {streak} פעמים ברצף. ייתכן שצריך לבדוק את המעקב."
    try:
        send_message(text)
    except Exception:
        log.exception("Could not send problem alert")


def daily_summary(result: tuple[int, int, int] | None, dry_run: bool) -> None:
    """Count every check and, once a day after SUMMARY_HOUR (Israel time), send a
    short "still running" summary of everything since the previous summary."""
    path = Path(cfg("STATS_FILE", "daily_stats.json"))
    st = load_json(path) or {"checks": 0, "blocked": 0, "new": 0, "drops": 0}
    st["checks"] += 1
    if result is None:
        st["blocked"] += 1
    else:
        st["new"] += result[0]
        st["drops"] += result[1]
        st["tracked"] = result[2]

    now = datetime.now(ISRAEL)
    today = now.date().isoformat()
    if dry_run or now.hour < int(cfg("SUMMARY_HOUR", "20")) or st.get("last_summary") == today:
        write_json(path, st)
        return

    ok = st["checks"] - st["blocked"]
    icon = "✅" if ok else "⚠️"
    lines = [f"{icon} <b>יד2: סיכום יומי</b>",
             f"בדיקות: {st['checks']} ({ok} הצליחו, {st['blocked']} נחסמו)",
             f"מודעות חדשות: {st['new']} · ירידות מחיר: {st['drops']}"]
    if st.get("tracked") is not None:
        lines.append(f"מודעות בחיפוש כרגע: {st['tracked']}")
    if not ok:
        lines.append("כל הבדיקות נחסמו - המעקב ינסה שוב בשעה הבאה.")
    try:
        send_message("\n".join(lines))
    except Exception:
        log.exception("Could not send daily summary")
        write_json(path, st)  # keep counting, try again next run
        return
    write_json(path, {"checks": 0, "blocked": 0, "new": 0, "drops": 0,
                      "tracked": st.get("tracked"), "last_summary": today})


def main() -> None:
    load_dotenv(Path(__file__).with_name(".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--test", action="store_true")
    args = p.parse_args()

    if args.test:
        send_message("✅ Yad2 watcher can reach you on Telegram!")
        print("Test message sent.")
        return

    try:
        result = run_once(args.dry_run)
    except CheckProblem as e:
        # A skipped check loses nothing: the next run compares against seen.json.
        track_problems(e)
        daily_summary(None, args.dry_run)
        return
    track_problems(None)
    daily_summary(result, args.dry_run)


if __name__ == "__main__":
    main()
