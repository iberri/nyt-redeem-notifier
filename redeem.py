"""
Hybrid NYT redeem - EZproxy in GitHub Actions, one click by Eric.

Why hybrid?
- EZproxy login works reliably from GitHub Actions.
- After EZproxy, NYT redirects to:
    nytimes.com/subscription/redeem/all-access
      ?campaignId=8YKHL&gift_code=<code>
- Clicking REDEEM there sends the headless runner to
  myaccount.nytimes.com/auth/login, where NYT serves a Datadome
  CAPTCHA (geo.captcha-delivery.com) instead of a login form:
  Page HTML 1756 bytes, Body text 0, 0 inputs, 0 buttons.
  There is no form to fill, and evading a CAPTCHA is not an option.
- In Eric's own browser, on his home IP and already logged in to
  NYT, that CAPTCHA does not appear, and the activate link works.

So this script does ONLY the part that works headlessly:
  1. Log in to SPL EZproxy with card + PIN.
  2. Follow the redirect and extract gift_code (+ campaignId).
  3. Build the activate link and send it via Pushbullet.
  4. Eric clicks it once in his own browser to activate the
     72-hour pass. No NYT login in the runner, no CAPTCHA attempt.

Secrets (GitHub Settings > Secrets and variables > Actions):
  SPL_CARD_NUMBER   - Seattle Public Library card number (required)
  SPL_PIN           - Library PIN (required)
  PUSHBULLET_TOKEN  - Required for this version: it is how the
                      activate link reaches Eric.
No NYT_EMAIL / NYT_PASSWORD are needed or used.

Exit codes: 0 = activate link sent, 1 = EZproxy failed or no
gift_code was found (Pushbullet failure notice sent if possible).
"""

import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

DEBUG_DIR = Path("debug")
DEBUG_DIR.mkdir(exist_ok=True)

EZPROXY_URL = "https://ezproxy.spl.org/login/nyt"


def env(name, required=True):
    value = os.environ.get(name, "").strip()
    if required and not value:
        print(f"Error: {name} is not set. Add it in GitHub Secrets.")
        sys.exit(1)
    return value


def masked_card(card):
    return "****" + card[-4:] if len(card) >= 4 else "****"


def notify(title, body, url=None):
    token = os.environ.get("PUSHBULLET_TOKEN", "").strip()
    if not token:
        print("PUSHBULLET_TOKEN not set, skipping notification.")
        return False
    data = {"type": "link" if url else "note", "title": title, "body": body}
    if url:
        data["url"] = url
    try:
        r = requests.post(
            "https://api.pushbullet.com/v2/pushes",
            headers={"Access-Token": token, "Content-Type": "application/json"},
            json=data,
            timeout=30,
        )
        r.raise_for_status()
        print("Pushbullet notification sent.")
        return True
    except Exception as e:
        print(f"Warning: Pushbullet failed: {e}")
        return False


def save_debug(page, name):
    try:
        page.screenshot(path=str(DEBUG_DIR / f"{name}.png"), full_page=True)
    except Exception as e:
        print(f"Could not save screenshot {name}: {e}")
    try:
        (DEBUG_DIR / f"{name}.html").write_text(page.content(), encoding="utf-8")
        (DEBUG_DIR / f"{name}.txt").write_text(
            f"URL: {page.url}\nTitle: {page.title()}\n\n{page.inner_text('body')[:8000]}",
            encoding="utf-8",
        )
    except Exception as e:
        print(f"Could not save page dump {name}: {e}")
    print(f"Debug saved: {name}  URL={page.url}  Title={page.title()!r}")


def extract_gift_code(url, html=""):
    """Extract gift_code and campaignId from the NYT redirect URL."""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    code = (qs.get("gift_code") or [None])[0]
    campaign = (qs.get("campaignId") or [None])[0]
    if not code:
        # Fallback: code may be in the page HTML / a redirect_uri.
        m = re.search(r"access_code(?:%3D|=)([A-Za-z0-9]+)", url + html)
        if m:
            code = m.group(1)
        m2 = re.search(r"campaignId(?:%3D|=)([A-Za-z0-9]+)", url + html)
        if m2:
            campaign = m2.group(1)
    return code, campaign


