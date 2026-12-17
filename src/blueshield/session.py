"""Signing in to the Blue Shield of California provider portal.

One login, shared by every bot that needs the portal: the submissions flow
(SympliSend hand-off), and the EOB bot (claim status + Check/EFT details). It
used to be written out inline inside `blueshield_submissions`, and a second,
older copy still lives inside the `test_blueshield_login` debug task. A third
copy for the EOB bot was the point of no return, so the working one was lifted
here verbatim — the body below is the `blueshield_submissions` block as it
stood, with the handler's bare `return`s turned into `return False`.

The sequence: cookie banner, persistent-session shortcut, username/password
typed at human pace, PingFederate SSO pass-throughs, e-mail MFA via the
practice Gmail, and the "trust this device" interstitial.
"""
import random
import time
from urllib.parse import urlparse

from src.utils.logger import get_logger

logger = get_logger(__name__)

CLAIM_STATUS_URL = "https://www.blueshieldca.com/providerwebapp/claims/claimStatus"


def _past_mfa(page) -> bool:
    """True once the 2-step screen is no longer showing — the code was typed,
    by the bot or by a person watching over the VNC."""
    try:
        if 'providerwebapp' in urlparse(page.url).path:
            return True
        text = page.inner_text('body').lower()
        return not any(kw in text for kw in ('2-step', 'verification code', 'enter that code'))
    except Exception:
        return False


LOGIN_FIELDS = 'input[name="pf.username"], input#username, input[placeholder="Username"], input[type="password"], input[name="pf.pass"]'
APP_READY = 'mat-select, [role="combobox"]'


def where_is(page, wait_s=0.0):
    """What is on the screen → 'app' (the portal itself: a providerwebapp
    page that has drawn its form), 'login' (the sign-in form, its fields
    shown) or 'other' (neither — a landing page, a pass-through, a page
    still loading). With `wait_s`, waits that long for one of the first two.

    The address alone does not say "signed in": with its session gone the
    portal still answers at …/providerwebapp/… for a moment before it
    sends the browser away (2026-12-17: "LOGIN SUCCESS", and then no
    search form for any claim)."""
    deadline = time.time() + wait_s
    while True:
        try:
            for el in page.query_selector_all(LOGIN_FIELDS):
                if el.is_visible():
                    return 'login'
            if 'providerwebapp' in urlparse(page.url).path and page.query_selector(APP_READY) is not None:
                return 'app'
        except Exception:
            pass
        if time.time() >= deadline:
            return 'other'
        time.sleep(0.4)


def _named(page):
    """The page's title and its address without the query — for the journal."""
    try:
        u = urlparse(page.url)
        return f"{page.title()[:50]} | {u.netloc}{u.path}"[:140]
    except Exception:
        return '?'


def _to_the_sign_in(page, target_url):
    """Neither the portal nor the sign-in form is on the screen: get to one
    of them WITHOUT sending any form. The portal's address once more; then
    the landing page's own "Log in" link, which leads to the sign-in form.
    Returns where_is()."""
    logger.info(f"Neither the portal nor the sign-in form: {_named(page)} — opening the portal's address again")
    try:
        page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass
    state = where_is(page, wait_s=20)
    if state != 'other':
        return state
    for label in ('Log in', 'Login', 'Sign in'):
        try:
            link = page.locator('a, button').filter(has_text=label).first
            if link.count() and link.is_visible():
                logger.info(f"Following the page's own '{label}' link")
                link.click(timeout=5000)
                state = where_is(page, wait_s=25)
                if state != 'other':
                    return state
        except Exception:
            continue
    return 'other'


