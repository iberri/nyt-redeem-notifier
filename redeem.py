"""
Full-redeem version of nyt-redeem-notifier.

What changed vs the old version:
- Old: fetched the SPL page, extracted the ezproxy link, and sent it to
  you on Pushbullet. You still had to click, log in to EZproxy, then
  log in / redeem on NYT.
- New: a headless browser (Playwright / Chromium) does the whole chain
  in GitHub Actions:
    1. https://ezproxy.spl.org/login/nyt
       fill Library Card Number (field name "user") + PIN ("pass"), Login
    2. follow the EZproxy -> NYT redirect
    3. if NYT asks for a code, fill it from the redirect URL if present
    4. if NYT asks you to log in, log in with NYT_EMAIL / NYT_PASSWORD
       -- but only if that form actually appears. These are OPTIONAL.
       If you never see a NYT login in your own browser, the script
       will skip this step entirely when no form appears.
    5. click Redeem / Activate / Continue if that button appears
    6. verify on nytimes.com/account, then notify via Pushbullet

Secrets (GitHub Settings > Secrets and variables > Actions):
  SPL_CARD_NUMBER   - Seattle Public Library card number (required)
  SPL_PIN           - Library PIN (required)
  NYT_EMAIL         - Required in practice for the headless run:
                      after clicking REDEEM, NYT redirects to
                      myaccount.nytimes.com/auth/login to activate
                      the gift code. You never see this in your own
                      browser because you are already logged in there.
  NYT_PASSWORD      - Same as NYT_EMAIL.
  PUSHBULLET_TOKEN  - Optional, but recommended: success/failure notice.
                      If unset, the script just logs and exits 0/1.

What is still unknown / fragile:
- The exact EZproxy -> NYT hand-off was not observable without logging
  in. The script therefore handles the cases we *did* observe:
  a code-entry page, a NYT login page, and a Redeem/Activate button,
  in a loop, and dumps a screenshot + page text on failure so you can
  see what actually appeared. Run it once with workflow_dispatch and
  check the debug artifact before trusting the schedule.
- NYT may at any point add a CAPTCHA / bot check. No headless script
  can reliably pass that, and this script does not try to evade one.
  If that happens it will fail, save debug output, and notify you.

Never print secrets. The card number is only ever logged as ****1234.
"""

import os
import re
import sys
from pathlib import Path

import requests

DEBUG_DIR = Path("debug")
DEBUG_DIR.mkdir(exist_ok=True)

EZPROXY_URL = "https://ezproxy.spl.org/login/nyt"
NYT_ACCOUNT_URL = "https://www.nytimes.com/account"

# Button / prompt text we will try, in order, on NYT pages.
REDEEM_PATTERNS = [
    "redeem",
    "activate",
    "get access",
    "continue",
    "claim",
]
SUCCESS_PHRASES = [
    "all access",
    "72-hour",
    "72 hours",
    "72 hour",
    "your pass",
    "access activated",
    "enjoy unlimited access",
]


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
        return
    data = {
        "type": "link" if url else "note",
        "title": title,
        "body": body,
    }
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
    except Exception as e:  # notification failure must not mask the real result
        print(f"Warning: Pushbullet failed: {e}")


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


def click_button(page, patterns):
    """Click the first visible button/link matching any pattern. Returns text or None."""
    for pattern in patterns:
        try:
            btn = page.get_by_role(
                "button", name=re.compile(pattern, re.I)
            ).first
            if btn.is_visible():
                text = (btn.inner_text() or pattern).strip()
                print(f"Clicking button: {text!r}")
                btn.click(timeout=10000)
                page.wait_for_timeout(3000)
                return text
        except Exception:
            pass
        try:
            link = page.get_by_role(
                "link", name=re.compile(pattern, re.I)
            ).first
            if link.is_visible():
                text = (link.inner_text() or pattern).strip()
                print(f"Clicking link: {text!r}")
                link.click(timeout=10000)
                page.wait_for_timeout(3000)
                return text
        except Exception:
            pass
    return None


