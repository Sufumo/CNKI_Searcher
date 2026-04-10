"""测试CNKI搜索功能"""
import asyncio
import json
import aiohttp

async def search_cnki(query: str):
    base = "http://127.0.0.1:7780"
    timeout = aiohttp.ClientTimeout(total=120)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        # 搜索
        url = f"{base}/v1/search"
        search_body = {"query": query}

        print(f"搜索: {query}")
        print(f"POST {url}")
        print(f"body={json.dumps(search_body, ensure_ascii=False)}")

        async with session.post(url, json=search_body) as resp:
            text = await resp.text()
            try:
                body = json.loads(text) if text.strip() else {}
            except json.JSONDecodeError:
                body = {"_raw": text[:4000]}

            print(f"\n状态: {resp.status}")
            print(json.dumps(body, ensure_ascii=False, indent=2))
            return body

if __name__ == "__main__":
    import sys
    query = sys.argv[1] if len(sys.argv) > 1 else "另类数据 量化投资"
    asyncio.run(search_cnki(query))
