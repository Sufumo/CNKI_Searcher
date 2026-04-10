from __future__ import annotations

import argparse
import asyncio
import errno
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar

from aiohttp import web
from playwright.async_api import BrowserContext, Error as PlaywrightError, Frame, Page, Playwright, async_playwright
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
DEFAULT_POOL_SIZE = 3
DEFAULT_VIEWPORT = {"width": 1280, "height": 720}
DEFAULT_WINDOW = {"width": 1304, "height": 840}

T = TypeVar("T")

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
    log.propagate = False
    log.info("日志: %s", log_file)
    return log


def convert_cookies(raw_cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in raw_cookies:
        domain = str(c.get("domain") or "").strip()
        name = c.get("name")
        value = c.get("value")
        if not domain or name is None or value is None:
            continue
        cookie: dict[str, Any] = {
            "name": str(name),
            "value": str(value),
            "domain": domain,
            "path": c.get("path", "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", False)),
            "sameSite": SAME_SITE_MAP.get(str(c.get("sameSite", "unspecified")).lower(), "None"),
        }
        if not c.get("session", True) and c.get("expirationDate"):
            try:
                cookie["expires"] = float(c["expirationDate"])
            except Exception:
                pass
        out.append(cookie)
    return out


@dataclass
class PageState:
    initialized: bool = False
    reset_required: bool = False


class PagePool:
    def __init__(
        self,
        size: int,
        create_page: Callable[[], Awaitable[Page]],
        log: logging.Logger,
    ) -> None:
        self.size = max(1, size)
        self._create_page = create_page
        self._log = log
        self._queue: asyncio.Queue[Page] = asyncio.Queue(maxsize=self.size)
        self._closed = False
        self._waiting = 0

    @property
    def waiting(self) -> int:
        return self._waiting

    @property
    def available(self) -> int:
        return self._queue.qsize()

    async def start(self) -> None:
        for _ in range(self.size):
            page = await self._create_page()
            await self._queue.put(page)

    async def _replace_page(self) -> Page:
        page = await self._create_page()
        return page

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Page]:
        if self._closed:
            raise RuntimeError("PagePool 已关闭")
        self._waiting += 1
        page = await self._queue.get()
        self._waiting -= 1
        try:
            if page.is_closed():
                self._log.warning("取到已关闭的 page，自动重建")
                page = await self._replace_page()
            yield page
        finally:
            if self._closed:
                return
            if page.is_closed():
                try:
                    new_page = await self._replace_page()
                    await self._queue.put(new_page)
                except Exception as e:
                    self._log.warning("重建 page 失败: %s", e)
            else:
                await self._queue.put(page)

    async def close(self) -> None:
        self._closed = True
        pages: list[Page] = []
        while not self._queue.empty():
            try:
                pages.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        for page in pages:
            try:
                await page.close()
            except Exception:
                pass


