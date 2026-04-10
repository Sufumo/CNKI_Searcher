"""使用 docling 将 PDF 转为 Markdown。由主服务通过 .venv 中的 Python 调用。"""
from __future__ import annotations

import sys
from pathlib import Path

from docling.document_converter import DocumentConverter


def main() -> None:
    if len(sys.argv) < 3:
        print("用法: pdf_to_md.py <输入.pdf> <输出.md>", file=sys.stderr)
        sys.exit(2)
    src = Path(sys.argv[1])
    out = Path(sys.argv[2])
    if not src.is_file():
        print(f"文件不存在: {src}", file=sys.stderr)
        sys.exit(1)
    converter = DocumentConverter()
    result = converter.convert(str(src.resolve()))
    out.write_text(result.document.export_to_markdown(), encoding="utf-8")


if __name__ == "__main__":
    main()