def fill_nyt_login(page, email, password):
    """If this is a NYT login page, fill and submit it.

    Job 141687269202 showed why the old version missed this:
    after clicking REDEEM, NYT redirects to
    myaccount.nytimes.com/auth/login?...redirect_uri=.../activate-access/...
    The form there loads via JS, so checking inner_text() once
    immediately after navigation misses it. Wait for the email
    field instead, and treat the auth/login URL itself as a login
    page even if the body text has not loaded yet.
    """
    is_auth_page = "myaccount.nytimes.com/auth/login" in page.url
    try:
        body = page.inner_text("body").lower()
    except Exception:
        body = ""
    if not is_auth_page and "log in" not in body and "sign in" not in body and "email" not in body:
        return False

    # Wait for the form to actually render.
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(3000)

    email_box = page.locator(
        'input[type="email"], input[name="email"], '
        'input[autocomplete="username"], input[placeholder*="Email" i]'
    ).first
    try:
        email_box.wait_for(state="visible", timeout=20000)
    except Exception:
        print("NYT login page, but no email field became visible in 20s.")
        print(f"Current URL: {page.url}")
        # Diagnostic dump - job #247 showed inner_text() was empty
        # on this page, so the form may be in an iframe, use a
        # different selector, or the page may not have rendered at
        # all in headless Chromium. Log what IS in the DOM so we
        # can pick the right selector next time, instead of guessing.
        try:
            print(f"Page HTML length: {len(page.content())}")
            print(f"Body text length: {len(page.inner_text('body'))}")
            for frame in page.frames:
                print(f"Frame: {frame.url}")
            inputs = page.locator("input").all()
            print(f"Found {len(inputs)} <input> elements on the main page:")
            for inp in inputs:
                try:
                    print(
                        "  input type=%r name=%r id=%r placeholder=%r "
                        "autocomplete=%r visible=%s"
                        % (
                            inp.get_attribute("type"),
                            inp.get_attribute("name"),
                            inp.get_attribute("id"),
                            inp.get_attribute("placeholder"),
                            inp.get_attribute("autocomplete"),
                            inp.is_visible(),
                        )
                    )
                except Exception as e:
                    print(f"  input (could not read attributes): {e}")
            buttons = page.locator("button").all()
            print(f"Found {len(buttons)} <button> elements:")
            for btn in buttons[:20]:
                try:
                    print(f"  button: {btn.inner_text()!r} visible={btn.is_visible()}")
                except Exception:
                    pass
        except Exception as e:
            print(f"Diagnostic dump failed: {e}")
        save_debug(page, "03-login-no-email-field")
        return False

    if not email or not password:
        raise Exception(
            "NYT requires login to activate the gift code, but "
            "NYT_EMAIL / NYT_PASSWORD are not set. Add them in "
            "GitHub Secrets. In your own browser you never see this "
            "because you are already logged in to NYT; the headless "
            "runner has no NYT cookies, so it does ask."
        )
    print("NYT login form found, signing in...")
    email_box.fill(email)
    # NYT is two-step: email first, then Continue, then password.
    click_button(page, ["continue", "log in", "sign in"])
    page.wait_for_timeout(3000)
    pw_box = page.locator(
        'input[type="password"], input[name="password"], '
        'input[autocomplete="current-password"]'
    ).first
    try:
        pw_box.wait_for(state="visible", timeout=20000)
        pw_box.fill(password)
        click_button(page, ["log in", "sign in", "continue"])
        page.wait_for_timeout(5000)
    except Exception as e:
        print(f"Password field did not appear after email step: {e}")
    print(f"After NYT login attempt: {page.url}")
    return True