class CNKIService:
    _SKIP_COPY_DIRS = {
        "Cache",
        "Code Cache",
        "GPUCache",
        "Service Worker",
        "CacheStorage",
        "blob_storage",
        "ShaderCache",
        "GrShaderCache",
        "DawnGraphiteCache",
        "DawnWebGPUCache",
        "VideoDecodeStats",
        "optimization_guide_model_store",
        "BrowserMetrics",
        "Crashpad",
        "Session Storage",
        "Sessions",
        "IndexedDB",
    }
    _SKIP_ENTRY_NAMES = frozenset(
        {
            "LOCK",
            "LOG",
            "LOG.old",
            "SingletonLock",
            "SingletonCookie",
            "SingletonSocket",
            "Safe Browsing Cookies",
            "Network Action Predictor",
        }
    )
    _BROWSERISH_HEADERS = {
        "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    }

    def __init__(self, port: int):
        self.port = port
        self.log = setup_logging()
        self.browser_user_data_dir: str | None = None
        self._browser_user_data_use_copy = True
        self._chrome_profile_directory = "Default"
        self._ignore_https_errors = True
        self._pool_size = DEFAULT_POOL_SIZE
        self.viewport = dict(DEFAULT_VIEWPORT)
        self._window_outer = dict(DEFAULT_WINDOW)
        self.start_url = CNKI_HOME
        self.local_storage: dict[str, Any] = {}
        self.session_storage: dict[str, Any] = {}
        self.raw_cookies: list[dict[str, Any]] = []

        self._pw: Playwright | None = None
        self._stealth_cm: Any = None
        self._context: BrowserContext | None = None
        self._page_pool: PagePool | None = None
        self._page_state: dict[int, PageState] = {}
        self._temp_user_data_dir: Path | None = None
        self._initialized = False
        self._app = web.Application()
        self._register_routes()

        self._load_config()
        self._load_login_info()

    # ------------------------- config & bootstrap -------------------------
    @staticmethod
    def _resolve_chrome_user_data_root(path: Path, log: logging.Logger) -> Path:
        p = path.resolve()
        if (p / "Local State").is_file():
            return p
        if p.name.lower() == "default" and (p.parent / "Local State").is_file():
            log.warning("browser_user_data_folder 指向了配置子目录 %s，已自动改为用户数据根: %s", p, p.parent)
            return p.parent.resolve()
        return p

    def _load_config(self) -> None:
        if not CONFIG_PATH.exists():
            raise FileNotFoundError(f"缺少 {CONFIG_PATH}，请复制 data/config.example.json 并填写 Chrome 用户数据目录。")
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

        vw = int(cfg.get("viewport_width", DEFAULT_VIEWPORT["width"]))
        vh = int(cfg.get("viewport_height", DEFAULT_VIEWPORT["height"]))
        self.viewport = {"width": max(400, vw), "height": max(300, vh)}

        ww = cfg.get("window_width")
        wh = cfg.get("window_height")
        if ww is not None and wh is not None:
            self._window_outer = {"width": max(400, int(ww)), "height": max(400, int(wh))}
        else:
            self._window_outer = {"width": self.viewport["width"] + 24, "height": self.viewport["height"] + 120}

        self._browser_user_data_use_copy = bool(cfg.get("browser_user_data_use_copy", True))
        self._chrome_profile_directory = str(cfg.get("chrome_profile_directory") or "Default").strip() or "Default"
        self._ignore_https_errors = bool(cfg.get("ignore_https_errors", True))
        self._pool_size = max(1, int(cfg.get("page_pool_size", DEFAULT_POOL_SIZE)))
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
                self.log.warning("路径缺少典型 Chrome 结构（Local State / Default）: %s，仍将尝试使用", root)
            chosen = root
            break

        if chosen is None:
            raise FileNotFoundError(
                f"未找到可用的 Chrome 用户数据目录。请在 {CONFIG_PATH} 中设置 browser_user_data_folder，"
                f"或将完整「User Data」文件夹放到 {bundled}；须先完全退出 Chrome 再启动本服务。"
            )

        self.browser_user_data_dir = str(chosen)
        self.log.info("视口: %dx%d，浏览器窗口: %dx%d", self.viewport["width"], self.viewport["height"], self._window_outer["width"], self._window_outer["height"])
        self.log.info("浏览器用户数据根目录: %s（复制到临时目录: %s，配置档: %s）", chosen, self._browser_user_data_use_copy, self._chrome_profile_directory)
        if self._ignore_https_errors:
            self.log.info("已启用 ignore_https_errors（缓解代理/HTTPS 解密导致的 ERR_CERT_*）")
        self.log.info("页面池大小: %d", self._pool_size)

    def _load_login_info(self) -> None:
        path = LOGIN_INFO_PATH if LOGIN_INFO_PATH.exists() else LOGIN_EXAMPLE_PATH
        if not path.exists():
            raise FileNotFoundError("缺少 data/login_info.example.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.start_url = str(data.get("url") or CNKI_HOME)
        self.local_storage = data.get("local_storage", {}) or {}
        self.session_storage = data.get("session_storage", {}) or {}
        self.raw_cookies = data.get("cookies", []) or []
        self.log.info("已加载登录信息: %s", path.name)

    def _copy_profile_tree(self, src: Path, dst: Path) -> None:
        def ignore(_directory: str, entries: list[str]) -> list[str]:
            out: list[str] = []
            for e in entries:
                if e in self._SKIP_COPY_DIRS or e in self._SKIP_ENTRY_NAMES:
                    out.append(e)
                    continue
                if e.endswith(".lock") or e.endswith(".LOCK"):
                    out.append(e)
            return out

        shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)

    def _copy_profile_tree_relaxed(self, src: Path, dst: Path) -> None:
        def should_skip(rel: Path) -> bool:
            if rel.name in self._SKIP_ENTRY_NAMES:
                return True
            if rel.name.endswith(".lock") or rel.name.endswith(".LOCK"):
                return True
            return any(part in self._SKIP_COPY_DIRS for part in rel.parts)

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

    def _prepare_user_data_dir(self) -> Path:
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

    # ------------------------- page helpers -------------------------
    def _state_for(self, page: Page) -> PageState:
        key = id(page)
        st = self._page_state.get(key)
        if st is None:
            st = PageState()
            self._page_state[key] = st
        return st

    async def _new_work_page(self) -> Page:
        assert self._context is not None
        page = await self._context.new_page()
        page.set_default_timeout(30_000)
        page.set_default_navigation_timeout(120_000)
        await page.set_viewport_size(self.viewport)
        await page.set_extra_http_headers(dict(self._BROWSERISH_HEADERS))
        return page

    async def _page_has_selector(self, page: Page, selector: str) -> bool:
        try:
            if await page.main_frame.query_selector(selector):
                return True
        except Exception:
            pass
        for fr in page.frames:
            if fr == page.main_frame:
                continue
            try:
                if await fr.query_selector(selector):
                    return True
            except Exception:
                continue
        return False

    async def _find_frame_with_selector(self, page: Page, selector: str) -> Frame | None:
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

    async def _wait_frame_with_selector(self, page: Page, selector: str, timeout: float = 60_000) -> Frame:
        deadline = asyncio.get_running_loop().time() + timeout / 1000
        while asyncio.get_running_loop().time() < deadline:
            fr = await self._find_frame_with_selector(page, selector)
            if fr is not None:
                return fr
            await asyncio.sleep(0.35)
        raise TimeoutError(f"超时未找到含 {selector!r} 的 frame")

    async def _goto_navigate(self, page: Page, url: str, *, timeout: float = 120_000) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return
        except PlaywrightError as e:
            if "ERR_HTTP_RESPONSE_CODE_FAILURE" not in str(e):
                raise
            self.log.warning("goto(domcontentloaded) 遇 HTTP 响应码类错误，改用 wait_until=commit: %s", str(e)[:400])
            await page.goto(url, wait_until="commit", timeout=timeout)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=min(60_000.0, timeout))
            except PlaywrightError as e2:
                self.log.warning("commit 后等待 DOM 超时，继续后续步骤: %s", e2)

    async def _inject_storage(self, page: Page, storage_type: str, data: dict[str, Any]) -> None:
        if not data:
            return
        for key, value in data.items():
            sval = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            await page.evaluate(
                """({ storageType, key, value }) => {
                    window[storageType].setItem(key, value);
                }""",
                {"storageType": storage_type, "key": str(key), "value": sval},
            )

    async def _bootstrap_search_page(self, page: Page) -> None:
        state = self._state_for(page)
        need_reset = state.reset_required or not state.initialized or "cnki.net" not in (page.url or "")
        if need_reset:
            await self._goto_navigate(page, self.start_url, timeout=120_000)
            await self._inject_storage(page, "localStorage", self.local_storage)
            await self._inject_storage(page, "sessionStorage", self.session_storage)
            try:
                await page.reload(wait_until="load", timeout=120_000)
            except Exception as e:
                self.log.debug("bootstrap reload: %s", e)
            state.reset_required = False
            if not state.initialized:
                await self._submit_search_enter_init(page)
                state.initialized = True
                self.log.info("页面首次初始化完成")

    async def _fill_input_by_selectors(self, page: Page, selectors: list[str], text: str, timeout: float = 20_000) -> tuple[Frame, str]:
        last_err: Exception | None = None
        for sel in selectors:
            try:
                frame = await self._wait_frame_with_selector(page, sel, timeout=timeout)
                loc = frame.locator(sel).first
                await loc.wait_for(state="visible", timeout=timeout)
                await loc.fill(text)
                return frame, sel
            except Exception as e:
                last_err = e
                continue
        raise RuntimeError(f"无法填入搜索框: {selectors}") from last_err

    async def _press_enter_on_selector(self, frame: Frame, selector: str) -> None:
        loc = frame.locator(selector).first
        await loc.focus()
        await loc.press("Enter")

    async def _submit_search_enter_init(self, page: Page) -> None:
        # 仅在每个 page 首次初始化时执行一次，之后复用页面状态。
        selectors = ["textarea.search-input", ".search-input", "#txt_search"]
        frame, sel = await self._fill_input_by_selectors(page, selectors, INIT_PLACEHOLDER, timeout=60_000)
        await self._press_enter_on_selector(frame, sel)
        await page.wait_for_timeout(2500)
        await self._wait_frame_with_selector(page, ".result-table-list tbody tr", timeout=120_000)

    async def _apply_sort(self, page: Page, sort_id: str) -> None:
        if sort_id not in SORT_IDS:
            return
        li_sel = f"#toolbar-col #orderList li#{sort_id}"
        frame = await self._find_frame_with_selector(page, "#orderList")
        if frame is None:
            self.log.warning("未找到排序工具栏，跳过 sort=%s", sort_id)
            return
        try:
            await frame.locator(li_sel).first.click(timeout=15_000)
            await page.wait_for_timeout(1800)
        except Exception as e:
            self.log.warning("点击排序失败 %s: %s", sort_id, e)

    async def _query_rows(self, frame: Frame) -> list[dict[str, Any]]:
        return await frame.evaluate(
            """() => {
              const out = [];
              const rows = document.querySelectorAll('.result-table-list tbody tr');
              for (const tr of rows) {
                const cb = tr.querySelector('input.cbItem');
                const titleA = tr.querySelector('td.name a.fz14');
                const authorAs = tr.querySelectorAll('td.author a.KnowledgeNetLink, td.author a');
                const authors = Array.from(authorAs).map(a => (a.textContent || '').trim()).filter(Boolean);
                const sourceCell = tr.querySelector('td.source');
                const dateEl = tr.querySelector('td.date');
                const typeSpan = tr.querySelector('td.data span');
                const titleText = titleA ? (titleA.innerText || '').replace(/\\s+/g, ' ').trim() : '';
                out.push({
                  filename_token: cb ? cb.value : null,
                  title: titleText,
                  abstract_url: titleA ? titleA.href : null,
                  authors,
                  source: sourceCell ? (sourceCell.textContent || '').replace(/\\s+/g, ' ').trim() : '',
                  publish_time: dateEl ? (dateEl.textContent || '').trim() : '',
                  doc_type: typeSpan ? (typeSpan.textContent || '').trim() : '',
                });
              }
              return out;
            }"""
        )

    # ------------------------- browser lifecycle -------------------------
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

        async def _try_launch(channel: str | None) -> BrowserContext:
            kwargs = dict(user_data_dir=str(user_data_launch_dir), headless=False, args=chrome_args, **context_opts)
            if channel:
                kwargs["channel"] = channel
            return await self._pw.chromium.launch_persistent_context(**kwargs)

        last_err: Exception | None = None
        for channel in ("chrome", None):
            try:
                self._context = await _try_launch(channel)
                self.log.info("已启动%s（user_data_dir=%s）", "系统 Chrome" if channel else "Chromium", user_data_launch_dir)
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
            self.log.warning("复制目录启动失败，回退为直接使用源用户数据目录（请务必已关闭所有 Chrome 窗口）")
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

        if last_err is not None or self._context is None:
            raise RuntimeError(
                "无法启动带用户数据的浏览器。请关闭本机 Chrome 后重试，或检查 config 中 chrome_profile_directory 是否与拷贝的配置一致（多为 Default）。"
            ) from last_err

        await stealth.apply_stealth_async(self._context)

        pw_cookies = convert_cookies(self.raw_cookies)
        if pw_cookies:
            await self._context.add_cookies(pw_cookies)
            self.log.info("已注入 %d 条 Cookie", len(pw_cookies))

        self._page_pool = PagePool(self._pool_size, self._new_work_page, self.log)
        await self._page_pool.start()
        self.log.info("页面池初始化完成: %d", self._pool_size)

        # 预热第一个页面，尽早把登录态和搜索输入校准好。
        async with self._page_pool.acquire() as page:
            await self._bootstrap_search_page(page)

        self._initialized = True

    async def _close_browser(self) -> None:
        try:
            if self._page_pool is not None:
                await self._page_pool.close()
        except Exception:
            pass
        try:
            if self._context is not None:
                await self._context.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        if self._temp_user_data_dir and self._temp_user_data_dir.exists():
            shutil.rmtree(self._temp_user_data_dir, ignore_errors=True)

    # ------------------------- business actions -------------------------
    async def search(self, query: str, sort: str | None) -> list[dict[str, Any]]:
        if not query.strip():
            raise ValueError("query 为空")
        assert self._page_pool is not None
        async with self._page_pool.acquire() as page:
            await self._bootstrap_search_page(page)
            frame, sel = await self._fill_input_by_selectors(page, ["#txt_search", "textarea.search-input", ".search-input"], query.strip(), timeout=60_000)
            await self._press_enter_on_selector(frame, sel)
            await page.wait_for_timeout(1800)
            frame = await self._wait_frame_with_selector(page, ".result-table-list tbody tr", timeout=120_000)
            if sort and sort in SORT_IDS:
                await self._apply_sort(page, sort)
                await page.wait_for_timeout(1200)
                frame = await self._wait_frame_with_selector(page, ".result-table-list tbody tr", timeout=60_000)
            rows = await self._query_rows(frame)
            self.log.info("搜索 %r 得到 %d 条", query[:60], len(rows))
            return rows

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
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=str(caj_path.parent))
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
            'CAJ 转 PDF 失败。请安装: pip install "git+https://github.com/caj2pdf/caj2pdf.git" 并确保命令 caj2pdf 可用。'
        )

    def _run_pdf_to_md(self, pdf_path: Path, md_path: Path) -> None:
        vpy = self._venv_python()
        script = ROOT_DIR / "pdf_to_md.py"
        if not vpy:
            raise RuntimeError("未找到 .venv，请在项目根执行: python -m venv .venv && pip install docling")
        if not script.exists():
            raise RuntimeError("缺少 pdf_to_md.py")
        r = subprocess.run([str(vpy), str(script), str(pdf_path), str(md_path)], capture_output=True, text=True, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError(f"docling 转换失败: {(r.stderr or r.stdout)[:800]}")

    async def _query_selector_all_frames(self, selector: str, page: Page | None = None) -> Any:
        pg = page if page is not None else None
        if pg is None:
            raise RuntimeError("page 不可用")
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
        assert self._page_pool is not None
        base_page_state: PageState | None = None
        async with self._page_pool.acquire() as page:
            state = self._state_for(page)
            base_page_state = state
            state.reset_required = True  # 该页被导航到下载页后，回池前标记为 dirty

            work: Page = page
            context = work.context
            result: dict[str, Any] = {}
            try:
                work.set_default_timeout(30_000)
                work.set_default_navigation_timeout(120_000)
                await work.set_viewport_size(self.viewport)
                await work.set_extra_http_headers(dict(self._BROWSERISH_HEADERS))
                await self._goto_navigate(work, url, timeout=120_000)
                await work.wait_for_timeout(1500)
                DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
                safe = re.sub(r"[^\w\-]+", "_", url.split("?", 1)[0][-40:])[:60]
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                base = DOWNLOADS_DIR / f"{ts}_{safe}"

                pdf_frame = await self._find_frame_with_selector(work, "#pdfDown")
                caj_frame = await self._find_frame_with_selector(work, "#cajDown")
                if pdf_frame is not None:
                    target_frame = pdf_frame
                    target_sel = "#pdfDown"
                    ext = ".pdf"
                elif caj_frame is not None:
                    target_frame = caj_frame
                    target_sel = "#cajDown"
                    ext = ".caj"
                else:
                    raise RuntimeError("新标签页中未找到 #pdfDown 或 #cajDown（请使用下载/原版阅读链接，或摘要页需先跳转至下载页）")

                btn_locator = target_frame.locator(target_sel).first
                await btn_locator.wait_for(state="visible", timeout=30_000)

                async with work.expect_download(timeout=120_000) as dl_info:
                    await btn_locator.click()
                download = await dl_info.value
                saved = Path(str(base) + ext)
                await download.save_as(str(saved))
                self.log.info("已保存（新标签页）: %s", saved)
                result = {"path": str(saved), "format": ext.lstrip(".")}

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
                if base_page_state is not None:
                    base_page_state.reset_required = True

    # ------------------------- HTTP handlers -------------------------
    def _register_routes(self) -> None:
        self._app.router.add_get("/health", self._handle_health)
        self._app.router.add_post("/v1/search", self._handle_search)
        self._app.router.add_post("/v1/paper", self._handle_paper)

    async def _handle_health(self, _request: web.Request) -> web.Response:
        pool = self._page_pool
        return web.json_response(
            {
                "status": "ready" if self._initialized else "starting",
                "http_listening": True,
                "browser_ready": self._context is not None,
                "initialized": self._initialized,
                "page_pool_available": pool.available if pool else 0,
                "page_pool_waiting": pool.waiting if pool else 0,
                "page_pool_size": self._pool_size,
            }
        )

    async def _handle_search(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求体须为 JSON"}, status=400)
        if self._page_pool is None:
            return web.json_response({"error": "浏览器尚在启动中，请数秒后再试"}, status=503)

        query = str(body.get("query") or "").strip()
        sort = body.get("sort")
        sort_str = str(sort).strip() if sort is not None else ""
        if sort_str and sort_str not in SORT_IDS:
            return web.json_response({"error": f"sort 须为 {sorted(SORT_IDS)} 之一"}, status=400)

        try:
            rows = await asyncio.wait_for(self.search(query, sort_str or None), timeout=180)
            return web.json_response({"count": len(rows), "items": rows})
        except Exception as e:
            tb = traceback.format_exc()
            self.log.error("search: %s\n%s", e, tb)
            return web.json_response({"error": str(e), "traceback": tb}, status=500)

    async def _handle_paper(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求体须为 JSON"}, status=400)
        if self._page_pool is None:
            return web.json_response({"error": "浏览器尚在启动中，请数秒后再试"}, status=503)

        url = str(body.get("url") or "").strip()
        if not url:
            return web.json_response({"error": "缺少 url"}, status=400)
        to_md = bool(body.get("to_markdown"))

        try:
            result = await asyncio.wait_for(self.download_paper(url, to_md), timeout=1200)
            return web.json_response(result)
        except Exception as e:
            tb = traceback.format_exc()
            self.log.error("paper: %s\n%s", e, tb)
            return web.json_response({"error": str(e), "traceback": tb}, status=500)

    # ------------------------- server lifecycle -------------------------
    @staticmethod
    def _is_port_in_use(err: OSError) -> bool:
        if err.errno == errno.EADDRINUSE:
            return True
        if getattr(err, "winerror", None) == 10048:
            return True
        return False

    @staticmethod
    def _local_bind_port_from_netstat_field(local_addr: str) -> int | None:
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
        my_pid = os.getpid()
        pids: set[int] = set()
        if sys.platform == "win32":
            try:
                r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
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
                r = subprocess.run(["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=15)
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
                    k = subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
                    if k.returncode == 0:
                        self.log.info("已结束占用端口 %s 的进程 PID=%s", port, pid)
                    else:
                        self.log.warning("结束 PID=%s 失败 (rc=%s): %s", pid, k.returncode, (k.stderr or k.stdout or "").strip()[:200])
                else:
                    os.kill(pid, signal.SIGKILL)
                    self.log.info("已结束占用端口 %s 的进程 PID=%s", port, pid)
            except ProcessLookupError:
                pass
            except PermissionError as e:
                self.log.warning("无权限结束 PID=%s: %s", pid, e)

    async def start(self) -> None:
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        self._kill_listeners_on_port(self.port)
        self.log.info("准备绑定 HTTP 端口 %s（成功后再启动 Chrome）", self.port)

        runner = web.AppRunner(self._app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", self.port)
        try:
            await site.start()
        except OSError as e:
            await runner.cleanup()
            if self._is_port_in_use(e):
                raise RuntimeError(f"端口 {self.port} 已被占用（多为另一实例 cnki_service 或 test 脚本未关）。请结束占用进程，或改 default_port / --port。") from e
            raise

        self.log.info("HTTP 已监听 http://127.0.0.1:%s（正在启动浏览器…）", self.port)
        try:
            await self._launch_browser()
            self.log.info("浏览器与初始化已完成，API 可正常使用")
            while True:
                await asyncio.sleep(3600)
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await runner.cleanup()
            await self._close_browser()


def main() -> None:
    parser = argparse.ArgumentParser(description="CNKI 检索本地服务（page pool optimized）")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    port = args.port
    if port is None and CONFIG_PATH.exists():
        try:
            port = int(json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("default_port", 8787))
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
