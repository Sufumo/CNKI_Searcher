"""
探测 CNKI_searcher 全部 HTTP 接口，便于对照浏览器窗口观察服务状态。

前置: 已配置 data/config.json 并启动 python cnki_service.py

用法示例:
  python test_service_probe.py
  python test_service_probe.py --base http://127.0.0.1:8787 --query 机器学习 --sort PT
  python test_service_probe.py --paper-url \"https://bar.cnki.net/...\"
  python test_service_probe.py --paper-from-search --to-markdown
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from typing import Any

import aiohttp


def _pretty(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


async def _request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    json_body: dict | None = None,
) -> tuple[int, float, Any]:
    t0 = time.perf_counter()
    kw: dict = {}
    if json_body is not None:
        kw["json"] = json_body
    async with session.request(method, url, **kw) as resp:
        elapsed = time.perf_counter() - t0
        text = await resp.text()
        try:
            body: Any = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            body = {"_raw": text[:4000]}
        return resp.status, elapsed, body


async def amain() -> int:
    p = argparse.ArgumentParser(description="CNKI_searcher API 探测（覆盖全部路由）")
    p.add_argument("--base", default="http://127.0.0.1:8787", help="服务根地址，无尾部斜杠")
    p.add_argument("--query", default="林业发展", help="POST /v1/search 的 query")
    p.add_argument("--sort", default="", help="排序 FFD|PT|CF|DFR|ZH，空表示默认")
    p.add_argument("--paper-url", default="", help="POST /v1/paper 的 url；空则配合 --paper-from-search")
    p.add_argument(
        "--paper-from-search",
        action="store_true",
        help="用本次搜索结果第一条的 abstract_url 作为 paper",
    )
    p.add_argument("--to-markdown", action="store_true", help="POST /v1/paper 时 to_markdown=true")
    p.add_argument("--skip-paper", action="store_true", help="不调用 /v1/paper")
    args = p.parse_args()

    base = args.base.rstrip("/")
    timeout = aiohttp.ClientTimeout(total=600)

    print("=== CNKI_searcher API 探测 ===")
    print(f"base={base}\n")

    async with aiohttp.ClientSession(timeout=timeout) as session:
        # --- GET /health ---
        url = f"{base}/health"
        print(f"[1] GET {url}")
        try:
            status, elapsed, body = await _request(session, "GET", url)
        except aiohttp.ClientError as e:
            print(f"    连接失败: {e}")
            print("    请先启动 cnki_service.py，并确认端口与防火墙。")
            return 1
        print(f"    status={status} 耗时={elapsed:.2f}s")
        print(_pretty(body))
        if status != 200:
            print("    [警告] health 非 200，后续请求可能失败。")
        print()

        # --- POST /v1/search ---
        url = f"{base}/v1/search"
        search_body: dict = {"query": args.query}
        if args.sort.strip():
            search_body["sort"] = args.sort.strip()
        print(f"[2] POST {url}")
        print(f"    body={_pretty(search_body)}")
        status, elapsed, body = await _request(session, "POST", url, json_body=search_body)
        print(f"    status={status} 耗时={elapsed:.2f}s")
        print(_pretty(body))
        print()

        paper_url = (args.paper_url or "").strip()
        if args.paper_from_search and isinstance(body, dict):
            items = body.get("items") or []
            if items and isinstance(items[0], dict):
                paper_url = (items[0].get("abstract_url") or "").strip()
                if paper_url:
                    print(f"    [--paper-from-search] 选用链接: {paper_url[:120]}...")
                    print()

        # --- POST /v1/paper ---
        if args.skip_paper:
            print("[3] POST /v1/paper — 已跳过 (--skip-paper)")
            return 0 if status == 200 else 2

        if not paper_url:
            print("[3] POST /v1/paper — 跳过（未提供 --paper-url 且无可用搜索结果链接）")
            print("    可指定: --paper-url <URL> 或先成功搜索并加 --paper-from-search")
            return 0 if status == 200 else 2

        url = f"{base}/v1/paper"
        paper_body = {"url": paper_url, "to_markdown": bool(args.to_markdown)}
        print(f"[3] POST {url}")
        print(f"    body keys: url, to_markdown={paper_body['to_markdown']}")
        print(f"    url={paper_url[:200]}{'...' if len(paper_url) > 200 else ''}")
        status_p, elapsed_p, body_p = await _request(session, "POST", url, json_body=paper_body)
        print(f"    status={status_p} 耗时={elapsed_p:.2f}s")
        print(_pretty(body_p))

    return 0 if status == 200 and status_p == 200 else 2


def main() -> None:
    try:
        rc = asyncio.run(amain())
    except KeyboardInterrupt:
        rc = 130
    sys.exit(rc)


if __name__ == "__main__":
    main()
