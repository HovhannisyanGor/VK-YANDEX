import os
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import Error as BrowserError, sync_playwright

from .models import TransferError


@contextmanager
def browser_profile(profile: Path):
    browsers = Path(__file__).resolve().parents[1] / ".browsers"
    if browsers.exists():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(
                profile, headless=False, chromium_sandbox=True, viewport=None,
                accept_downloads=False, service_workers="block",
            ) as browser:
                yield browser
    except BrowserError:
        raise TransferError("Сеанс Chromium закрыт или недоступен. Проверьте окно и установку Chromium.") from None
