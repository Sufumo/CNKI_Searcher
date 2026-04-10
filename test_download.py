"""测试CNKI下载和PDF转MD功能"""
import asyncio
import json
import aiohttp

async def download_and_convert():
    base = "http://127.0.0.1:8787"
    timeout = aiohttp.ClientTimeout(total=300)

    # 使用搜索到的文献链接
    paper_url = "https://kns.cnki.net/kcms2/article/abstract?v=kP7rb4MS3_iMSvV05_sI_lVaug5rKOClMyajEU0P4kwMIKgGAhduk1lQZVf0XkckmYuVZrFrgUCFFUJQyQ6ZXkNqPiv_MluSSadD3wO5SwvLWILqSm0D0QgpFpR3hV7vBQ1yjzjJatKnbeGFxx0KJ_tAHhYfPSGBPR4koFBSPO3oIb6e6rXodQ==&uniplatform=NZKPT&language=CHS"

    async with aiohttp.ClientSession(timeout=timeout) as session:
        # 下载并转为Markdown
        url = f"{base}/v1/paper"
        paper_body = {"url": paper_url, "to_markdown": True}

        print(f"下载文献并转为Markdown...")
        print(f"POST {url}")
        print(f"to_markdown=True")

        async with session.post(url, json=paper_body) as resp:
            text = await resp.text()
            try:
                body = json.loads(text) if text.strip() else {}
            except json.JSONDecodeError:
                body = {"_raw": text[:4000]}

            print(f"\n状态: {resp.status}")
            print(json.dumps(body, ensure_ascii=False, indent=2))
            return body

if __name__ == "__main__":
    asyncio.run(download_and_convert())
