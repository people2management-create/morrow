"""Playwright adapter for :mod:`app.services.browser_session`.

Playwright is an optional dependency and is imported lazily so that tests, CI,
and deployments without the package keep working (``BROWSER_DRIVER=memory``).
Install it with::

    python -m pip install playwright
    python -m playwright install chromium

Hardening choices in this adapter:

* the browser runs headless by default and never accepts downloads;
* every top-level document request is re-checked against the URL safety policy,
  so a server-side redirect into an intranet or metadata address is aborted even
  though the first URL already passed;
* JavaScript dialogs are dismissed instead of accepted;
* no method logs, returns, or stores the value of a secret field.
"""

from __future__ import annotations

from typing import Any

from app import config
from app.services.browser_session import BrowserDriver, BrowserError, validate_url

_SNAPSHOT_JS = """
(limit) => {
  const selector = 'a,button,input,select,textarea,summary,[role=button],[role=link],[role=textbox],[role=checkbox],[contenteditable=true]';
  const result = [];
  const nodes = Array.from(document.querySelectorAll(selector));
  for (const el of nodes) {
    if (result.length >= limit) break;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    if (rect.width <= 0 || rect.height <= 0 || style.visibility === 'hidden' || style.display === 'none') continue;
    const ref = 'e' + (result.length + 1);
    el.setAttribute('data-morrow-ref', ref);
    // Never read a field's value: after a vault fill it is the plaintext secret, and
    // this label goes to the model. Only button-like inputs expose their caption value.
    const kind = (el.getAttribute('type') || '').toLowerCase();
    const isButtonInput = el.tagName === 'INPUT' && ['submit', 'button', 'reset'].includes(kind);
    const fieldLike = ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName) && !isButtonInput;
    const caption = fieldLike ? '' : (el.innerText || (isButtonInput ? el.value : '') || '');
    const label = (caption || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') || '');
    result.push({
      ref,
      tag: el.tagName.toLowerCase(),
      role: (el.getAttribute('role') || '').toLowerCase(),
      name: String(label).trim().slice(0, 200),
      input_type: (el.getAttribute('type') || '').toLowerCase(),
      href: String(el.getAttribute('href') || '').slice(0, 300)
    });
  }
  return result;
}
"""


class PlaywrightDriver:
    """A single Chromium page per session, driven synchronously."""

    def __init__(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - depends on the deployment
            raise BrowserError(
                "Playwright가 설치되어 있지 않습니다. `python -m pip install playwright` 후 "
                "`python -m playwright install chromium`을 실행하거나 BROWSER_DRIVER=memory를 사용해 주세요."
            ) from exc
        try:
            self._playwright = sync_playwright().start()
        except Exception as exc:  # pragma: no cover - environment dependent
            raise BrowserError(f"Playwright를 시작하지 못했습니다. ({type(exc).__name__})") from exc
        self._browser = None
        self._context = None
        self._page = None
        self._closed = False
        try:
            self._browser = self._playwright.chromium.launch(headless=config.browser_headless())
            self._context = self._browser.new_context(
                accept_downloads=False,
                java_script_enabled=True,
                ignore_https_errors=False,
                # Service-worker fetches bypass context.route; block them so every
                # request the page makes passes the URL policy below.
                service_workers="block",
                viewport={"width": 1280, "height": 900},
            )
            self._context.route("**/*", self._guard_request)
            self._page = self._context.new_page()
            timeout_ms = int(config.browser_nav_timeout() * 1000)
            self._page.set_default_timeout(timeout_ms)
            self._page.set_default_navigation_timeout(timeout_ms)
            self._page.on("dialog", lambda dialog: self._dismiss(dialog))
        except BrowserError:
            self.close()
            raise
        except Exception as exc:  # pragma: no cover - environment dependent
            self.close()
            raise BrowserError(
                "Chromium을 실행하지 못했습니다. `python -m playwright install chromium`을 확인해 주세요. "
                f"({type(exc).__name__})"
            ) from exc

    # -- safety ------------------------------------------------------------

    def _dismiss(self, dialog: Any) -> None:
        try:
            dialog.dismiss()
        except Exception:
            pass

    def _guard_request(self, route: Any) -> None:
        """Abort any request (navigation, redirect hop, frame, fetch/XHR, subresource)
        whose URL fails the policy, so page script cannot reach loopback, private,
        tailnet, or metadata addresses from this host. data:/blob: stay in-page."""
        try:
            request = route.request
            url = str(request.url or "")
            if url.startswith(("data:", "blob:")) and request.resource_type != "document":
                route.continue_()
                return
            validate_url(url)
        except Exception:
            try:
                route.abort()
            except Exception:
                pass
            return
        try:
            route.continue_()
        except Exception:
            pass

    # -- driver port -------------------------------------------------------

    def _require_page(self) -> Any:
        if self._closed or self._page is None:
            raise BrowserError("이미 닫힌 브라우저입니다.")
        return self._page

    def open(self, url: str) -> None:
        page = self._require_page()
        try:
            page.goto(url, wait_until="domcontentloaded")
        except Exception as exc:
            raise BrowserError(f"페이지를 열지 못했습니다. ({type(exc).__name__})") from exc

    def current_url(self) -> str:
        page = self._require_page()
        try:
            return str(page.url)
        except Exception:
            return ""

    def title(self) -> str:
        page = self._require_page()
        try:
            return str(page.title())[:200]
        except Exception:
            return ""

    def snapshot(self, max_elements: int) -> tuple[str, list[dict[str, Any]]]:
        page = self._require_page()
        try:
            elements = page.evaluate(_SNAPSHOT_JS, int(max_elements))
        except Exception:
            elements = []
        try:
            text = page.inner_text("body")
        except Exception:
            text = ""
        cleaned = []
        for item in elements if isinstance(elements, list) else []:
            if isinstance(item, dict):
                cleaned.append(
                    {
                        "ref": str(item.get("ref", "")),
                        "tag": str(item.get("tag", "")),
                        "role": str(item.get("role", "")),
                        "name": str(item.get("name", "")),
                        "input_type": str(item.get("input_type", "")),
                        "href": str(item.get("href", "")),
                    }
                )
        return str(text or ""), cleaned

    def _locator(self, ref: str) -> Any:
        page = self._require_page()
        return page.locator(f'[data-morrow-ref="{ref}"]').first

    def click(self, ref: str) -> None:
        try:
            self._locator(ref).click()
        except Exception as exc:
            raise BrowserError(f"해당 요소를 클릭하지 못했습니다. ({type(exc).__name__})") from exc

    def type_text(self, ref: str, text: str) -> None:
        try:
            self._locator(ref).fill(text)
        except Exception as exc:
            raise BrowserError(f"입력하지 못했습니다. ({type(exc).__name__})") from exc

    def fill_secret(self, ref: str, value: str) -> None:
        # The value is used by the page and dropped here; never logged or returned.
        try:
            self._locator(ref).fill(value)
        except Exception as exc:
            raise BrowserError(f"비밀 값을 입력하지 못했습니다. ({type(exc).__name__})") from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for resource in (self._context, self._browser):
            try:
                if resource is not None:
                    resource.close()
            except Exception:
                pass
        try:
            self._playwright.stop()
        except Exception:
            pass
        self._page = None
        self._context = None
        self._browser = None


__all__ = ["PlaywrightDriver"]