def main():
    card = env("SPL_CARD_NUMBER")
    pin = env("SPL_PIN")
    # Job 141687269202 proved these ARE needed in the headless run:
    # REDEEM redirects to NYT login to activate the gift code.
    # Eric never sees it in his browser because he is already
    # logged in to NYT there; the runner has no NYT cookies.
    # They are still read as optional here so the script can fail
    # with a clear "add NYT_EMAIL / NYT_PASSWORD" message instead
    # of a generic missing-env error at startup.
    nyt_email = env("NYT_EMAIL", required=False)
    nyt_password = env("NYT_PASSWORD", required=False)

    print(f"Starting full redeem for SPL card {masked_card(card)}")

    # Import here so --check-config / syntax checks don't need Playwright.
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
            # 1. SPL EZproxy login
            print(f"Opening {EZPROXY_URL}")
            page.goto(EZPROXY_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2000)
            save_debug(page, "01-ezproxy")

            # Fields observed live on 2026-11-29:
            #   Library Card Number: input[name="user"]
            #   PIN:                 input[name="pass"]
            #   Button:              "Login"
            page.locator('input[name="user"]').first.fill(card)
            page.locator('input[name="pass"]').first.fill(pin)
            print("Submitting EZproxy login...")
            page.get_by_role("button", name=re.compile("login", re.I)).first.click()
            try:
                page.wait_for_url("**nytimes.com**", timeout=60000)
            except Exception:
                # Either still on EZproxy (bad card/PIN) or NYT took a
                # different path - dump state and fail loudly.
                page.wait_for_timeout(3000)
                save_debug(page, "02-after-ezproxy-login")
                raise Exception(
                    "Did not reach nytimes.com after EZproxy login. "
                    "Check debug/02-after-ezproxy-login - likely a wrong "
                    "card number / PIN, or EZproxy showed an error."
                )
            print(f"Reached NYT: {page.url}")
            save_debug(page, "02-nyt-landing")

            # 2. NYT side: code entry / login / redeem, in a loop.
            #    We do not know the exact hand-off, so handle each
            #    prompt as it appears, up to 6 steps.
            for step in range(6):
                body = page.inner_text("body")
                low = body.lower()
                print(f"--- NYT step {step + 1}: {page.url} ---")

                # 2a. Code-entry page ("Enter code here" + REDEEM).
                #     If EZproxy put a code in the URL, use it.
                if "enter code" in low:
                    code = None
                    m = re.search(r"[?&](?:code|access_code|token)=([^&]+)", page.url)
                    if m:
                        code = m.group(1)
                    if code:
                        print("Filling access code from redirect URL.")
                        page.locator('input[type="text"]').first.fill(code)
                        click_button(page, ["redeem"])
                        continue
                    save_debug(page, "03-code-entry-no-code")
                    raise Exception(
                        "NYT showed a code-entry page but the redirect URL "
                        "had no code in it. See debug/03-code-entry-no-code."
                    )

                # 2b. NYT login, if prompted.
                if fill_nyt_login(page, nyt_email, nyt_password):
                    save_debug(page, f"03-after-nyt-login-{step}")
                    continue

                # 2c. Redeem / Activate button, if present.
                clicked = click_button(page, REDEEM_PATTERNS)
                if clicked:
                    save_debug(page, f"03-after-click-{step}")
                    continue

                # 2d. Nothing left to click - check for success text.
                if any(p in low for p in SUCCESS_PHRASES):
                    print("Success phrase found on NYT page.")
                    break
                print("No code form, login form, or redeem button found on this page.")
                break

            # 3. Verify on the NYT account page.
            #    Per Eric 2026-11-29, an active pass shows just
            #    "All Access" here - no "Library" / "Seattle Public
            #    Library" and no expiry date. So All Access is the
            #    only reliable signal, and the page loads it via JS,
            #    so wait for it instead of checking once after 3s.
            print(f"Verifying at {NYT_ACCOUNT_URL}")
            page.goto(NYT_ACCOUNT_URL, wait_until="domcontentloaded", timeout=60000)
            verified = False
            account_text = ""
            for attempt in range(6):
                page.wait_for_timeout(5000)
                try:
                    account_text = page.inner_text("body").lower()
                except Exception:
                    account_text = ""
                # Also check raw HTML - the text can be in a part
                # of the page inner_text() misses.
                html_text = page.content().lower()
                if "all access" in account_text or "all access" in html_text:
                    verified = True
                    print(f"Verified on attempt {attempt + 1}: 'All Access' found.")
                    break
                print(f"Verification attempt {attempt + 1}: 'All Access' not yet visible, waiting...")
            save_debug(page, "04-account")
            print(f"Account page snippet: {account_text[:500]!r}")
            logged_in = "sign out" in account_text or "log out" in account_text

            if verified:
                print("Verified: NYT account page shows All Access.")
                notify(
                    "NYT 72-Hour Pass renewed",
                    "Your Seattle Public Library NYT pass was redeemed automatically. It should be good for 72 hours.",
                    url="https://www.nytimes.com/account",
                )
                return 0

            # We got through EZproxy + NYT without an error, but the
            # account page did not show the expected success wording.
            # Do NOT claim success - tell Eric to check manually.
            save_debug(page, "04-account-unverified")
            msg = (
                "Redeem flow finished without an error, but the NYT account "
                "page did not show 'All Access', so I "
                "cannot confirm the pass is active. "
                f"Logged-in indicator: {logged_in}. Please check "
                "nytimes.com/account manually."
            )
            print(msg)
            notify("NYT pass: please check", msg, url="https://www.nytimes.com/account")
            return 1

        except Exception as e:
            print(f"An error occurred: {e}")
            try:
                save_debug(page, "99-error")
            except Exception:
                pass
            notify(
                "NYT pass redeem FAILED",
                f"Automatic redeem failed: {e}. Check the GitHub Actions run for the debug screenshots.",
            )
            return 1
        finally:
            browser.close()


if __name__ == "__main__":
    if "--check-config" in sys.argv:
        for name in ["SPL_CARD_NUMBER", "SPL_PIN"]:
            present = bool(os.environ.get(name, "").strip())
            print(f"{name}: {'set' if present else 'MISSING'}")
        for name in ["NYT_EMAIL", "NYT_PASSWORD", "PUSHBULLET_TOKEN"]:
            present = bool(os.environ.get(name, "").strip())
            print(f"{name}: {'set' if present else 'not set (optional)'}")
        sys.exit(0)
    sys.exit(main())
