"""可选的隔离浏览器授权 Worker。

只进入提供方固定的官方登录页。管理面板通过受认证的截图和输入队列完成本人
扫码或人工验证；Worker 不读取 BubblePost 内容任务，也不尝试绕过任何验证。
"""
from __future__ import annotations

import os
import queue
import re
import threading
import time
from typing import Any

from .content_auth import AuthError, AuthProvider


class BrowserAuthWorker:
    def __init__(self, service: Any, session: dict[str, Any], provider: AuthProvider) -> None:
        self.service = service
        self.session = session
        self.provider = provider
        self._actions: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._cancelled = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"content-auth-{provider.provider_id}", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        self._cancelled.set()
        self._actions.put(("noop", {}))

    def action(self, action: str, values: dict[str, Any]) -> None:
        if action not in ("click", "key", "text", "scroll"):
            raise AuthError("不支持的授权浏览器操作")
        self._actions.put((action, dict(values)))

    @staticmethod
    def _challenge(text: str) -> bool:
        markers = (
            "请完成安全验证", "滑动完成验证", "验证您的身份", "确认您是真人",
            "verify you are human", "unusual traffic", "complete the security check",
        )
        lowered = (text or "").lower()
        return any(marker.lower() in lowered for marker in markers)

    def _route(self, route: Any, request: Any) -> None:
        # 顶层只能去官方登录/站点页面；官方验证组件可在其子 iframe 中加载，仍不绕过验证。
        try:
            top_level = request.frame.parent_frame is None
        except Exception:
            route.abort("blockedbyclient")
            return
        is_document = request.resource_type == "document" and top_level
        if self.provider.allows_browser_url(request.url, is_document):
            route.continue_()
        else:
            route.abort("blockedbyclient")

    def _perform(self, page: Any, action: str, values: dict[str, Any]) -> None:
        if action == "click":
            x, y = float(values.get("x", -1)), float(values.get("y", -1))
            if not (0 <= x <= 1280 and 0 <= y <= 900):
                return
            page.mouse.click(x, y)
        elif action == "key":
            key = str(values.get("key") or "")
            if re.fullmatch(r"[A-Za-z0-9]{1,24}", key) and key in {
                "Enter", "Escape", "Tab", "Backspace", "Delete", "Space",
                "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End",
            }:
                page.keyboard.press(key)
        elif action == "text":
            text = str(values.get("text") or "")[:500]
            if text and "\x00" not in text:
                page.keyboard.type(text, delay=25)
        elif action == "scroll":
            dx = max(-800, min(800, int(values.get("dx", 0))))
            dy = max(-800, min(800, int(values.get("dy", 0))))
            page.mouse.wheel(dx, dy)

    def _authorized_cookies(self, cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
        allowed = []
        for cookie in cookies:
            domain = str(cookie.get("domain") or "").lower().lstrip(".")
            if any(domain == d or domain.endswith("." + d) for d in self.provider.cookie_domains):
                allowed.append(cookie)
        now = time.time()
        # 必需 Cookie 必须非空、属于目标站点且尚未过期，不能只凭同名 Cookie 判断成功。
        authorized = all(
            any(
                str(cookie.get("name") or "") == name
                and bool(str(cookie.get("value") or ""))
                and (float(cookie.get("expires") or 0) <= 0 or float(cookie.get("expires") or 0) > now)
                for cookie in allowed
            )
            for name in self.provider.success_cookies
        )
        return allowed if authorized else []

    def _run(self) -> None:
        session_id = str(self.session["id"])
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as playwright:
                executable = playwright.chromium.executable_path
                if not os.path.exists(executable):
                    raise AuthError("未找到 Chromium，请执行 python -m playwright install chromium")
                browser = playwright.chromium.launch(
                    headless=bool(getattr(self.service.cfg, "content_auth_headless", True))
                )
                try:
                    # 每次授权都是新的隐身上下文；关闭后不保留明文浏览器 Profile。
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 900},
                        locale="zh-CN",
                        ignore_https_errors=False,
                        accept_downloads=False,
                    )
                    context.route("**/*", self._route)
                    page = context.new_page()
                    page.on("popup", lambda popup: popup.close())
                    page.on("download", lambda download: download.cancel())
                    # commit 后就开始展示官方页面；慢脚本或静态资源不能让整个授权流程无画面失败。
                    page.goto(self.provider.login_url, wait_until="commit", timeout=45000)
                    self.service.session_status(session_id, "waiting_for_scan")
                    deadline = float(self.session["expires_at"])
                    while not self._cancelled.is_set() and time.time() < deadline:
                        for _ in range(12):
                            try:
                                action, values = self._actions.get_nowait()
                            except queue.Empty:
                                break
                            if not self._cancelled.is_set():
                                self._perform(page, action, values)

                        allowed = self._authorized_cookies(context.cookies())
                        if allowed:
                            self.service.session_succeeded(session_id, allowed)
                            return

                        try:
                            body = page.locator("body").inner_text(timeout=800)[:5000]
                        except Exception:
                            body = ""
                        if self._challenge(body):
                            self.service.session_status(
                                session_id, "manual_verification_required", "请本人在授权页面完成安全验证"
                            )
                        screenshot = page.screenshot(type="jpeg", quality=72)
                        self.service.session_screenshot(session_id, screenshot)
                        page.wait_for_timeout(800)
                    if not self._cancelled.is_set():
                        self.service.session_status(session_id, "expired", "授权已超时，请重新发起")
                finally:
                    browser.close()
        except AuthError as exc:
            self.service.session_status(session_id, "failed", str(exc))
        except Exception as exc:
            # 页面正文、Cookie、键盘输入和异常堆栈均不写入日志。
            self.service.session_status(session_id, "failed", f"授权浏览器运行失败：{type(exc).__name__}")