def build_activate_link(code, campaign=None):
    # This is the URL NYT itself uses after login, from the
    # redirect_uri observed in job #247:
    # /activate-access/access-code?access_code=<code>
    #   &source=access_code_redemption_lp:all_access
    #   &campaignId=<campaign>
    link = (
        "https://www.nytimes.com/activate-access/access-code"
        f"?access_code={code}"
        "&source=access_code_redemption_lp:all_access"
    )
    if campaign:
        link += f"&campaignId={campaign}"
    return link


def main():
    card = env("SPL_CARD_NUMBER")
    pin = env("SPL_PIN")
    env("PUSHBULLET_TOKEN")  # required for hybrid: the link is the product

    print(f"Starting hybrid redeem for SPL card {masked_card(card)}")

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        try:
            # 1. SPL EZproxy login. Fields observed live:
            #    Library Card Number: input[name="user"]
            #    PIN:                 input[name="pass"]
            #    Button:              "Login"
            print(f"Opening {EZPROXY_URL}")
            page.goto(EZPROXY_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2000)
            save_debug(page, "01-ezproxy")

            page.locator('input[name="user"]').first.fill(card)
            page.locator('input[name="pass"]').first.fill(pin)
            print("Submitting EZproxy login...")
            page.get_by_role("button", name=re.compile("login", re.I)).first.click()
            try:
                page.wait_for_url("**nytimes.com**", timeout=60000)
            except Exception:
                page.wait_for_timeout(3000)
                save_debug(page, "02-after-ezproxy-login")
                raise Exception(
                    "Did not reach nytimes.com after EZproxy login. "
                    "Check debug/02-after-ezproxy-login - likely a wrong "
                    "card number / PIN, or EZproxy showed an error."
                )
            print(f"Reached NYT: {page.url}")
            save_debug(page, "02-nyt-landing")

            # 2. Extract the gift code. Do NOT click REDEEM - that
            #    is what sends the runner to the CAPTCHA login page.
            code, campaign = extract_gift_code(page.url, page.content())
            if not code:
                save_debug(page, "02-no-gift-code")
                raise Exception(
                    "Reached NYT after EZproxy, but no gift_code was "
                    "in the redirect URL. See debug/02-no-gift-code."
                )
            print(f"Found gift_code: {code[:4]}...{code[-4:]}  campaignId={campaign}")

            activate_link = build_activate_link(code, campaign)
            print(f"Activate link: {activate_link}")

            # 3. Send the one-click link to Eric.
            notify(
                "NYT 72-Hour Pass - click to activate",
                "Your Seattle Public Library NYT pass is ready. "
                "Click the link to activate it in your browser - "
                "you are already logged in to NYT there, so it "
                "should activate without another login. Good for 72 hours.",
                url=activate_link,
            )
            print("Hybrid redeem complete: EZproxy done, activate link sent.")
            return 0

        except Exception as e:
            print(f"An error occurred: {e}")
            try:
                save_debug(page, "99-error")
            except Exception:
                pass
            notify(
                "NYT pass redeem FAILED",
                f"Hybrid redeem failed: {e}. Check the GitHub Actions "
                "run for the debug screenshots, or redeem manually "
                "via the library site.",
            )
            return 1
        finally:
            browser.close()


if __name__ == "__main__":
    if "--check-config" in sys.argv:
        for name in ["SPL_CARD_NUMBER", "SPL_PIN", "PUSHBULLET_TOKEN"]:
            present = bool(os.environ.get(name, "").strip())
            print(f"{name}: {'set' if present else 'MISSING'}")
        print("NYT_EMAIL / NYT_PASSWORD: not needed for hybrid version")
        sys.exit(0)
    sys.exit(main())
