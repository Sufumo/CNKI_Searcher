"""
CNKI 文献检索本地服务：使用系统 Chrome 用户数据（含 Cookie）持久化会话，
通过 Playwright 操作页面并暴露 HTTP API。

用法:
  1. 复制 data/config.example.json 为 data/config.json；browser_user_data_folder 须指向含 Local State 与 Default 的「User Data」根目录；也可将完整 User Data 放在 data/User Data 作为自动备选
  2. 可选: chrome_profile_directory（默认 Default）、browser_user_data_use_copy（默认 true，先复制到临时目录再启动）
  3. 可选 viewport_width / viewport_height；可选 window_width / window_height 固定外层窗口（并传 --window-size）
  4. /v1/paper 在独立新标签页中打开链接，不跳转主检索页
  5. 复制 data/login_info.example.json 为 data/login_info.json（可补充 cookies）
  6. pip install -r requirements.txt && playwright install chromium
  7. 先完全退出 Chrome，再运行: python cnki_service.py [--port 8787]；启动绑定端口前会尝试结束占用该端口的监听进程（如旧实例）

API:
  GET  /health
  POST /v1/search   {"query": "关键词", "sort": "PT"}   # 填词后按 Enter；sort: FFD|PT|CF|DFR|ZH，可选
  POST /v1/paper    {"url": "下载页或详情链接", "to_markdown": false}
  GET  /health      含 browser_queue_waiting（等待执行浏览器操作的任务数）；/v1/* 串行队列，同一时刻仅一个请求
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import signal
import logging
import math
import random
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, TypeVar

from aiohttp import web
from playwright.async_api import (
    BrowserContext,
    Error as PlaywrightError,
    Frame,
    Page,
    Playwright,
    async_playwright,
)
from playwright_stealth import Stealth

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
LOG_DIR = ROOT_DIR / "log"
DOWNLOADS_DIR = ROOT_DIR / "downloads"
CONFIG_PATH = DATA_DIR / "config.json"
LOGIN_INFO_PATH = DATA_DIR / "login_info.json"
LOGIN_EXAMPLE_PATH = DATA_DIR / "login_info.example.json"

CNKI_HOME = "https://www.cnki.net/"
INIT_PLACEHOLDER = "经济"
SORT_IDS = frozenset({"FFD", "PT", "CF", "DFR", "ZH"})

T_co = TypeVar("T_co")

SAME_SITE_MAP = {
    "unspecified": "None",
    "no_restriction": "None",
    "none": "None",
    "lax": "Lax",
    "strict": "Strict",
}


def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = LOG_DIR / f"cnki_{ts}.log"
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s — %(message)s")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    log = logging.getLogger("cnki_searcher")
    log.setLevel(logging.DEBUG)
    log.handlers.clear()
    log.addHandler(fh)
    log.addHandler(ch)
    log.info("日志: %s", log_file)
    return log


def convert_cookies(raw_cookies: list[dict]) -> list[dict]:
    pw_cookies: list[dict] = []
    for c in raw_cookies:
        domain = c.get("domain", "")
        if not domain:
            continue
        cookie: dict = {
            "name": c["name"],
            "value": c["value"],
            "domain": domain,
            "path": c.get("path", "/"),
            "httpOnly": c.get("httpOnly", False),
            "secure": c.get("secure", False),
            "sameSite": SAME_SITE_MAP.get(
                str(c.get("sameSite", "unspecified")).lower(), "None"
            ),
        }
        if not c.get("session", True) and c.get("expirationDate"):
            cookie["expires"] = c["expirationDate"]
        pw_cookies.append(cookie)
    return pw_cookies


# ═══════════════════════════════════════════════════════════════════════════
#  Human behavior — 与 reference_parser/ref/Web_API_Parser 一致
# ═══════════════════════════════════════════════════════════════════════════
class HumanBehavior:
    """贝塞尔鼠标轨迹、随机滚动、空闲期后台小动作；API 操作期间暂停。"""

    _behavior_task: asyncio.Task | None = None
    _behavior_paused: bool = False

    @staticmethod
    def _bezier_point(t: float, p0: tuple, p1: tuple, p2: tuple, p3: tuple) -> tuple:
        u = 1 - t
        return (
            u**3 * p0[0] + 3 * u**2 * t * p1[0] + 3 * u * t**2 * p2[0] + t**3 * p3[0],
            u**3 * p0[1] + 3 * u**2 * t * p1[1] + 3 * u * t**2 * p2[1] + t**3 * p3[1],
        )

    async def _human_mouse_move(
        self,
        page: Page,
        target_x: float,
        target_y: float,
        steps_range: tuple[int, int] = (18, 40),
    ) -> None:
        current = await page.evaluate(
            "() => ({ x: window._lastMouseX || 0, y: window._lastMouseY || 0 })"
        )
        sx, sy = current["x"], current["y"]
        tx, ty = target_x, target_y
        dx, dy = tx - sx, ty - sy
        dist = math.hypot(dx, dy)
        if dist < 2:
            return
        spread = max(50, dist * 0.3)
        cp1 = (
            sx + dx * random.uniform(0.15, 0.4) + random.uniform(-spread, spread),
            sy + dy * random.uniform(0.15, 0.4) + random.uniform(-spread, spread),
        )
        cp2 = (
            sx + dx * random.uniform(0.6, 0.85) + random.uniform(-spread, spread),
            sy + dy * random.uniform(0.6, 0.85) + random.uniform(-spread, spread),
        )
        num_steps = random.randint(*steps_range)
        for i in range(num_steps + 1):
            t = i / num_steps
            t = t * t * (3 - 2 * t)
            bx, by = self._bezier_point(t, (sx, sy), cp1, cp2, (tx, ty))
            jitter = max(0.5, 3 * (1 - t))
            bx += random.gauss(0, jitter)
            by += random.gauss(0, jitter)
            await page.mouse.move(bx, by)
            await page.wait_for_timeout(random.randint(4, 18))
        await page.evaluate(
            f"() => {{ window._lastMouseX = {tx}; window._lastMouseY = {ty}; }}"
        )

    async def _human_random_mouse_wander(self, page: Page) -> None:
        vp = page.viewport_size or {"width": 1280, "height": 720}
        margin = 60
        w, h = vp["width"], vp["height"]
        tx = random.randint(margin, max(margin + 1, w - margin))
        ty = random.randint(margin, max(margin + 1, h - margin))
        await self._human_mouse_move(page, float(tx), float(ty))

    async def _human_scroll(
        self,
        page: Page,
        direction: str | None = None,
        distance_range: tuple[int, int] = (80, 400),
    ) -> None:
        if direction is None:
            direction = random.choice(["down", "up"])
        total = random.randint(*distance_range)
        sign = 1 if direction == "down" else -1
        segments = random.randint(2, 5)
        for _ in range(segments):
            delta = (total // segments) * sign + random.randint(-15, 15)
            await page.mouse.wheel(0, delta)
            await page.wait_for_timeout(random.randint(30, 120))

    @staticmethod
    async def _human_pause(page: Page, lo_ms: int = 300, hi_ms: int = 1500) -> None:
        await page.wait_for_timeout(random.randint(lo_ms, hi_ms))

    def _start_behavior_loop(self, page: Page) -> None:
        if self._behavior_task and not self._behavior_task.done():
            return
        self._behavior_paused = False
        self._behavior_task = asyncio.create_task(self._behavior_loop(page))

    def _stop_behavior_loop(self) -> None:
        if self._behavior_task and not self._behavior_task.done():
            self._behavior_task.cancel()
        self._behavior_task = None

    async def _behavior_loop(self, page: Page) -> None:
        try:
            while True:
                await asyncio.sleep(random.uniform(5, 20))
                if self._behavior_paused:
                    continue
                action = random.choices(
                    ["move", "scroll", "both", "idle"],
                    weights=[0.35, 0.25, 0.2, 0.2],
                )[0]
                try:
                    if action in ("move", "both"):
                        await self._human_random_mouse_wander(page)
                    if action in ("scroll", "both"):
                        await self._human_scroll(page)
                except Exception:
                    pass
        except asyncio.CancelledError:
            return


class CNKIService(HumanBehavior):
    # 跳过大缓存；另含 Windows/新版 Chrome 下易被锁定或无需复制的目录
    _SKIP_COPY_DIRS = {
        "Cache", "Code Cache", "GPUCache", "Service Worker",
        "CacheStorage", "blob_storage", "ShaderCache", "GrShaderCache",
        "DawnGraphiteCache", "DawnWebGPUCache", "VideoDecodeStats",
        "optimization_guide_model_store", "BrowserMetrics", "Crashpad",
    }
    _SKIP_ENTRY_NAMES = frozenset(
        {
            "LOCK",
            "LOG",
            "LOG.old",
            "SingletonLock",
            "SingletonCookie",
            "SingletonSocket",
        }
    )

    def __init__(self, port: int):
        self.port = port
        self.log = setup_logging()
        self.browser_user_data_dir: str | None = None
        self._load_config()
        self._load_login_info()

        self._pw: Playwright | None = None
        self._stealth_cm: Any = None
        self._browser = None
        self._context: BrowserContext | None = None
        self.page: Page | None = None
        self._temp_user_data_dir: Path | None = None
        self._page_lock = asyncio.Lock()
        self._browser_queue_waiting = 0
        self._initialized = False
        self.viewport: dict[str, int] = {"width": 1280, "height": 720}
        self._window_outer: dict[str, int] = {"width": 1280, "height": 820}

        self._app = web.Application()
        self._register_routes()

    async def _run_browser_exclusive(self, awaitable: Awaitable[T_co]) -> T_co:
        """浏览器操作串行队列：全局互斥，同一时刻仅一个请求在执行；_browser_queue_waiting 为等待锁的任务数。"""
        self._browser_queue_waiting += 1
        try:
            await self._page_lock.acquire()
        except BaseException:
            self._browser_queue_waiting -= 1
            raise
        self._browser_queue_waiting -= 1
        try:
            return await awaitable
        finally:
            self._page_lock.release()

    @staticmethod
    def _resolve_chrome_user_data_root(path: Path, log: logging.Logger) -> Path:
        """
        Chromium 的 --user-data-dir 必须是包含「Local State」与「Default」等配置目录的那一层。
        若误填成 .../User Data/Default，则自动上推到 .../User Data。
        """
        p = path.resolve()
        if (p / "Local State").is_file():
            return p
        if p.name.lower() == "default" and (p.parent / "Local State").is_file():
            log.warning(
                "browser_user_data_folder 指向了配置子目录 %s，已自动改为用户数据根: %s",
                p,
                p.parent,
            )
            return p.parent.resolve()
        return p

    def _load_config(self) -> None:
        if not CONFIG_PATH.exists():
            raise FileNotFoundError(
                f"缺少 {CONFIG_PATH}，请复制 data/config.example.json 并填写 Chrome 用户数据目录。"
            )
        cfg = json.loads(CONFIG_PATH.read_text("utf-8"))
        vw = int(cfg.get("viewport_width", 1280))
        vh = int(cfg.get("viewport_height", 720))
        self.viewport = {"width": max(400, vw), "height": max(300, vh)}
        ww = cfg.get("window_width")
        wh = cfg.get("window_height")
        if ww is not None and wh is not None:
            self._window_outer = {
                "width": max(400, int(ww)),
                "height": max(400, int(wh)),
            }
        else:
            # 外层窗口略大于视口，容纳标题栏与工具条（仍属固定尺寸，非最大化）
            self._window_outer = {
                "width": self.viewport["width"] + 24,
                "height": self.viewport["height"] + 120,
            }
        self.log.info(
            "视口: %dx%d，浏览器窗口: %dx%d",
            self.viewport["width"],
            self.viewport["height"],
            self._window_outer["width"],
            self._window_outer["height"],
        )

        self._browser_user_data_use_copy = bool(cfg.get("browser_user_data_use_copy", True))
        self._chrome_profile_directory = str(cfg.get("chrome_profile_directory") or "Default").strip() or "Default"
        self._ignore_https_errors = bool(cfg.get("ignore_https_errors", True))
        if self._ignore_https_errors:
            self.log.info("已启用 ignore_https_errors（缓解代理/HTTPS 解密导致的 ERR_CERT_*）")

        raw = (cfg.get("browser_user_data_folder") or "").strip()
        candidates: list[Path] = []
        if raw:
            candidates.append(Path(raw))
        bundled = (DATA_DIR / "User Data").resolve()
        if bundled.exists() and bundled not in candidates:
            candidates.append(bundled)

        chosen: Path | None = None
        for cand in candidates:
            if not cand.exists():
                continue
            root = self._resolve_chrome_user_data_root(cand, self.log)
            if not root.exists():
                continue
            if not (root / "Local State").is_file() and not (root / "Default").is_dir():
                self.log.warning(
                    "路径缺少典型 Chrome 结构（Local State / Default）: %s，仍将尝试使用",
                    root,
                )
            chosen = root
            break

        if chosen is None:
            raise FileNotFoundError(
                f"未找到可用的 Chrome 用户数据目录。请在 {CONFIG_PATH} 中设置 browser_user_data_folder，"
                f"或将完整「User Data」文件夹放到 {bundled}；须先完全退出 Chrome 再启动本服务。"
            )
        self.browser_user_data_dir = str(chosen)
        self.log.info(
            "浏览器用户数据根目录: %s（复制到临时目录: %s，配置档: %s）",
            chosen,
            self._browser_user_data_use_copy,
            self._chrome_profile_directory,
        )

    def _load_login_info(self) -> None:
        path = LOGIN_INFO_PATH if LOGIN_INFO_PATH.exists() else LOGIN_EXAMPLE_PATH
        if not path.exists():
            raise FileNotFoundError("缺少 data/login_info.example.json")
        data = json.loads(path.read_text("utf-8"))
        self.start_url: str = data.get("url") or CNKI_HOME
        self.local_storage: dict = data.get("local_storage", {})
        self.session_storage: dict = data.get("session_storage", {})
        self.raw_cookies: list[dict] = data.get("cookies", [])
        self.log.info("已加载登录信息: %s", path.name)

    def _copy_profile_tree(self, src: Path, dst: Path) -> None:
        """复制用户配置目录；跳过锁定/缓存项；单文件失败时记录并继续。"""

        def ignore(_directory: str, entries: list[str]) -> list[str]:
            out: list[str] = []
            for e in entries:
                if e in self._SKIP_COPY_DIRS or e in self._SKIP_ENTRY_NAMES:
                    out.append(e)
                    continue
                if e.endswith(".lock") or e.endswith(".LOCK"):
                    out.append(e)
                    continue
            return out

        shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)

    def _prepare_user_data_dir(self) -> Path:
        """
        返回须传给 launch_persistent_context(user_data_dir=...) 的路径。

        复制到临时目录时：数据在 temp_parent / profile_name（例如 .../User Data），
        Chromium 要求 user_data_dir 指向**该层**（含 Local State、Default），不能指向上级的 temp_parent。
        """
        assert self.browser_user_data_dir
        src = Path(self.browser_user_data_dir).resolve()
        if not self._browser_user_data_use_copy:
            self._temp_user_data_dir = None
            return src

        profile_name = src.name
        temp_parent = Path(tempfile.mkdtemp(prefix="cnki_chrome_"))
        temp_profile = temp_parent / profile_name

        self.log.info("复制用户数据 %s → %s（启动目录: %s）", src, temp_profile, temp_profile)
        try:
            self._copy_profile_tree(src, temp_profile)
        except shutil.Error as e:
            self.log.warning("copytree 部分失败，改用容错复制: %s", e)
            if temp_profile.exists():
                shutil.rmtree(temp_profile, ignore_errors=True)
            self._copy_profile_tree_relaxed(src, temp_profile)
        self._temp_user_data_dir = temp_parent
        return temp_profile

    def _copy_profile_tree_relaxed(self, src: Path, dst: Path) -> None:
        """逐文件复制，权限/占用错误时跳过该文件。"""

        def should_skip(rel: Path) -> bool:
            name = rel.name
            if name in self._SKIP_ENTRY_NAMES:
                return True
            if name.endswith(".lock") or name.endswith(".LOCK"):
                return True
            for part in rel.parts:
                if part in self._SKIP_COPY_DIRS:
                    return True
            return False

        copied = 0
        skipped = 0
        for path in src.rglob("*"):
            try:
                rel = path.relative_to(src)
            except ValueError:
                continue
            if should_skip(rel):
                skipped += 1
                continue
            target = dst / rel
            try:
                if path.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target, follow_symlinks=False)
                    copied += 1
            except OSError as e:
                skipped += 1
                self.log.debug("跳过 %s: %s", path, e)
        self.log.info("容错复制完成: 文件约 %d 个，跳过项 %d", copied, skipped)

    async def _inject_storage(self, page: Page, storage_type: str, data: dict) -> None:
        for key, value in data.items():
            val_json = json.dumps(value if isinstance(value, str) else json.dumps(value))
            await page.evaluate(
                f"{storage_type}.setItem({json.dumps(key)}, {val_json})"
            )

    _BROWSERISH_HEADERS = {
        "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    }

    async def _goto_navigate(self, page: Page, url: str, *, timeout: float = 120_000) -> None:
        """打开 URL。CNKI 等站点偶发主文档 net::ERR_HTTP_RESPONSE_CODE_FAILURE，commit 阶段即可视为导航成功。"""
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return
        except PlaywrightError as e:
            if "ERR_HTTP_RESPONSE_CODE_FAILURE" not in str(e):
                raise
            self.log.warning(
                "goto(domcontentloaded) 遇 HTTP 响应码类错误，改用 wait_until=commit: %s",
                str(e)[:400],
            )
            await page.goto(url, wait_until="commit", timeout=timeout)
            try:
                await page.wait_for_load_state(
                    "domcontentloaded", timeout=min(60_000.0, timeout)
                )
            except PlaywrightError as e2:
                self.log.warning("commit 后等待 DOM 超时，继续后续步骤: %s", e2)

    async def _launch_browser(self) -> None:
        stealth = Stealth()
        w, h = self._window_outer["width"], self._window_outer["height"]
        chrome_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--no-first-run",
            "--no-default-browser-check",
            f"--profile-directory={self._chrome_profile_directory}",
            f"--window-size={w},{h}",
            "--window-position=80,80",
        ]
        context_opts = dict(
            viewport=dict(self.viewport),
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            ignore_https_errors=self._ignore_https_errors,
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )

        user_data_launch_dir = await asyncio.to_thread(self._prepare_user_data_dir)
        self._pw = await async_playwright().start()
        persistent_opts = dict(headless=False, args=chrome_args, **context_opts)

        async def _try_launch(channel: str | None) -> BrowserContext:
            kwargs = dict(
                user_data_dir=str(user_data_launch_dir),
                **persistent_opts,
            )
            if channel:
                kwargs["channel"] = channel
            return await self._pw.chromium.launch_persistent_context(**kwargs)

        last_err: Exception | None = None
        for channel in ("chrome", None):
            try:
                self._context = await _try_launch(channel)
                self.log.info(
                    "已启动%s（user_data_dir=%s）",
                    "系统 Chrome" if channel else "Chromium",
                    user_data_launch_dir,
                )
                last_err = None
                break
            except Exception as e:
                last_err = e
                self.log.warning("持久化启动失败 (%s): %s", channel or "chromium", e)

        if last_err is not None and self._browser_user_data_use_copy:
            tp = self._temp_user_data_dir
            if tp and tp.exists():
                shutil.rmtree(tp, ignore_errors=True)
            self._temp_user_data_dir = None
            self.log.warning(
                "复制目录启动失败，容错：改为直接使用源用户数据目录（请务必已关闭所有 Chrome 窗口）"
            )
            user_data_launch_dir = Path(self.browser_user_data_dir).resolve()
            for channel in ("chrome", None):
                try:
                    self._context = await _try_launch(channel)
                    self.log.info("已用源目录启动成功: %s", user_data_launch_dir)
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    self.log.warning("源目录启动仍失败 (%s): %s", channel or "chromium", e)

        if last_err is not None:
            raise RuntimeError(
                "无法启动带用户数据的浏览器。请关闭本机 Chrome 后重试，"
                "或检查 config 中 chrome_profile_directory 是否与拷贝的配置一致（多为 Default）。"
            ) from last_err

        await stealth.apply_stealth_async(self._context)
        self.page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        await self.page.set_viewport_size(self.viewport)

        pw_cookies = convert_cookies(self.raw_cookies)
        if pw_cookies and self._context:
            await self._context.add_cookies(pw_cookies)
            self.log.info("已注入 %d 条 Cookie", len(pw_cookies))

        assert self.page
        await self.page.set_extra_http_headers(dict(self._BROWSERISH_HEADERS))
        self.log.info("打开: %s", self.start_url)
        await self._goto_navigate(self.page, self.start_url, timeout=120_000)
        await self._inject_storage(self.page, "localStorage", self.local_storage)
        await self._inject_storage(self.page, "sessionStorage", self.session_storage)
        try:
            await self.page.reload(wait_until="load", timeout=120_000)
        except Exception as e:
            self.log.warning("reload: %s", e)
        await self.page.wait_for_timeout(3000)
        self._start_behavior_loop(self.page)
        self.log.info("行为伪装后台已启动（与 Web_API_Parser 一致）")

    async def _close_browser(self) -> None:
        self._stop_behavior_loop()
        try:
            if self._context:
                await self._context.close()
            elif self._browser:
                await self._browser.close()
        except Exception:
            pass
        try:
            if self._stealth_cm:
                await self._stealth_cm.__aexit__(None, None, None)
            elif self._pw:
                await self._pw.stop()
        except Exception:
            pass
        if self._temp_user_data_dir and self._temp_user_data_dir.exists():
            shutil.rmtree(self._temp_user_data_dir, ignore_errors=True)

    async def _frame_with_selector(self, selector: str) -> Frame | None:
        page = self.page
        assert page
        try:
            if await page.main_frame.query_selector(selector):
                return page.main_frame
        except Exception:
            pass
        for fr in page.frames:
            if fr == page.main_frame:
                continue
            try:
                if await fr.query_selector(selector):
                    return fr
            except Exception:
                continue
        return None

    async def _wait_frame_selector(self, selector: str, timeout: float = 60_000) -> Frame:
        deadline = asyncio.get_event_loop().time() + timeout / 1000
        while asyncio.get_event_loop().time() < deadline:
            fr = await self._frame_with_selector(selector)
            if fr:
                return fr
            await asyncio.sleep(0.4)
        raise TimeoutError(f"超时未找到含 {selector!r} 的 frame")

    async def _human_click_in_frame(self, frame: Frame, selector: str) -> None:
        """与 Web_API_Parser 类似：贝塞尔移入视口坐标后点击（iframe 内元素 bounding_box 为视口坐标）。"""
        page = self.page
        assert page
        await frame.wait_for_selector(selector, state="visible", timeout=30_000)
        el = await frame.query_selector(selector)
        if not el:
            await frame.click(selector, timeout=15_000)
            return
        box = await el.bounding_box()
        if not box:
            await frame.click(selector, timeout=15_000)
            return
        cx = box["x"] + box["width"] * random.uniform(0.3, 0.7)
        cy = box["y"] + box["height"] * random.uniform(0.3, 0.7)
        await self._human_mouse_move(page, cx, cy)
        await self._human_pause(page, 50, 200)
        await page.mouse.click(cx, cy)

    async def _wait_input_text_ready(self, frame: Frame, selector: str, expect: str) -> None:
        """等待输入框内容与预期一致或包含预期，避免尚未填入就点击搜索。"""
        page = self.page
        assert page
        exp = expect.strip()
        for _ in range(28):
            try:
                ok = await frame.evaluate(
                    """({ sel, exp }) => {
                      const el = document.querySelector(sel);
                      if (!el) return false;
                      const tag = el.tagName.toLowerCase();
                      let v = '';
                      if (tag === 'textarea' || tag === 'input')
                        v = (el.value || '').trim();
                      else
                        v = (el.innerText || '').trim();
                      return v === exp || v.includes(exp);
                    }""",
                    {"sel": selector, "exp": exp},
                )
                if ok:
                    return
            except Exception:
                pass
            await page.wait_for_timeout(130)
        self.log.debug("输入内容未在时限内与预期完全匹配，继续后续步骤: %r", exp[:48])

    async def _fill_search_input(self, text: str, use_txt_search: bool) -> tuple[Frame, str]:
        page = self.page
        assert page
        if use_txt_search:
            selectors = ["#txt_search"]
        else:
            selectors = ["textarea.search-input", ".search-input"]
        last_err: Exception | None = None
        for sel in selectors:
            try:
                frame = await self._wait_frame_selector(sel, 90_000)
                await self._human_click_in_frame(frame, sel)
                await self._human_pause(page, 450, 1100)
                await frame.fill(sel, "")
                await self._human_pause(page, 200, 500)
                await frame.fill(sel, text)
                await self._wait_input_text_ready(frame, sel, text)
                await self._human_pause(page, 650, 1400)
                return frame, sel
            except Exception as e:
                last_err = e
                self.log.debug("填充搜索框尝试 %s 失败: %s", sel, e)
        raise RuntimeError(f"无法填入搜索框: {selectors}") from last_err

    @staticmethod
    def _is_port_in_use(err: OSError) -> bool:
        if err.errno == errno.EADDRINUSE:
            return True
        if getattr(err, "winerror", None) == 10048:
            return True
        return False

    @staticmethod
    def _local_bind_port_from_netstat_field(local_addr: str) -> int | None:
        """解析 netstat 本地地址列中的端口（避免 ':80' 误匹配 ':8080'）。"""
        s = local_addr.strip()
        if not s:
            return None
        if "]:" in s:
            _, _, tail = s.rpartition("]:")
            try:
                return int(tail)
            except ValueError:
                return None
        if ":" in s:
            try:
                return int(s.rsplit(":", 1)[-1])
            except ValueError:
                return None
        return None

    def _kill_listeners_on_port(self, port: int) -> None:
        """绑定前结束占用该 TCP 端口的监听进程（当前用户权限内）。"""
        my_pid = os.getpid()
        pids: set[int] = set()

        if sys.platform == "win32":
            try:
                r = subprocess.run(
                    ["netstat", "-ano"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
            except (FileNotFoundError, subprocess.TimeoutExpired) as e:
                self.log.warning("无法枚举端口占用（netstat）: %s", e)
                return
            for line in r.stdout.splitlines():
                if "LISTENING" not in line:
                    continue
                parts = line.split()
                if len(parts) < 5:
                    continue
                local_addr = parts[1]
                if self._local_bind_port_from_netstat_field(local_addr) != port:
                    continue
                try:
                    pids.add(int(parts[-1]))
                except ValueError:
                    continue
        else:
            try:
                r = subprocess.run(
                    ["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
            except FileNotFoundError:
                self.log.debug("未安装 lsof，跳过 Unix 下端口清理")
                return
            except subprocess.TimeoutExpired as e:
                self.log.warning("lsof 超时: %s", e)
                return
            for tok in r.stdout.split():
                try:
                    pids.add(int(tok.strip()))
                except ValueError:
                    continue

        for pid in sorted(pids):
            if pid == my_pid:
                continue
            try:
                if sys.platform == "win32":
                    k = subprocess.run(
                        ["taskkill", "/PID", str(pid), "/F"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                    )
                    if k.returncode == 0:
                        self.log.info("已结束占用端口 %s 的进程 PID=%s", port, pid)
                    else:
                        self.log.warning(
                            "结束 PID=%s 失败 (rc=%s): %s",
                            pid,
                            k.returncode,
                            (k.stderr or k.stdout or "").strip()[:200],
                        )
                else:
                    os.kill(pid, signal.SIGKILL)
                    self.log.info("已结束占用端口 %s 的进程 PID=%s", port, pid)
            except ProcessLookupError:
                pass
            except PermissionError as e:
                self.log.warning("无权限结束 PID=%s: %s", pid, e)

    async def _submit_search_enter(self, frame: Frame, selector: str) -> None:
        """在已填好的输入框上聚焦并按 Enter 触发搜索（不点 .search-btn）。"""
        page = self.page
        assert page
        await self._human_pause(page, 350, 800)
        await frame.focus(selector)
        await self._human_pause(page, 280, 700)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(1800)

    async def _submit_search_enter_init(self) -> None:
        """初始化：多次「填词 + Enter」，直到出现结果表。"""
        page = self.page
        assert page
        max_attempts = 8
        for attempt in range(1, max_attempts + 1):
            await self._human_pause(page, 400, 1000)
            try:
                frame, sel = await self._fill_search_input(INIT_PLACEHOLDER, use_txt_search=False)
            except Exception as e:
                self.log.warning("初始化：第 %d 轮填词失败: %s", attempt, e)
                await page.wait_for_timeout(2000 * min(attempt, 4))
                continue
            try:
                await frame.focus(sel)
                await self._human_pause(page, 300, 750)
                await page.keyboard.press("Enter")
            except Exception as e:
                self.log.warning("初始化：第 %d 次按 Enter 失败: %s", attempt, e)
                await page.wait_for_timeout(2500 * min(attempt, 5))
                continue
            settle = 2200 + 350 * attempt
            await page.wait_for_timeout(settle)
            hit = await self._frame_with_selector(".result-table-list tbody tr")
            if hit:
                self.log.info("初始化搜索：第 %d 次 Enter 后出现结果表", attempt)
                return
            self.log.debug("初始化：第 %d 次 Enter 后未见结果，将重试", attempt)
            await page.wait_for_timeout(800 * attempt)
        raise RuntimeError(
            f"初始化失败：已尝试 {max_attempts} 次 Enter 搜索，仍未出现 .result-table-list 结果"
        )

    async def _apply_sort(self, sort_id: str) -> None:
        if sort_id not in SORT_IDS:
            return
        page = self.page
        assert page
        li_sel = f"#toolbar-col #orderList li#{sort_id}"
        frame = await self._frame_with_selector("#orderList")
        if not frame:
            self.log.warning("未找到排序工具栏，跳过 sort=%s", sort_id)
            return
        try:
            await self._human_click_in_frame(frame, li_sel)
            await page.wait_for_timeout(2000)
        except Exception as e:
            self.log.warning("点击排序失败 %s: %s", sort_id, e)

    async def initialize_cnki(self) -> None:
        self._behavior_paused = True
        try:
            assert self.page
            await self._human_pause(self.page, 200, 800)
            await self._submit_search_enter_init()
            frame = await self._wait_frame_selector(".result-table-list tbody tr", 120_000)
            await frame.wait_for_selector(".result-table-list tbody tr", timeout=5_000)
            self._initialized = True
            self.log.info("初始化检索完成（占位词: %s）", INIT_PLACEHOLDER)
        finally:
            self._behavior_paused = False

    async def search(self, query: str, sort: str | None) -> list[dict[str, Any]]:
        if not query.strip():
            raise ValueError("query 为空")
        self._behavior_paused = True
        try:
            assert self.page
            await self._human_pause(self.page, 200, 800)
            fr, sel = await self._fill_search_input(query.strip(), use_txt_search=True)
            await self._submit_search_enter(fr, sel)
            frame = await self._wait_frame_selector(".result-table-list tbody tr", 120_000)
            if sort and sort in SORT_IDS:
                await self._apply_sort(sort)
                if self.page:
                    await self.page.wait_for_timeout(2500)
                frame = await self._wait_frame_selector(".result-table-list tbody tr", 60_000)
            rows = await frame.evaluate(
            """() => {
              const out = [];
              for (const tr of document.querySelectorAll('.result-table-list tbody tr')) {
                const cb = tr.querySelector('input.cbItem');
                const titleA = tr.querySelector('td.name a.fz14');
                const authorAs = tr.querySelectorAll('td.author a.KnowledgeNetLink, td.author a');
                const authors = Array.from(authorAs).map(a => a.textContent.trim()).filter(Boolean);
                const sourceCell = tr.querySelector('td.source');
                const dateEl = tr.querySelector('td.date');
                const typeSpan = tr.querySelector('td.data span');
                const titleText = titleA ? titleA.innerText.replace(/\\s+/g, ' ').trim() : '';
                out.push({
                  filename_token: cb ? cb.value : null,
                  title: titleText,
                  abstract_url: titleA ? titleA.href : null,
                  authors,
                  source: sourceCell ? sourceCell.textContent.replace(/\\s+/g, ' ').trim() : '',
                  publish_time: dateEl ? dateEl.textContent.trim() : '',
                  doc_type: typeSpan ? typeSpan.textContent.trim() : '',
                });
              }
              return out;
            }"""
            )
            self.log.info("搜索 %r 得到 %d 条", query[:60], len(rows))
            return rows
        finally:
            self._behavior_paused = False

    def _venv_python(self) -> Path | None:
        if sys.platform == "win32":
            p = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
        else:
            p = ROOT_DIR / ".venv" / "bin" / "python"
        return p if p.exists() else None

    def _run_caj2pdf(self, caj_path: Path, pdf_path: Path) -> None:
        caj_path = caj_path.resolve()
        pdf_path = pdf_path.resolve()
        candidates = [
            ["caj2pdf", "convert", str(caj_path), "-o", str(pdf_path)],
            [sys.executable, "-m", "caj2pdf", "convert", str(caj_path), "-o", str(pdf_path)],
            ["caj2pdf", "convert", str(caj_path)],
            [sys.executable, "-m", "caj2pdf", "convert", str(caj_path)],
        ]
        for cmd in candidates:
            try:
                r = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=600,
                    cwd=str(caj_path.parent),
                )
                if r.returncode != 0:
                    self.log.debug("caj2pdf rc=%s %s", r.returncode, (r.stderr or r.stdout)[:400])
                    continue
                if pdf_path.exists():
                    return
                alt = caj_path.with_suffix(".pdf")
                if alt.exists() and alt.resolve() != pdf_path.resolve():
                    shutil.move(str(alt), str(pdf_path))
                    return
                if alt.exists():
                    return
            except FileNotFoundError:
                continue
            except Exception as e:
                self.log.warning("caj2pdf: %s", e)
        raise RuntimeError(
            "CAJ 转 PDF 失败。请安装: pip install \"git+https://github.com/caj2pdf/caj2pdf.git\" "
            "并确保命令 caj2pdf 可用。"
        )

    def _run_pdf_to_md(self, pdf_path: Path, md_path: Path) -> None:
        vpy = self._venv_python()
        script = ROOT_DIR / "pdf_to_md.py"
        if not vpy:
            raise RuntimeError("未找到 .venv，请在项目根执行: python -m venv .venv && pip install docling")
        if not script.exists():
            raise RuntimeError("缺少 pdf_to_md.py")
        r = subprocess.run(
            [str(vpy), str(script), str(pdf_path), str(md_path)],
            capture_output=True,
            text=True,
            timeout=3600,
        )
        if r.returncode != 0:
            raise RuntimeError(f"docling 转换失败: {(r.stderr or r.stdout)[:800]}")

    async def _query_selector_all_frames(self, selector: str, page: Page | None = None):
        """在指定页（默认主业务页）的主文档与各 iframe 中查找第一个匹配元素。"""
        pg = page if page is not None else self.page
        assert pg
        el = await pg.query_selector(selector)
        if el:
            return el
        for fr in pg.frames:
            if fr == pg.main_frame:
                continue
            try:
                el = await fr.query_selector(selector)
                if el:
                    return el
            except Exception:
                continue
        return None

    async def download_paper(self, url: str, to_markdown: bool) -> dict[str, Any]:
        main = self.page
        assert main
        context = main.context
        work: Page | None = None
        self._behavior_paused = True
        try:
            work = await context.new_page()
            await work.set_viewport_size(self.viewport)
            await work.set_extra_http_headers(dict(self._BROWSERISH_HEADERS))
            await self._human_pause(work, 200, 800)
            DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^\w\-]+", "_", url.split("?", 1)[0][-40:])[:60]
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            base = DOWNLOADS_DIR / f"{ts}_{safe}"

            await self._goto_navigate(work, url, timeout=120_000)
            await work.wait_for_timeout(2000)

            pdf_btn = await self._query_selector_all_frames("#pdfDown", work)
            caj_btn = await self._query_selector_all_frames("#cajDown", work)
            ext = ".pdf"
            target_btn = pdf_btn or caj_btn
            if not target_btn:
                raise RuntimeError(
                    "新标签页中未找到 #pdfDown 或 #cajDown（请使用下载/原版阅读链接，或摘要页需先跳转至下载页）"
                )

            if not pdf_btn and caj_btn:
                ext = ".caj"

            box = await target_btn.bounding_box()
            if box:
                cx = box["x"] + box["width"] * random.uniform(0.3, 0.7)
                cy = box["y"] + box["height"] * random.uniform(0.3, 0.7)
                await self._human_mouse_move(work, cx, cy)
                await self._human_pause(work, 50, 200)

            async with work.expect_download(timeout=120_000) as dl_info:
                await target_btn.click()
            download = await dl_info.value
            saved = Path(str(base) + ext)
            await download.save_as(str(saved))
            self.log.info("已保存（新标签页）: %s", saved)

            result: dict[str, Any] = {"path": str(saved), "format": ext.lstrip(".")}

            if ext == ".caj":
                pdf_out = Path(str(base) + ".pdf")
                await asyncio.to_thread(self._run_caj2pdf, saved, pdf_out)
                result["pdf_path"] = str(pdf_out)
                saved = pdf_out
                result["format"] = "pdf"

            if to_markdown:
                md_path = Path(str(base) + ".md")
                await asyncio.to_thread(self._run_pdf_to_md, saved, md_path)
                result["markdown_path"] = str(md_path)

            return result
        finally:
            if work is not None:
                try:
                    await work.close()
                except Exception as e:
                    self.log.debug("关闭论文下载标签页: %s", e)
            self._behavior_paused = False

    def _register_routes(self) -> None:
        self._app.router.add_get("/health", self._handle_health)
        self._app.router.add_post("/v1/search", self._handle_search)
        self._app.router.add_post("/v1/paper", self._handle_paper)

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ready" if self.page and self._initialized else "starting",
                "http_listening": True,
                "browser_ready": self.page is not None,
                "initialized": self._initialized,
                "browser_queue_waiting": self._browser_queue_waiting,
            }
        )

    async def _handle_search(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求体须为 JSON"}, status=400)
        if self.page is None:
            return web.json_response(
                {"error": "浏览器尚在启动中，请数秒后再试"},
                status=503,
            )
        query = (body.get("query") or "").strip()
        sort = body.get("sort")
        sort_str = str(sort).strip() if sort is not None else ""
        if sort_str and sort_str not in SORT_IDS:
            return web.json_response(
                {"error": f"sort 须为 {sorted(SORT_IDS)} 之一"},
                status=400,
            )
        try:
            async def _do() -> web.Response:
                if not self._initialized:
                    await self.initialize_cnki()
                rows = await self.search(query, sort_str or None)
                return web.json_response({"count": len(rows), "items": rows})

            return await self._run_browser_exclusive(_do())
        except Exception as e:
            tb = traceback.format_exc()
            self.log.error("search: %s\n%s", e, tb)
            return web.json_response({"error": str(e), "traceback": tb}, status=500)

    async def _handle_paper(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求体须为 JSON"}, status=400)
        url = (body.get("url") or "").strip()
        if not url:
            return web.json_response({"error": "缺少 url"}, status=400)
        if self.page is None:
            return web.json_response(
                {"error": "浏览器尚在启动中，请数秒后再试"},
                status=503,
            )
        to_md = bool(body.get("to_markdown"))
        try:
            result = await self._run_browser_exclusive(self.download_paper(url, to_md))
            return web.json_response(result)
        except Exception as e:
            tb = traceback.format_exc()
            self.log.error("paper: %s\n%s", e, tb)
            return web.json_response({"error": str(e), "traceback": tb}, status=500)

    async def start(self) -> None:
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        self._kill_listeners_on_port(self.port)
        # 先绑定 HTTP，再启浏览器：避免「搜完 CNKI 才 bind」造成误以为搜索占用了端口。
        # 原先日志「启动 CNKI 服务 port=8787」出现在 bind 之前，易误解为已在监听。
        self.log.info("准备绑定 HTTP 端口 %s（成功后再启动 Chrome）", self.port)
        runner = web.AppRunner(self._app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", self.port)
        try:
            await site.start()
        except OSError as e:
            await runner.cleanup()
            if self._is_port_in_use(e):
                raise RuntimeError(
                    f"端口 {self.port} 已被占用（多为另一实例 cnki_service 或 test 脚本未关）。"
                    "请结束占用进程，或改 default_port / --port。"
                ) from e
            raise
        self.log.info("HTTP 已监听 http://127.0.0.1:%s（正在启动浏览器…）", self.port)

        try:
            await self._launch_browser()
            await self._run_browser_exclusive(self.initialize_cnki())
            self.log.info("浏览器与初始化检索已完成，API 可正常使用")
            while True:
                await asyncio.sleep(3600)
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await runner.cleanup()
            await self._close_browser()


def main() -> None:
    parser = argparse.ArgumentParser(description="CNKI 检索本地服务")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    port = args.port
    if port is None and CONFIG_PATH.exists():
        try:
            port = int(json.loads(CONFIG_PATH.read_text("utf-8")).get("default_port", 8787))
        except Exception:
            port = 8787
    if port is None:
        port = 8787
    try:
        asyncio.run(CNKIService(port=port).start())
    except RuntimeError as e:
        print(f"启动失败: {e}", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        print(f"启动失败: {e}", file=sys.stderr)
        sys.exit(1)
    except PlaywrightError as e:
        print(f"启动失败（浏览器/页面）: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