def login_to_provider_portal(page, aws_client) -> bool:
    """Leave `page` inside the portal (a `providerwebapp` path), or return False.

    Never raises for a login failure; the caller decides whether to abort.
    """
    creds = aws_client.get_secret("blueshield_credentials")
    gmail_creds = aws_client.get_secret("gmail_credentials")

    # ─── Login to Blue Shield Portal ───
    target_url = "https://www.blueshieldca.com/providerwebapp/claims/claimStatus"
    logger.info(f"Navigating to: {target_url}")
    page.goto(target_url, wait_until="domcontentloaded", timeout=60000)

    # Ready when the login form or the portal itself is on screen — not
    # networkidle, which the portal's long-polling kept from ever arriving
    # (20 s spent on every run even with the session already open).
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            if page.query_selector('input[type="password"], input[name*="user" i], mat-select, [role="combobox"]') is not None \
                    or 'claimStatus' in page.url and 'login' not in page.url.lower() and page.query_selector('table, mat-select'):
                break
        except Exception:
            pass
        time.sleep(0.3)
    time.sleep(0.5)

    # Dismiss cookie consent
    try:
        cookie_btn = page.query_selector('button:has-text("Continue"), button:has-text("Accept"), button:has-text("OK")')
        if cookie_btn and cookie_btn.is_visible():
            cookie_btn.click()
            time.sleep(1)
    except Exception:
        pass

    # Where the browser landed: inside the portal (a session from an
    # earlier run), on the sign-in form, or on neither. On neither, nothing
    # is typed and NO FORM IS SENT — a form sent without credentials is a
    # failed sign-in on an account every bot shares (2026-12-17).
    state = where_is(page, wait_s=8)
    if state == 'other':
        state = _to_the_sign_in(page, target_url)
    if state == 'other':
        logger.error(f"❌ Neither the portal nor its sign-in form came up ({_named(page)}) — nothing was typed or sent")
        return False
    is_on_portal = state == 'app'

    if is_on_portal:
        logger.info("🎉 Already logged in via persistent session!")
    else:
        logger.info(f"Login required. Page: {page.title()}")

        # Wait for login form
        try:
            page.wait_for_selector(
                'input[name="pf.username"], input#username, '
                'input[placeholder="Username"], input[placeholder="Password"]',
                state='visible', timeout=30000
            )
        except Exception:
            pass
        time.sleep(random.uniform(1.0, 2.0))

        # Dismiss cookie banner again
        try:
            cookie_btn = page.query_selector('button:has-text("Continue"), button:has-text("Accept")')
            if cookie_btn and cookie_btn.is_visible():
                cookie_btn.click()
                time.sleep(1)
        except Exception:
            pass

        # Enter username
        username_field = (
            page.query_selector('input[name="pf.username"]') or
            page.query_selector('input#username') or
            page.query_selector('input[placeholder="Username"]')
        )
        if username_field:
            username_field.click()
            time.sleep(0.2)
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            time.sleep(random.uniform(0.3, 0.8))
            for char in creds['username']:
                page.keyboard.type(char, delay=random.uniform(40, 120))
            logger.info("✅ Username entered")
        else:
            logger.error("❌ Username field not found")

        time.sleep(random.uniform(0.5, 1.2))

        # Enter password
        password_field = (
            page.query_selector('input[type="password"]') or
            page.query_selector('input[name="pf.pass"]')
        )
        if not username_field or not password_field:
            # Never send the form without both typed.
            logger.error("❌ The sign-in form is incomplete — nothing was sent")
            return False
        if password_field:
            password_field.click()
            time.sleep(0.2)
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            time.sleep(random.uniform(0.3, 0.7))
            for char in creds['password']:
                page.keyboard.type(char, delay=random.uniform(40, 100))
            logger.info("✅ Password entered")
        else:
            logger.error("❌ Password field not found")

        time.sleep(random.uniform(0.8, 2.0))

        # Submit login
        try:
            page.click('button:has-text("Log in")', timeout=3000)
            logger.info("✅ Clicked 'Log in'")
        except Exception:
            try:
                page.click('button:has-text("Sign in"), input[type="submit"]', timeout=3000)
                logger.info("✅ Clicked Sign In")
            except Exception:
                page.evaluate('''() => {
                    const form = document.querySelector('form');
                    if (form) {
                        const okField = document.querySelector('input[name="pf.ok"]');
                        if (okField) okField.value = "clicked";
                        HTMLFormElement.prototype.submit.call(form);
                    }
                }''')
                logger.info("✅ Form submitted (fallback)")
        time.sleep(random.uniform(2, 4))

        # Handle SSO redirects
        for sso_attempt in range(8):
            current_url = page.url
            if 'providerwebapp' in urlparse(current_url).path:
                logger.info("🎉 Reached portal after SSO!")
                break
            page_text = page.inner_text('body').lower()
            if '2-step' in page_text or 'authentication method' in page_text or 'email at' in page_text:
                logger.info("🔐 MFA page detected")
                break

            has_login_form = page.query_selector('input[name="pf.username"], input#username')
            if has_login_form and has_login_form.is_visible():
                try:
                    page.click('button:has-text("Sign in")', timeout=3000)
                except Exception:
                    page.keyboard.press('Enter')
                time.sleep(random.uniform(2, 4))
                continue

            if page.title() == 'Sign On' or 'authorization.ping' in current_url:
                page.evaluate('''() => {
                    const form = document.querySelector('form');
                    if (form) {
                        const okField = document.querySelector('input[name="pf.ok"]');
                        if (okField) okField.value = "clicked";
                        HTMLFormElement.prototype.submit.call(form);
                    }
                }''')
                time.sleep(random.uniform(2, 4))
                continue
            break

        # Handle MFA if needed
        page_text = page.inner_text('body').lower()
        if '2-step' in page_text or 'authentication method' in page_text or 'email at' in page_text:
            logger.info("🔐 MFA required")
            time.sleep(random.uniform(1.0, 2.0))

            try:
                page.click('text=Email at', timeout=5000)
                logger.info("✅ Selected Email method")
            except Exception:
                radio = page.query_selector('input[type="radio"]')
                if radio:
                    radio.click()

            time.sleep(random.uniform(0.5, 1.5))

            from src.utils.gmail_mfa import clear_old_mfa_emails, fetch_mfa_code
            clear_old_mfa_emails(gmail_creds['email'], gmail_creds['app_password'])

            # Only a code typed AFTER this moment counts as an answer to this
            # login; see src/utils/mfa_relay.py.
            from src.utils.mfa_relay import now_iso, wait_for_manual_code
            code_requested_at = now_iso()
            try:
                page.click('text=Send code', timeout=5000)
                logger.info("✅ Clicked 'Send code'")
            except Exception:
                page.evaluate('() => { const f = document.querySelector("form"); if (f) HTMLFormElement.prototype.submit.call(f); }')

            time.sleep(3)

            mfa_code = fetch_mfa_code(
                gmail_user=gmail_creds['email'],
                gmail_app_password=gmail_creds['app_password'],
                max_wait_seconds=90,
                poll_interval=3
            )

            if not mfa_code:
                # Gmail had its chance (an expired app password reads as
                # AUTHENTICATIONFAILED and yields nothing). The operator can
                # type the code into the dashboard's 🔐 MFA code box instead.
                logger.warning("⌛ No code from Gmail — waiting up to 4 minutes for one typed "
                               "into the dashboard (🔐 MFA code box on any bot tab), or for the "
                               "2-step to be completed by hand on the bot's screen (noVNC)")
                mfa_code = wait_for_manual_code(aws_client.dynamodb, code_requested_at,
                                                until=lambda: _past_mfa(page))

            if not mfa_code and _past_mfa(page):
                logger.info("✅ 2-step completed on screen by a person — continuing")
            elif mfa_code:
                logger.info("✅ MFA code in hand")           # the code itself is not for the journal
                code_field = page.query_selector(
                    'input[name="pf.challengeResponse"], '
                    'input[type="text"]:not([name="pf.username"])'
                )
                if code_field:
                    code_field.fill(mfa_code)
                    time.sleep(random.uniform(0.5, 1.0))

                    for btn_text in ['Confirm', 'Verify', 'Submit', 'Continue', 'Sign on', 'Next']:
                        try:
                            page.click(f'text={btn_text}', timeout=2000)
                            logger.info(f"✅ Clicked '{btn_text}'")
                            break
                        except Exception:
                            continue

                    time.sleep(4)

                    # Handle SSO redirects after MFA
                    for i in range(5):
                        if 'providerwebapp' in page.url:
                            break
                        if page.title() == 'Sign On':
                            page.evaluate('() => { const f = document.querySelector("form"); if (f) HTMLFormElement.prototype.submit.call(f); }')
                            time.sleep(3)
                        else:
                            break
            else:
                logger.error("❌ MFA code not received")
                return False
    # Handle intermediate pages (e.g. "Remember Me", "Trust this device")
    for _attempt in range(8):
        cur_url = page.url
        cur_parsed = urlparse(cur_url)

        if 'providerwebapp' in cur_parsed.path:
            logger.info("🎉 Reached portal!")
            break

        # Handle ping-ext / SSO pass-through pages
        if 'ping-ext' in cur_url or page.title() == 'Sign On':
            logger.info(f"Intermediate page: {page.title()} — auto-submitting")
            # The form is submitted through the prototype: Blue Shield's pages
            # carry an <input name="submit">, which shadows form.submit() and
            # made this throw "form.submit is not a function" (2026-09-15).
            try:
                page.evaluate('''() => {
                    const form = document.querySelector('form');
                    if (form) {
                        const okField = document.querySelector('input[name="pf.ok"]');
                        if (okField) okField.value = "clicked";
                        HTMLFormElement.prototype.submit.call(form);
                    }
                }''')
            except Exception as e:
                logger.warning(f"  auto-submit did not run ({str(e)[:80]}); the page may have moved on")
            time.sleep(3)
            continue

        # Handle "Remember me" / "Trust device" / "Stay signed in" pages
        page_text = page.inner_text('body').lower()
        if any(kw in page_text for kw in ['remember', 'trust', 'stay signed', '30 days', 'keep me']):
            logger.info(f"🔐 Trust/Remember page detected: {page.title()}")
            # Try clicking Yes/Accept/Continue/Submit
            clicked = False
            for btn_text in ['Yes', 'Accept', 'Continue', 'OK', 'Submit', "Don't ask again"]:
                try:
                    page.click(f'text={btn_text}', timeout=2000)
                    logger.info(f"✅ Clicked '{btn_text}' on trust page")
                    clicked = True
                    break
                except Exception:
                    continue
            if not clicked:
                # Fallback: submit any form
                page.evaluate('''() => {
                    const form = document.querySelector('form');
                    if (form) HTMLFormElement.prototype.submit.call(form);
                }''')
                logger.info("✅ Auto-submitted trust page form")
            time.sleep(3)
            continue

        # A page that is none of those (the portal's landing page, say): no
        # form of an unknown page is sent. The portal's own address is
        # opened once more, and what comes decides below.
        logger.info(f"Unknown intermediate page: {_named(page)} — opening the portal's address")
        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        where_is(page, wait_s=20)
        break

    # Signed in means the portal has drawn its form — not that the address
    # looks right.
    state = where_is(page, wait_s=25)
    if state != 'app':
        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        state = where_is(page, wait_s=25)
    if state != 'app':
        logger.error(f"❌ Could not login to Blue Shield portal — the page is {'the sign-in form again' if state == 'login' else _named(page)}")
        return False

    logger.info("🎉 LOGIN SUCCESS — Blue Shield Portal")
    return True
