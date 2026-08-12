"""Sallyport engine — manages Fortress (stealth Chromium) and Playwright tab sessions."""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Optional

from tilion_fortress import Fortress as FortressEngine
from playwright.sync_api import (
    sync_playwright,
    Page,
    Browser as PW_Browser,
    Playwright,
    CDPSession,
)

# Substrings that identify a dead browser / dropped CDP connection. Playwright
# raises Error("Connection closed"), Error("Target closed"), etc. — we match
# these in operation except-blocks to reset engine state (ISSUE #7 fix).
_DEAD_MARKERS = (
    "closed",
    "disconnected",
    "connection refused",
    "target crashed",
    "browser has disconnected",
    "session closed",
    "execution context was destroyed",
)


def _cdp_alive(port: int, timeout: float = 2.0) -> bool:
    """Probe whether a CDP endpoint is already listening on `port`.

    Lets start() reuse a Fortress instance that's already running (e.g. a
    manually started container) instead of failing with "port already
    allocated" when spawning a second one. ponytail: 3-line probe beats
    docker ps parsing.
    """
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _cdp_responds(port: int, timeout: float = 4.0) -> bool:
    """Probe whether the CDP endpoint ANSWERS commands, not just HTTP.

    A long-running Fortress can accept the WebSocket handshake but never
    respond to CDP commands (hung DevTools session — seen 2026-08-12 on a
    container up 3 days). Playwright's connect_over_cdp then hangs forever.
    We send Browser.getVersion over a raw socket and require a reply.
    """
    try:
        import socket
        import struct
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            ws_url = json.load(r)["webSocketDebuggerUrl"]
        host, path = ws_url.replace("ws://", "").split("/", 1)
        h, p = host.split(":")
        s = socket.create_connection((h, int(p)), timeout=timeout)
        s.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        # Chrome 111+ rejects/sterves DevTools WS clients based on Origin.
        # With --remote-allow-origins=* (the fixed launch flag) any origin is
        # served; without it, no-origin connections get a 101 then silence.
        # Sending an origin makes a broken launch fail fast (403) instead of
        # hanging, and a healthy launch respond.
        s.sendall(
            (
                f"GET /{path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nOrigin: http://localhost:9222\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        buf = s.recv(4096)
        idx = buf.find(b"\r\n\r\n")
        if idx < 0 or b"101" not in buf[:idx]:
            s.close()
            return False
        msg = json.dumps({"id": 1, "method": "Browser.getVersion"}).encode()
        # RFC 6455: client frames MUST be masked (4-byte key + XOR payload).
        # An unmasked frame makes Chrome wait forever for bytes that never
        # come — the probe looked like a hang even against a healthy browser.
        mask = os.urandom(4)
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(msg))
        frame = (
            struct.pack("!B", 0x81)
            + struct.pack("!B", 0x80 | len(msg))
            + mask
            + payload
        )
        s.sendall(frame)
        s.recv(8192)
        s.close()
        return True
    except Exception:
        return False


def _restart_fortress_container(timeout: float = 40.0) -> bool:
    """Revive a wedged Fortress container (bounded).

    Called when the CDP endpoint answers HTTP but not commands. Tries in
    order: plain restart, then recreate with `--remote-allow-origins=*`
    (Chrome 111+ silently starves DevTools WS clients without it — the
    root cause of the 2026-08-12 wedge). Uses the CLI so it works with any
    container runtime (Colima, Docker Desktop). Returns True once the CDP
    endpoint answers commands again.
    """
    import subprocess

    def _wait_ready(deadline: float) -> bool:
        while time.time() < deadline:
            if _cdp_alive(9222) and _cdp_responds(9222, timeout=2.0):
                return True
            time.sleep(1.0)
        return False

    try:
        out = subprocess.run(
            ["docker", "ps", "--filter", "publish=9222", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=10,
        )
        name = out.stdout.strip().splitlines()[0] if out.stdout.strip() else None
        if not name:
            return False

        # 1) Plain restart first.
        subprocess.run(["docker", "restart", name], capture_output=True, timeout=20)
        if _wait_ready(time.time() + timeout):
            return True

        # 2) Recreate with the origin flag — the browser in this image
        #    otherwise accepts WS but never answers CDP commands.
        img = subprocess.run(
            ["docker", "inspect", name, "--format", "{{.Config.Image}}"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        if img:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)
            subprocess.run(
                ["docker", "run", "-d", "--name", name, "-p", "9222:9222",
                 img, "--remote-allow-origins=*"],
                capture_output=True, text=True, timeout=30,
            )
            if _wait_ready(time.time() + timeout):
                return True
    except Exception:
        pass
    return False


@dataclass
class Tab:
    """A single browser tab with its CDP session."""

    tab_id: str
    page: Page
    cdp: CDPSession
    created_at: float = field(default_factory=time.time)
    url: str = ""


@dataclass
class SallyportEngine:
    """Manages one Fortress instance and its tabs."""

    fortress: Optional[FortressEngine] = None
    playwright: Optional[Playwright] = None
    browser: Optional[PW_Browser] = None
    tabs: dict[str, Tab] = field(default_factory=dict)
    _running: bool = False

    def _dead_error(self, e: Exception) -> bool:
        """True when the exception means the browser/CDP connection died."""
        msg = str(e).lower()
        return any(m in msg for m in _DEAD_MARKERS)

    def _handle_failure(self, e: Exception) -> None:
        """Reset engine state when the browser died (ISSUE #7 fix).

        Previously `_running` stayed True forever after a crash and every
        subsequent call failed until a manual stop/restart. Now the next
        /browser/start recovers cleanly.
        """
        if self._dead_error(e):
            self.stop()

    def start(
        self,
        channel: str = "stable",
        port: int = 9222,
        persona: Optional[dict] = None,
    ) -> str:
        """Launch Fortress (or reuse a running one) and connect Playwright over CDP.

        Fixed: if a CDP endpoint already answers on `port` (manually started
        Fortress container, leftover from a previous run), attach to it instead
        of spawning a second instance — spawning into a taken port fails with
        "port is already allocated" and previously wedged the engine.
        """
        if self._running:
            return (self.fortress.cdp_url or f"http://127.0.0.1:{port}") if self.fortress else f"http://127.0.0.1:{port}"

        self.stop()  # clear any stale partial state from a prior crash
        try:
            if _cdp_alive(port):
                # Reuse the running instance; do NOT own it (no docker rm on stop).
                if not _cdp_responds(port):
                    # Endpoint answers HTTP but commands hang — wedged browser.
                    # Restart its container once; if that fails, say so clearly
                    # instead of hanging connect_over_cdp forever.
                    restarted = _restart_fortress_container()
                    if not restarted:
                        raise RuntimeError(
                            f"CDP on :{port} is unresponsive and the Fortress "
                            "container could not be revived. Check `docker ps` "
                            "and restart the Fortress container manually."
                        )
                self.fortress = None
                self.playwright = sync_playwright().start()
                # Playwright's sync API is greenlet-bound: connecting must
                # happen on the SAME thread that started playwright (a
                # threaded connect fails with "Cannot switch to a different
                # thread"). Wedged-browser protection happens BEFORE this via
                # _cdp_responds + _restart_fortress_container; if the browser
                # dies mid-session, operations reset state and the next start
                # re-runs that recovery.
                self.browser = self.playwright.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{port}"
                )
                self._running = True
                return f"http://127.0.0.1:{port}"
            self.fortress = FortressEngine(
                channel=channel,
                port=port,
                persona=persona,
                # Chrome 111+ silently starves DevTools WS clients without
                # this flag — without it the browser accepts the handshake
                # but never answers CDP (the 2026-08-12 wedge).
                extra_args=["--remote-allow-origins=*"],
            )
            self.fortress.start()
            self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.connect_over_cdp(
                self.fortress.cdp_url or f"http://127.0.0.1:{port}"
            )
            self._running = True
            return self.fortress.cdp_url
        except Exception as e:
            self.stop()
            raise RuntimeError(f"Engine start failed: {e}") from e

    def stop(self):
        """Close all tabs, browser, playwright, and Fortress."""
        self._running = False
        # Close tabs
        for tab in list(self.tabs.values()):
            try:
                tab.page.close()
            except Exception:
                pass
        self.tabs.clear()
        # Close browser
        if self.browser:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None
        # Stop Playwright
        if self.playwright:
            try:
                self.playwright.stop()
            except Exception:
                pass
            self.playwright = None
        # Stop Fortress
        if self.fortress:
            try:
                self.fortress.close()
            except Exception:
                pass
            self.fortress = None

    def _wait_for_page(
        self,
        page: Page,
        wait_for: Optional[str] = None,
        timeout_ms: int = 15000,
    ) -> None:
        """Wait for a page condition instead of sleeping blindly.

        Supported wait_for values:
        - None / "domcontentloaded" — fastest, JS init only
        - "load" — all resources (images, stylesheets)
        - "networkidle" — no network activity for 500ms (heaviest)
        - A CSS selector string — wait for element to appear in DOM
        """
        if wait_for is None or wait_for == "domcontentloaded":
            page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        elif wait_for == "load":
            page.wait_for_load_state("load", timeout=timeout_ms)
        elif wait_for == "networkidle":
            page.wait_for_load_state("networkidle", timeout=timeout_ms)
        else:
            # Treat as CSS selector — wait for the element
            page.wait_for_selector(wait_for, timeout=timeout_ms)

    def open_tab(
        self,
        url: str,
        wait_ms: int = 3000,
        wait_for: Optional[str] = None,
        timeout_ms: int = 15000,
    ) -> Tab:
        """Open a new tab and navigate to URL."""
        if not self._running or not self.browser:
            raise RuntimeError("Engine not started. Call start() first.")

        try:
            page = self.browser.new_page()
            page.goto(url, wait_until="domcontentloaded")

            # Smart wait — replaces blind sleep
            if wait_for:
                self._wait_for_page(page, wait_for=wait_for, timeout_ms=timeout_ms)
            elif wait_ms > 0:
                time.sleep(wait_ms / 1000)

            # Create CDP session for this page
            contexts = self.browser.contexts
            ctx = contexts[0] if contexts else page.context
            cdp = ctx.new_cdp_session(page)

            tab_id = str(uuid.uuid4())
            tab = Tab(tab_id=tab_id, page=page, cdp=cdp, url=page.url)
            self.tabs[tab_id] = tab
            return tab
        except Exception as e:
            self._handle_failure(e)
            raise RuntimeError(f"open_tab failed: {e}") from e

    def close_tab(self, tab_id: str) -> bool:
        """Close a tab by ID."""
        tab = self.tabs.pop(tab_id, None)
        if tab:
            try:
                tab.page.close()
            except Exception:
                pass
            return True
        return False

    def get_tab(self, tab_id: str) -> Optional[Tab]:
        """Get a tab by ID."""
        return self.tabs.get(tab_id)

    def snapshot_tab(self, tab_id: str, wait_ms: int = 0) -> Optional[dict]:
        """Get the accessibility tree snapshot for a tab."""
        tab = self.get_tab(tab_id)
        if not tab:
            return None

        if wait_ms > 0:
            time.sleep(wait_ms / 1000)

        try:
            tree = tab.cdp.send("Accessibility.getFullAXTree", {})
        except Exception as e:
            self._handle_failure(e)
            return None
        nodes = tree.get("nodes", [])

        # Build node map and child lookup
        node_map = {}
        root_id = None
        for n in nodes:
            node_id = n["nodeId"]
            node_map[node_id] = n
            if not n.get("ignored", True) and n["role"]["value"] == "RootWebArea":
                root_id = node_id

        # Build child lookup: for ignored nodes, skip them and link children to parent
        def resolve_children(node_id: str) -> list[str]:
            """Walk through ignored nodes to find real children."""
            n = node_map.get(node_id)
            if not n:
                return []
            direct = list(n.get("childIds", []))
            # If this node is ignored, inherit grandchildren
            result = []
            for cid in direct:
                child = node_map.get(cid)
                if child and child.get("ignored", True):
                    result.extend(resolve_children(cid))
                else:
                    result.append(cid)
            return result

        snapshot = self._render_ax_tree(root_id, node_map, resolve_children) if root_id else ""
        refs_count = len([n for n in nodes if not n.get("ignored", True)])

        return {
            "url": tab.url,
            "snapshot": snapshot,
            "refs_count": refs_count,
            "total_nodes": len(nodes),
        }

    def _render_ax_tree(
        self,
        root_id: str,
        node_map: dict,
        resolve_children_fn,
    ) -> str:
        """Render AX tree into Camofox-compatible YAML-ish format."""
        lines = []

        def render_node(node_id: str, indent: int = 0):
            node = node_map.get(node_id)
            if not node or node.get("ignored", True):
                return

            prefix = "  " * indent
            role: str = node["role"]["value"]
            name: str = node.get("name", {}).get("value", "")

            # Escape quotes in names
            safe_name = name.replace('"', '\\"')

            if role == "RootWebArea":
                lines.append(f"{prefix}- document: \"{safe_name}\"")
            elif role == "StaticText":
                if safe_name.strip():
                    lines.append(f"{prefix}- text: \"{safe_name}\"")
                else:
                    return  # Skip empty text nodes
            elif role == "InlineTextBox":
                return  # Skip inline boxes (duplicate info)
            elif role == "heading":
                level = ""
                for prop in node.get("properties", []):
                    if prop["name"] == "level":
                        level = f" [level={prop['value']['value']}]"
                lines.append(f'{prefix}- heading "{safe_name}"{level}')
            elif role == "link":
                url = ""
                for prop in node.get("properties", []):
                    if prop["name"] == "url":
                        url = prop["value"]["value"]
                lines.append(f'{prefix}- link "{safe_name}"')
                if url:
                    lines.append(f"{prefix}  - /url: {url}")
            elif role == "paragraph":
                if safe_name:
                    lines.append(f"{prefix}- paragraph: {safe_name}")
                else:
                    lines.append(f"{prefix}- paragraph")
            elif role == "button":
                lines.append(f'{prefix}- button "{safe_name}"')
            elif role == "textbox":
                placeholder = ""
                for prop in node.get("properties", []):
                    if prop["name"] == "placeholder":
                        placeholder = prop["value"]["value"]
                lines.append(f'{prefix}- textbox "{safe_name}"')
                if placeholder:
                    lines.append(f'{prefix}  - /placeholder: "{placeholder}"')
            elif role == "list":
                lines.append(f"{prefix}- list:")
            elif role == "listitem":
                lines.append(f"{prefix}  - listitem:")
            elif role == "image":
                if safe_name:
                    lines.append(f'{prefix}- img "{safe_name}"')
                else:
                    lines.append(f"{prefix}- img")
            elif role in ("generic", "none", "document", "main"):
                # Container roles — render as section
                if safe_name:
                    lines.append(f'{prefix}- {role}: "{safe_name}"')
                else:
                    lines.append(f"{prefix}- {role}:")
            elif role == "navigation":
                lines.append(f"{prefix}- navigation:")
            elif role == "banner":
                lines.append(f"{prefix}- banner:")
            elif role == "complementary":
                lines.append(f"{prefix}- complementary:")
            elif role == "region":
                if safe_name:
                    lines.append(f'{prefix}- region "{safe_name}"')
                else:
                    lines.append(f"{prefix}- region:")
            elif role == "contentinfo":
                lines.append(f"{prefix}- contentinfo:")
            elif role == "search":
                lines.append(f"{prefix}- search:")
            elif role == "form":
                lines.append(f"{prefix}- form:")
            elif role == "table":
                lines.append(f"{prefix}- table:")
            elif role == "row":
                lines.append(f"{prefix}  - row:")
            elif role == "cell":
                lines.append(f'{prefix}    - cell: "{safe_name}"')
            elif role in ("combobox", "listbox"):
                lines.append(f'{prefix}- {role} "{safe_name}"')
            elif role == "option":
                lines.append(f'{prefix}  - option: "{safe_name}"')
            elif role == "checkbox":
                checked = ""
                for prop in node.get("properties", []):
                    if prop["name"] == "checked":
                        checked = " [checked]" if prop["value"]["value"] else " [unchecked]"
                lines.append(f'{prefix}- checkbox "{safe_name}"{checked}')
            elif role == "radio":
                lines.append(f'{prefix}- radio "{safe_name}"')
            elif role == "slider":
                value = ""
                for prop in node.get("properties", []):
                    if prop["name"] == "valuetext":
                        value = f" [{prop['value']['value']}]"
                lines.append(f'{prefix}- slider "{safe_name}"{value}')
            elif role == "progressbar":
                lines.append(f'{prefix}- progressbar "{safe_name}"')
            elif role == "math":
                lines.append(f"{prefix}- math:")
            elif role == "note":
                lines.append(f'{prefix}- note: "{safe_name}"')
            elif role in ("alert", "dialog", "status", "timer", "tooltip"):
                lines.append(f'{prefix}- {role}: "{safe_name}"')
            else:
                # Fallback for unknown roles
                if safe_name:
                    lines.append(f"{prefix}- {role}: \"{safe_name}\"")
                else:
                    lines.append(f"{prefix}- {role}")

            # Recurse into children
            for cid in resolve_children_fn(node_id):
                render_node(cid, indent + 1)

        render_node(root_id)
        return "\n".join(lines)

    def click_element(self, tab_id: str, selector: str, timeout_ms: int = 5000) -> Optional[dict]:
        """Click an element identified by CSS selector or text-based approach."""
        tab = self.get_tab(tab_id)
        if not tab:
            return None

        try:
            # Try as a CSS selector first
            element = tab.page.query_selector(selector)
            if element:
                element.click(timeout=timeout_ms, no_wait_after=True)
                return {"success": True, "method": "css", "selector": selector}

            # Try as text content match
            element = tab.page.get_by_text(selector, exact=True).first
            if element:
                element.click(timeout=timeout_ms, no_wait_after=True)
                return {"success": True, "method": "text", "selector": selector}

            return {"success": False, "error": f"Element not found: {selector}"}
        except Exception as e:
            self._handle_failure(e)
            return {"success": False, "error": str(e)}

    def type_text(self, tab_id: str, selector: str, text: str) -> Optional[dict]:
        """Type text into an element."""
        tab = self.get_tab(tab_id)
        if not tab:
            return None

        try:
            element = tab.page.query_selector(selector)
            if element:
                element.fill(text)
                return {"success": True, "selector": selector}
            return {"success": False, "error": f"Element not found: {selector}"}
        except Exception as e:
            self._handle_failure(e)
            return {"success": False, "error": str(e)}

    def evaluate_js(self, tab_id: str, expression: str) -> Optional[dict]:
        """Run JavaScript in the page context and return the result."""
        tab = self.get_tab(tab_id)
        if not tab:
            return None

        try:
            result = tab.page.evaluate(expression)
            return {"success": True, "result": result}
        except Exception as e:
            self._handle_failure(e)
            return {"success": False, "error": str(e)}

    def navigate(self, tab_id: str, url: str) -> Optional[dict]:
        """Navigate an existing tab to a new URL."""
        tab = self.get_tab(tab_id)
        if not tab:
            return None

        try:
            tab.page.goto(url, wait_until="domcontentloaded")
            tab.url = tab.page.url
            return {"success": True, "url": tab.url}
        except Exception as e:
            self._handle_failure(e)
            return {"success": False, "error": str(e)}

    def scroll_tab(self, tab_id: str, direction: str = "down", amount: int = 500) -> Optional[dict]:
        """Scroll a tab by pixel amount using window.scrollBy()."""
        tab = self.get_tab(tab_id)
        if not tab:
            return None

        try:
            dx = amount if direction == "right" else (-amount if direction == "left" else 0)
            dy = amount if direction == "down" else (-amount if direction == "up" else 0)
            tab.page.evaluate(f"window.scrollBy({dx}, {dy})")
            new_x = tab.page.evaluate("window.scrollX")
            new_y = tab.page.evaluate("window.scrollY")
            return {"success": True, "direction": direction, "amount": amount, "scrollX": new_x, "scrollY": new_y}
        except Exception as e:
            self._handle_failure(e)
            return {"success": False, "error": str(e)}

    def get_tabs_info(self) -> list[dict]:
        """Return info about all open tabs."""
        return [
            {
                "tab_id": t.tab_id,
                "url": t.url,
                "created_at": t.created_at,
                "age_seconds": time.time() - t.created_at,
            }
            for t in self.tabs.values()
        ]

    def screenshot_tab(self, tab_id: str, full_page: bool = False) -> Optional[dict]:
        """Take a screenshot of a tab and return it as base64 PNG."""
        tab = self.get_tab(tab_id)
        if not tab:
            return None

        try:
            img_b64 = tab.page.screenshot(full_page=full_page, type="png")
            import base64
            return {
                "success": True,
                "image_base64": base64.b64encode(img_b64).decode("utf-8"),
                "full_page": full_page,
            }
        except Exception as e:
            self._handle_failure(e)
            return {"success": False, "error": str(e)}

    def source_tab(self, tab_id: str) -> Optional[dict]:
        """Get the rendered page HTML source."""
        tab = self.get_tab(tab_id)
        if not tab:
            return None

        try:
            html = tab.page.content()
            return {"success": True, "html": html, "url": tab.url}
        except Exception as e:
            self._handle_failure(e)
            return {"success": False, "error": str(e)}
