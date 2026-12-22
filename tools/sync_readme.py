#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 bucket/ 下的清单同步成 README 里的收录表格。

用法:
  python3 tools/sync_readme.py          # 写入 README
  python3 tools/sync_readme.py --check  # 只检查是否同步（CI 用，退出码非 0 表示不同步）
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
BUCKET = ROOT / "bucket"
START = "<!-- LIST:START -->"
END = "<!-- LIST:END -->"


def collect():
    rows = []
    for p in sorted(BUCKET.glob("*.json")):
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"! {p.name}: {exc}", file=sys.stderr)
            continue
        home = m.get("homepage", "")
        name = m.get("description", "") or p.stem
        rows.append((p.stem, m.get("version", ""), name, home, m.get("license", "")))
    return rows


def render(rows):
    lines = [START, ""]
    lines.append("共收录 **%d** 个软件。" % len(rows))
    lines.append("")
    lines.append("| 应用名 | 说明 | 版本 | 许可 | 安装命令 |")
    lines.append("|--------|------|------|------|----------|")
    for app, ver, desc, home, lic in rows:
        desc = desc.replace("|", "\\|").replace("\n", " ").strip()
        app_label = f"[{app}]({home})" if home.startswith("http") else app
        lines.append(f"| {app_label} | {desc} | {ver} | {lic} | `scoop install {app}` |")
    lines.append("")
    lines.append(END)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    block = render(collect())
    text = README.read_text(encoding="utf-8")
    if START not in text or END not in text:
        die = "README 里找不到 LIST:START / LIST:END 标记"
        print(die, file=sys.stderr)
        sys.exit(1)

    head = text[: text.index(START)]
    tail = text[text.index(END) + len(END):]
    new = head + block + tail

    if args.check:
        if new != text:
            print("README 的收录表格与 bucket/ 不同步，请运行 python3 tools/sync_readme.py")
            sys.exit(1)
        print("✓ README 收录表格已同步")
        return

    if new != text:
        README.write_text(new, encoding="utf-8")
        print("✓ README 收录表格已更新")


if __name__ == "__main__":
    main()
