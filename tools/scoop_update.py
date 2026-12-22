#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scoop-bucket 维护脚本：收录 / 更新 / 校验 Scoop 清单。

只用标准库，可在 macOS / Linux / Windows(需 Python 3.8+) 运行。

用法:
  # 收录：从 GitHub 仓库链接自动生成清单（分析 release 资产，优选 portable zip）
  python3 tools/scoop_update.py add https://github.com/owner/repo
  python3 tools/scoop_update.py add https://github.com/owner/repo --name my-app
  python3 tools/scoop_update.py add https://github.com/owner/repo --exe-name App.exe

  # 收录：自研脚本（脚本文件内以 "# version: 1.2.3" 声明版本）
  python3 tools/scoop_update.py add-script scripts/foo/foo.ps1 --name foo

  # 更新：单个 / 全部清单（GitHub API 取 digest，免下载算哈希）
  python3 tools/scoop_update.py update bucket/foo.json
  python3 tools/scoop_update.py update --all --dry-run

  # 校验：清单 schema + autoupdate 模板 + 资产可达性
  python3 tools/scoop_update.py check

环境变量:
  GH_TOKEN / GITHUB_TOKEN   提升 GitHub API 配额（匿名 60 次/小时）
"""

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUCKET_DIR = ROOT / "bucket"
API = "https://api.github.com"
USER_AGENT = "scoop-bucket-maintainer"

# 下载时可执行文件的常见干扰名，按优先级排除
EXE_NOISE = re.compile(
    r"(unins|uninstall|setup|install|updater|update|crashpad|crash|vc_?redist|"
    r"vcredist|helper|helper|launcher|repair|elevate|uninstall)",
    re.I,
)
ARCH_TOKENS = {
    "64bit": (r"(x86[-_]?64|win[-_]?64|amd64|x64|win64|64bit)",),
    "32bit": (r"(x86|win[-_]?32|i386|win32|32bit)",),
    "arm64": (r"(arm64|aarch64)",),
}


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
def log(msg):
    print(msg, flush=True)


def die(msg, code=1):
    print(f"错误: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def _retry(fn, retries=3, base_delay=1.5):
    """对网络抖动重试；4xx（除 429）这类确定性错误不重试。"""
    last = None
    for attempt in range(retries):
        try:
            return fn()
        except urllib.error.HTTPError as exc:
            if exc.code not in (429,) and 400 <= exc.code < 500:
                raise
            last = exc
        except Exception as exc:  # noqa: BLE001 —— 连接重置/超时都属于可重试
            last = exc
        if attempt < retries - 1:
            time.sleep(base_delay * (attempt + 1))
    raise last


def api_get(url, accept="application/vnd.github+json"):
    def fetch():
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    return _retry(fetch)


def http_get(url, token=None):
    def fetch():
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.read()
    return _retry(fetch)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_url(url):
    data = http_get(url)
    return sha256_bytes(data), len(data)


def load_manifest(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_manifest(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
        f.write("\n")


def iter_manifests():
    return sorted(BUCKET_DIR.glob("*.json"))


def parse_github_url(url):
    """
    从仓库 URL 里取 owner/repo。

    同时支持两种形式：
    · https://github.com/owner/repo
    · https://api.github.com/repos/owner/repo/releases/latest
    """
    u = url.strip()
    m = re.match(r"^https?://api\.github\.com/repos/([^/]+)/([^/]+)", u)
    if not m:
        m = re.match(r"^https?://(?:www\.)?github\.com/([^/]+)/([^/#?]+)", u)
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if repo.endswith(".git"):
        repo = repo[:-4]
    return owner, repo


# Scoop checkver 的版本提取规则，必须与本脚本的解析完全一致，
# 否则清单版本与 checkver 探测到的版本对不上，会反复提示更新。
#
# · checkver.github 用 api.github.com 形式 + jsonpath $.tag_name：
#   这样有没有 GitHub 令牌都走 API 模式，行为一致（Scoop 默认在有令牌时
#   走 API、无令牌时走 HTML 页面，两条路径的正则默认值不同）。
# · 显式给 regex：Scoop 默认的 (?:v|V)?([\d.-]+) 会把预发布后缀
#   v1.2.3-rc1 截断成 "1.2.3-"，与清单版本对不上。
# · 允许字符集与 Scoop 的 test_version_chars 一致：^[A-Za-z0-9_.+\-]+$
CHECKVER_TAG_REGEX = "^[vV]?([A-Za-z0-9_.+\\-]+)$"

# Python 侧用同一个正则解析 tag，保证与 Scoop 提取结果完全一致
CHECKVER_TAG_RE = re.compile(CHECKVER_TAG_REGEX)


def version_from_tag(tag):
    """v1.2.3 -> 1.2.3；保留预发布后缀（v1.2.3-rc1 -> 1.2.3-rc1）。"""
    t = (tag or "").strip()
    m = CHECKVER_TAG_RE.match(t)
    return m.group(1) if m else t


def checkver_github_url(owner, repo):
    """checkver.github 用 API 形式，保证有无令牌时行为一致。"""
    return f"https://api.github.com/repos/{owner}/{repo}/releases/latest"


def arch_of_asset(name):
    """按资产名猜架构；无法判定返回 None（通用包）。"""
    low = name.lower()
    for arch, pats in ARCH_TOKENS.items():
        for pat in pats:
            if re.search(pat, low):
                return arch
    return None


# --------------------------------------------------------------------------- #
# 资产分析
# --------------------------------------------------------------------------- #
NON_WINDOWS = re.compile(
    r"(macos|mac[-_ ]?osx|osx|darwin|linux|\.deb\b|\.rpm\b|appimage|\.tar\.(gz|bz2|xz)|"
    r"web-|wasm|android|freebsd|openharmony|\.dmg|\.pkg|\.apk|appimage)",
    re.I,
)


def pick_assets(assets):
    """
    从 release 资产里挑出可安装的主资产。

    返回 (per_arch: {arch: asset}, generic: asset|None)

    规则：
    · 只看 Windows 侧的 zip/7z/exe/msi，剔除 macOS/Linux/源码/校验文件；
    · 按文件名里的架构词分组（x64/x86/arm64），同架构内优先 portable > self-contained；
    · 不带架构词的通用包记为 generic；若无显式 64bit 资产，则按 Windows 惯例把 generic 当 64bit。
    """
    def score(a):
        n = a["name"].lower()
        s = 0
        if n.endswith(".zip"):
            s += 100
        elif n.endswith(".7z"):
            s += 95
        elif n.endswith(".exe"):
            s += 60
        elif n.endswith(".msi"):
            s += 20
        if "portable" in n:
            s += 40
        if "self-contained" in n or "selfcontained" in n:
            s += 25
        if "framework-dependent" in n:
            s -= 25
        if "setup" in n or "installer" in n:
            s -= 30
        if re.search(r"(debug|symbols|dbg|checksum|sha256|\.sig$|\.asc$|\.txt$|manifest)", n):
            s -= 200
        return s

    candidates = []
    for a in assets:
        n = a["name"]
        if not n.lower().endswith((".zip", ".7z", ".exe", ".msi")):
            continue
        if NON_WINDOWS.search(n):
            continue
        candidates.append(a)
    if not candidates:
        return {}, None

    per_arch, generic = {}, None
    for a in sorted(candidates, key=lambda a: (score(a), -a.get("size", 0)), reverse=True):
        arch = arch_of_asset(a["name"])
        if arch:
            per_arch.setdefault(arch, a)
        elif generic is None:
            generic = a

    # Windows 惯例：未标架构的通用包即 x64
    if generic is not None and "64bit" not in per_arch:
        per_arch["64bit"] = generic
        generic = None

    return per_arch, generic


def url_template(url, tag, version, asset_name=""):
    """
    把实际下载 URL 转成含 $version 占位的模板。

    例: tag=v4.0.15, version=4.0.15
        .../download/v4.0.15/App-v4.0.15-Windows.zip
     → .../download/v$version/App-v$version-Windows.zip
    """
    if version and version in tag:
        tag_repl = tag.replace(version, "$version")
    elif tag[:1] in ("v", "V"):
        tag_repl = tag[0] + "$version"
    else:
        tag_repl = "$version"

    tpl = url
    if asset_name and version and version in asset_name:
        tpl = tpl.replace(asset_name, asset_name.replace(version, "$version"))
    return tpl.replace(tag, tag_repl)


def detect_exe_in_zip(data, prefer=None):
    """从 zip 字节里找主 exe（优先最浅目录、体积最大、排除干扰名）。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return None
    names = [n for n in zf.namelist() if n.lower().endswith(".exe") and not n.endswith("/")]
    if not names:
        return None
    if prefer:
        for n in names:
            if os.path.basename(n).lower() == prefer.lower():
                return n
    scored = []
    for n in names:
        base = os.path.basename(n)
        depth = n.count("/")
        size = zf.getinfo(n).file_size
        penalty = 1 if EXE_NOISE.search(base) else 0
        scored.append((penalty, depth, -size, n))
    scored.sort()
    return scored[0][3]


def asset_digest(asset):
    """GitHub API 的 digest 字段形如 sha256:abcdef...；老 release 可能没有。"""
    d = asset.get("digest") or ""
    if d.startswith("sha256:"):
        return d.split(":", 1)[1]
    return None


def resolve_hash(asset, url):
    dig = asset_digest(asset)
    if dig:
        return dig, "api-digest"
    h, _ = sha256_url(url)
    return h, "download"


def build_manifest_for_repo(owner, repo, name=None, exe_name=None, dry_run=False):
    meta = api_get(f"{API}/repos/{owner}/{repo}")
    release = api_get(f"{API}/repos/{owner}/{repo}/releases/latest")
    assets = release.get("assets", [])
    if not assets:
        die(f"{owner}/{repo} 的最新 release 没有任何资产")

    per_arch, generic = pick_assets(assets)
    tag = release["tag_name"]
    version = version_from_tag(tag)

    manifest = {
        "version": version,
        "description": (meta.get("description") or "").strip() or f"{repo} on GitHub",
        "homepage": meta.get("homepage") or f"https://github.com/{owner}/{repo}",
        "license": (meta.get("license") or {}).get("spdx_id") or "Unknown",
        "checkver": {
            "github": checkver_github_url(owner, repo),
            "jsonpath": "$.tag_name",
            "regex": CHECKVER_TAG_REGEX,
        },
    }

    def arch_block(pairs):
        blk = {}
        for arch, asset in pairs:
            url = asset["browser_download_url"]
            h, _ = resolve_hash(asset, url)
            blk[arch] = {
                "url": url,
                "hash": f"sha256:{h}",
            }
        return blk

    def tpl(asset):
        return url_template(asset["browser_download_url"], tag, version, asset["name"])

    if per_arch:
        manifest["architecture"] = arch_block(per_arch.items())
        manifest["autoupdate"] = {
            "architecture": {arch: {"url": tpl(asset)} for arch, asset in per_arch.items()}
        }
        main_asset = per_arch.get("64bit") or next(iter(per_arch.values()))
    else:
        asset = generic
        url = asset["browser_download_url"]
        h, _ = resolve_hash(asset, url)
        manifest["url"] = url
        manifest["hash"] = f"sha256:{h}"
        manifest["autoupdate"] = {"url": tpl(asset)}
        main_asset = asset

    # bin / shortcuts
    # Scoop 的 bin / pre_install 都按架构分别解析（arch_specific），
    # 所以多架构且各架构 exe 名不同时，必须写进 architecture 块里。
    def stable_name(filename):
        """
        去掉文件名里的版本号，得到升级后依然有效的稳定名。

        例: ContextMenuMgrPlus-1.9.1-x64-self-contained-portable.exe
         → ContextMenuMgrPlus-x64-self-contained-portable.exe
        """
        base = os.path.basename(filename)
        if not version or version not in base:
            return base
        s = re.sub(re.escape(version), "", base)
        s = re.sub(r"[-_. ]{2,}", "-", s)   # 折叠删除版本号后残留的连续分隔符
        s = s.strip("-_. ")
        if s.lower().endswith(".exe") and s != base:
            return s
        return base

    def probe_exe(asset):
        if exe_name:
            return exe_name
        n = asset["name"].lower()
        if n.endswith((".zip", ".7z")):
            try:
                data = http_get(asset["browser_download_url"])
                return detect_exe_in_zip(data)
            except Exception as exc:  # noqa: BLE001
                log(f"  ! zip 探测失败 ({asset['name']}): {exc}")
                return None
        if n.endswith(".exe"):
            return asset["name"]
        return None

    per_arch_exe = {}
    if per_arch:
        for arch, asset in per_arch.items():
            e = probe_exe(asset)
            if e:
                per_arch_exe[arch] = e
    else:
        e = probe_exe(generic)
        if e:
            per_arch_exe["64bit"] = e

    if not per_arch_exe:
        log("  ! 未探测到主程序名，请用 --exe-name 指定后补 bin/shortcuts")
        return manifest, tag

    # 各架构 exe 名相同 → 走顶层 bin；否则写进 architecture 块
    distinct = {os.path.basename(e) for e in per_arch_exe.values()}
    if len(distinct) == 1:
        only = next(iter(per_arch_exe.values()))
        base = os.path.basename(only)
        stable = stable_name(only)
        manifest["bin"] = stable
        manifest["shortcuts"] = [[stable, repo]]
        if stable != base:
            manifest["pre_install"] = [f'Rename-Item "$dir\\{base}" "{stable}"']
            log(f"  ! exe 名含版本号，pre_install 会重命名为 {stable}")
    else:
        for arch, e in per_arch_exe.items():
            base = os.path.basename(e)
            stable = stable_name(e)
            manifest["architecture"][arch]["bin"] = stable
            manifest["architecture"][arch]["shortcuts"] = [[stable, repo]]
            if stable != base:
                manifest["architecture"][arch]["pre_install"] = [
                    f'Rename-Item "$dir\\{base}" "{stable}"'
                ]
        log("  ! 各架构 exe 名不同，bin/pre_install 已按架构写入 architecture 块")

    return manifest, tag


# --------------------------------------------------------------------------- #
# 命令：add
# --------------------------------------------------------------------------- #
def cmd_add(args):
    parsed = parse_github_url(args.url)
    if not parsed:
        die(f"无法解析 GitHub 仓库链接: {args.url}（直链收录请用 add-script 或手写清单）")
    owner, repo = parsed
    name = args.name or repo.lower()
    log(f"→ {owner}/{repo} → bucket/{name}.json")
    manifest, tag = build_manifest_for_repo(owner, repo, name, args.exe_name, args.dry_run)
    if args.dry_run:
        print(json.dumps(manifest, indent=2, ensure_ascii=False))
        return
    write_manifest(BUCKET_DIR / f"{name}.json", manifest)
    log(f"✓ 已写入 bucket/{name}.json (tag={tag}, version={manifest['version']})")


# --------------------------------------------------------------------------- #
# 命令：add-script（收录自研脚本）
# --------------------------------------------------------------------------- #
SCRIPT_VERSION_RE = re.compile(r"^\s*#\s*version\s*[:=]\s*(\S+)\s*$", re.M | re.I)


def cmd_add_script(args):
    src = Path(args.file)
    if not src.exists():
        die(f"文件不存在: {src}")
    text = src.read_text(encoding="utf-8", errors="replace")
    m = SCRIPT_VERSION_RE.search(text)
    if not m:
        die(f"{src} 里找不到版本声明，请加一行: # version: 1.0.0")
    version = m.group(1)

    # 脚本必须放在 scripts/ 下，且路径里带版本号，autoupdate 的 URL 模板才能随版本变化
    try:
        rel = src.resolve().relative_to((ROOT / "scripts").resolve())
    except ValueError:
        die(f"脚本需放在 {ROOT / 'scripts'} 目录下（当前: {src}）")
    rel_posix = rel.as_posix()
    if version not in rel_posix:
        die(f"脚本路径需含版本号，例: scripts/foo/foo-v{version}.ps1（当前: {rel_posix}）")

    name = args.name or rel.parts[0]
    raw_base = args.raw_base or f"https://raw.githubusercontent.com/{args.repo}/{args.branch}/scripts"

    # 目录约定：scripts/<name>/<name>-v<version>.<ext> + scripts/<name>/latest.txt
    # latest.txt 是稳定 URL，供 checkver 探测最新版本号。
    latest_local = src.parent / "latest.txt"
    latest_local.write_text(version + "\n", encoding="utf-8")
    checkver_url = f"{raw_base}/{rel.parts[0]}/latest.txt"
    latest_rel = latest_local.resolve().relative_to(ROOT)

    url = f"{raw_base}/{rel_posix}"
    url_tpl = url.replace(version, "$version")

    data = src.read_bytes()
    manifest = {
        "version": version,
        "description": args.description or f"{name} 脚本",
        "homepage": args.homepage or f"https://github.com/{args.repo}",
        "license": args.license or "MIT",
        "url": url,
        "hash": f"sha256:{sha256_bytes(data)}",
        "checkver": {"url": checkver_url, "regex": r"^([A-Za-z0-9_.+\-]+)\s*$"},
        "autoupdate": {"url": url_tpl},
    }
    if args.exe_name:
        manifest["bin"] = args.exe_name
    out = BUCKET_DIR / f"{name}.json"
    write_manifest(out, manifest)
    log(f"✓ 已写入 {out.relative_to(ROOT)} (version={version})")
    log(f"✓ 已更新 {latest_rel} = {version}")
    log(f"  提示: 发版时把脚本改名为 {name}-v<新版本>.{src.suffix.lstrip('.')} 并更新 latest.txt")


# --------------------------------------------------------------------------- #
# 命令：publish（自托管 Release：QQ / 输入法等官网直链软件）
# --------------------------------------------------------------------------- #
IME_REGISTER_SNIPPET = [
    "Add-Type -Namespace W -Name Inp -MemberDefinition '[DllImport(\"input.dll\", CharSet=CharSet.Unicode, SetLastError=true)] public static extern bool InstallLayoutOrTip(string psz, uint dwFlags);' -ErrorAction SilentlyContinue",
    "[W.Inp]::InstallLayoutOrTip('{tip}', 0) | Out-Null",
    "Stop-Process -Name ctfmon -Force -ErrorAction SilentlyContinue",
    "Start-Sleep -Milliseconds 900",
    "Start-Process \"$env:SystemRoot\\System32\\ctfmon.exe\"",
]


# pre_uninstall 卸载钩子模板（占位符 @@NAME@@ / @@TIP@@ 用 replace 填充，
# 避免 PowerShell 脚本里的花括号和 f-string 冲突）
PRE_UNINSTALL_TEMPLATE = [
    "Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -like \"$dir\\*\" } | Stop-Process -Force -ErrorAction SilentlyContinue",
    "Start-Sleep -Milliseconds 900",
    "Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -like \"$persist_dir\\*\" } | Stop-Process -Force -ErrorAction SilentlyContinue",
    "$u = Get-ChildItem \"$dir\\unins*.exe\", \"$dir\\uninstall*.exe\" -ErrorAction SilentlyContinue | Select-Object -First 1",
    "if ($u) { Start-Process $u.FullName -Wait -ArgumentList '/S','/VERYSILENT','/NORESTART' } else {",
    "  $roots = 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall','HKLM:\\SOFTWARE\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall','HKCU:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall'",
    "  $k = Get-ChildItem $roots -ErrorAction SilentlyContinue | Get-ItemProperty -ErrorAction SilentlyContinue | Where-Object { ($_.InstallLocation -like '*@@NAME@@*') -or ($_.InstallBaseLocation -like '*@@NAME@@*') -or ($_.DisplayIcon -like '*@@NAME@@*') } | Select-Object -First 1",
    "  $exe = if ($k -and $k.InstallLocation) { Get-ChildItem $k.InstallLocation -Filter 'unins*.exe' -ErrorAction SilentlyContinue | Select-Object -First 1 | ForEach-Object { $_.FullName } }",
    "  if ($exe) { Start-Process $exe -Wait -ArgumentList '/S','/VERYSILENT','/NORESTART' -Verb RunAs }",
    "  else { Write-Host '[卸载] 未在 $dir 或注册表中找到卸载器，可能需手动清理（Program Files / 注册表）' }",
    "}",
    "Start-Sleep -Milliseconds 500",
    "if (Test-Path $dir) { try { Remove-Item $dir -Recurse -Force -ErrorAction Stop } catch { New-Item -ItemType Directory -Force $persist_dir | Out-Null; Move-Item -LiteralPath $dir -Destination \"$persist_dir\\$($app).busy-$(Get-Date -Format yyyyMMddHHmmss)\" -Force -ErrorAction SilentlyContinue } }",
]


def build_pre_uninstall(name, ime_tip=None):
    """生成 pre_uninstall 钩子；输入法额外停 ctfmon 并清除 TIP 注册项。"""
    hooks = []
    if ime_tip:
        hooks.append("Stop-Process -Name ctfmon -Force -ErrorAction SilentlyContinue")
    hooks += [line.replace("@@NAME@@", name) for line in PRE_UNINSTALL_TEMPLATE]
    if ime_tip:
        hooks.append("Start-Sleep -Milliseconds 500")
        hooks.append(
            "Get-ChildItem 'HKCU:\\Control Panel\\International\\User Profile' -ErrorAction SilentlyContinue | "
            "ForEach-Object { Remove-ItemProperty $_.PSPath -Name '@@TIP@@' -ErrorAction SilentlyContinue }"
            .replace("@@TIP@@", ime_tip)
        )
    return hooks


def _gh_api(method, url, data=None, extra_headers=None):
    """带令牌的 GitHub REST 调用；返回 (status, json|text)。"""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        die("publish 需要设置 GH_TOKEN 或 GITHUB_TOKEN（写 Releases 权限）")
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _ensure_release(repo, tag, title, notes):
    """确保 tag 对应的 release 存在，返回 release 对象。"""
    status, body = _gh_api(
        "POST",
        f"{API}/repos/{repo}/releases",
        data=json.dumps({"tag_name": tag, "name": title, "body": notes,
                         "draft": False, "prerelease": False}).encode("utf-8"),
        extra_headers={"Content-Type": "application/json"},
    )
    if status == 201:
        return body
    if status == 422:
        st2, body2 = _gh_api("GET", f"{API}/repos/{repo}/releases/tags/{tag}")
        if st2 == 200:
            return body2
    die(f"创建 release 失败（{status}）: {body}")


def _upload_asset(repo, release, asset_name, data):
    """上传（或覆盖）release 资产。"""
    for a in release.get("assets", []):
        if a["name"] == asset_name:
            _gh_api("DELETE", f"{API}/repos/{repo}/releases/assets/{a['id']}")
            log(f"  - 已删除同名旧资产 {asset_name}")
    upload_url = release["upload_url"].split("{")[0]
    url = f"{upload_url}?name={urllib.parse.quote(asset_name)}"
    status, body = _gh_api("POST", url, data=data,
                           extra_headers={"Content-Type": "application/octet-stream"})
    if status not in (200, 201):
        die(f"上传资产失败（{status}）: {body}")
    return body


def cmd_publish(args):
    """
    自托管发布：把本地安装包/直链上传到本仓库 Release，并生成清单。

    适用于 QQ、微信、搜狗输入法等没有 GitHub Release 的官网软件：
      1. 手动打开官网下载安装包（或直接传直链，脚本只下载一次）；
      2. 脚本算 sha256 → 创建 Release → 上传资产；
      3. 生成清单：url 指向本仓库 Release，post_install 自动启动安装器；
      4. 之后 git push，用户 scoop install 即可。
    自托管清单不设 checkver/autoupdate，版本由你手动更新（重跑本命令即可）。
    """
    src = args.source
    filename = None

    if src.startswith(("http://", "https://")):
        log(f"→ 下载直链: {src}")
        data = http_get(src)
        filename = src.rsplit("/", 1)[-1].split("?")[0] or f"{args.name}.exe"
    else:
        p = Path(src)
        if not p.exists():
            die(f"文件不存在: {src}")
        data = p.read_bytes()
        filename = p.name

    asset_name = args.asset_name or filename
    version = args.version
    if not version:
        m = re.search(r"(\d+(?:\.\d+)+)", filename)
        if not m:
            die("无法从文件名推断版本号，请用 --version 指定")
        version = m.group(1)

    tag = args.tag or f"v{version}-{args.name}"
    repo = args.repo
    download_url = f"https://github.com/{repo}/releases/download/{tag}/{asset_name}"

    sha = sha256_bytes(data)
    manifest = {
        "version": version,
        "description": args.description or f"{args.name} (self-hosted installer)",
        "homepage": args.homepage or f"https://github.com/{repo}",
        "license": args.license,
        "url": download_url,
        "hash": f"sha256:{sha}",
    }

    if args.mode == "portable":
        if args.installer_args:
            die("--installer-args 只能用于 manual 模式（portable zip 不需要安装器）")
        if args.ime_tip:
            die("--ime-tip 目前只配合 manual 模式使用")
        if not asset_name.lower().endswith(".zip"):
            die("--mode portable 需要 zip 包")
        exe = args.exe_name or detect_exe_in_zip(data)
        if not exe:
            die("未能探测 zip 内主程序名，请用 --exe-name 指定")
        manifest["bin"] = exe
        manifest["shortcuts"] = [[exe, args.shortcut_name or args.name]]
    else:
        # 静默安装：installer.args 让 Scoop 自动运行安装器（如 Inno 的
        # /VERYSILENT /DIR=$dir、NSIS 的 /S /D=$dir），不弹安装向导
        if args.installer_args:
            install_args = []
            for chunk in args.installer_args:
                install_args += shlex.split(chunk)
            manifest["installer"] = {"args": install_args}
        hooks = []
        if not args.installer_args:
            # 手动安装：post_install 启动安装向导
            hooks.append(f'Start-Process "$dir\\{asset_name}"' + (" -Wait" if args.ime_tip else ""))
            manifest["notes"] = (
                f"{args.name} 为官网安装包：scoop install 下载后会自动启动安装向导，按提示完成即可。"
            )
        if args.ime_tip:
            hooks += [s.replace("{tip}", args.ime_tip) for s in IME_REGISTER_SNIPPET]
        if hooks:
            manifest["post_install"] = hooks if len(hooks) > 1 else hooks[0]
        if args.exe_name:
            manifest["bin"] = args.exe_name
            manifest["shortcuts"] = [[args.exe_name, args.shortcut_name or args.name]]
        if not args.no_uninstall_hook:
            manifest["pre_uninstall"] = build_pre_uninstall(args.name, args.ime_tip)
        if args.ime_tip:
            manifest["post_uninstall"] = (
                "Start-Process \"$env:SystemRoot\\System32\\ctfmon.exe\" -ErrorAction SilentlyContinue"
            )

    if args.dry_run:
        print(json.dumps(manifest, indent=2, ensure_ascii=False))
        return

    log(f"→ 上传到 {repo} Release {tag}（{len(data) / 1048576:.1f} MB）")
    release = _ensure_release(repo, tag, f"{args.name} {version}",
                              args.notes or f"{args.name} {version} 自托管安装包")
    _upload_asset(repo, release, asset_name, data)
    out = BUCKET_DIR / f"{args.name}.json"
    write_manifest(out, manifest)
    log(f"✓ 已写入 {out.relative_to(ROOT)}")
    log(f"  下载地址: {download_url}")


# --------------------------------------------------------------------------- #
# 命令：update
# --------------------------------------------------------------------------- #
def resolve_checkver(manifest):
    """返回 (version, tag) —— 用 checkver 探测上游最新版本。"""
    cv = manifest.get("checkver") or {}
    if "github" in cv:
        owner, repo = parse_github_url(cv["github"])
        if not owner:
            return None, None
        rel = api_get(f"{API}/repos/{owner}/{repo}/releases/latest")
        return version_from_tag(rel["tag_name"]), rel["tag_name"]
    if "url" in cv and "regex" in cv:
        text = http_get(cv["url"]).decode("utf-8", errors="replace")
        m = re.search(cv["regex"], text, re.M)
        if not m:
            return None, None
        return m.group(1).strip(), None
    return None, None


def _release_assets(owner, repo, tag):
    """取指定 release 的资产名 → 资产 映射（一次请求，供多架构复用）。"""
    rel = api_get(f"{API}/repos/{owner}/{repo}/releases/tags/{tag}")
    return {a["name"]: a for a in rel.get("assets", [])}


def update_manifest(manifest):
    """
    就地更新 version/url/hash。

    两类来源分别处理：
    · 第三方 GitHub release —— 由模板推出资产名，哈希取 API digest（免下载）
    · 自研脚本 —— 由模板直接得到 URL，哈希需下载重算

    autoupdate 里的 URL 模板本身已是版本无关的（$version 占位），无需改动。
    """
    new_ver, tag = resolve_checkver(manifest)
    if not new_ver:
        return False, "无法探测版本"

    old_ver = manifest.get("version")
    if new_ver == old_ver:
        return False, f"已是最新 ({old_ver})"

    cv = manifest.get("checkver") or {}
    is_github = "github" in cv
    owner_repo = parse_github_url(cv["github"]) if is_github else None
    auto = manifest.get("autoupdate") or {}
    changed = False

    assets_map = {}
    if is_github and tag:
        try:
            assets_map = _release_assets(owner_repo[0], owner_repo[1], tag)
        except Exception as exc:  # noqa: BLE001
            log(f"  ! 读取 release 资产失败: {exc}")
            return False, f"读取 release 失败: {exc}"

    def apply(target, template):
        """按模板解析出实际 URL 并回填 hash。"""
        nonlocal changed
        if not template:
            return False
        new_url = template.replace("$version", new_ver)

        if is_github:
            filename = new_url.rsplit("/", 1)[-1]
            asset = assets_map.get(filename)
            if not asset:
                log(f"  ! release 中找不到资产 {filename}")
                return False
            target["url"] = asset["browser_download_url"]
            h, _ = resolve_hash(asset, asset["browser_download_url"])
        else:
            target["url"] = new_url
            try:
                h = sha256_bytes(http_get(new_url))
            except Exception as exc:  # noqa: BLE001
                log(f"  ! 下载失败 {new_url}: {exc}")
                return False
        target["hash"] = f"sha256:{h}"
        changed = True
        return True

    if manifest.get("architecture"):
        tpl_arch = auto.get("architecture") or {}
        for arch, item in manifest["architecture"].items():
            # 优先用 autoupdate 模板；没有则把已解析 URL 里的旧版本号换成占位符
            tpl = (tpl_arch.get(arch) or {}).get("url") or item.get("url", "").replace(old_ver, "$version")
            apply(item, tpl)
    elif manifest.get("url"):
        tpl = auto.get("url") or manifest["url"].replace(old_ver, "$version")
        apply(manifest, tpl)

    manifest["version"] = new_ver
    return changed, f"{old_ver} → {new_ver}"


def cmd_update(args):
    paths = []
    if args.all:
        paths = iter_manifests()
    else:
        paths = [Path(p) for p in args.files]
    if not paths:
        die("没有指定清单")
    total = 0
    for p in paths:
        try:
            manifest = load_manifest(p)
        except Exception as exc:  # noqa: BLE001
            log(f"! {p.name}: 读取失败 {exc}")
            continue
        if not (manifest.get("checkver") or {}):
            continue
        try:
            changed, msg = update_manifest(manifest)
        except Exception as exc:  # noqa: BLE001
            log(f"! {p.name}: {exc}")
            continue
        if changed and not args.dry_run:
            write_manifest(p, manifest)
            total += 1
        print(f"{'*' if changed else '-'} {p.name}: {msg}")
    log(f"\n{'已更新' if not args.dry_run else '试运行'} {total} 个清单")
    if args.dry_run:
        log("（--dry-run 未写盘）")


# --------------------------------------------------------------------------- #
# 命令：check
# --------------------------------------------------------------------------- #
REQUIRED = ("version", "description", "homepage", "license")
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# 与 Scoop 的 test_version_chars 保持一致
VERSION_RE = re.compile(r"^[A-Za-z0-9_.+\-]+$")


def _check_url_reachable(url):
    """HEAD 请求检查可达性；返回错误信息或 None。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.status >= 400:
                return f"HTTP {r.status}"
    except Exception as exc:  # noqa: BLE001
        return f"不可达 {exc}"
    return None


def cmd_check(args):
    errors, warns = [], []
    for p in iter_manifests():
        try:
            m = load_manifest(p)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{p.name}: JSON 解析失败 {exc}")
            continue

        for key in REQUIRED:
            if not m.get(key):
                errors.append(f"{p.name}: 缺少 {key}")

        version = m.get("version", "")
        if version and not VERSION_RE.match(version):
            errors.append(f"{p.name}: version 非法字符 {version!r}")

        has_url = bool(m.get("url")) or bool(m.get("architecture"))
        if not has_url:
            errors.append(f"{p.name}: 缺少 url / architecture")

        arch = m.get("architecture") or {}
        if arch:
            for a, item in arch.items():
                if not SHA256_RE.match(item.get("hash") or ""):
                    errors.append(f"{p.name}[{a}]: hash 需为 sha256:<64位小写>")
                if not item.get("url"):
                    errors.append(f"{p.name}[{a}]: 缺少 url")
        elif not SHA256_RE.match(m.get("hash") or ""):
            errors.append(f"{p.name}: hash 需为 sha256:<64位小写>")

        # autoupdate：模板必须含 $version，否则版本更新后 URL 不变
        # 自托管清单（既无 checkver 也无 autoupdate）是手工维护版本，不算问题
        auto = m.get("autoupdate") or {}
        if not auto:
            if m.get("checkver"):
                warns.append(f"{p.name}: 有 checkver 但无 autoupdate，无法自动更新")
        else:
            if auto.get("architecture"):
                for a, item in auto["architecture"].items():
                    if "$version" not in (item.get("url") or ""):
                        errors.append(f"{p.name}[{a}]: autoupdate.url 缺 $version 占位")
                    # 多架构时 architecture 里也要有对应条目
                    if a not in arch:
                        errors.append(f"{p.name}[{a}]: autoupdate 有该架构但 architecture 没有")
            elif auto.get("url"):
                if "$version" not in auto["url"]:
                    errors.append(f"{p.name}: autoupdate.url 缺 $version 占位")

        if not m.get("checkver"):
            if auto:
                warns.append(f"{p.name}: 无 checkver，但 autoupdate 存在")
        elif "github" in (m.get("checkver") or {}):
            # checkver 与清单版本必须来自同一套解析规则，否则会反复提示更新
            cv = m["checkver"]
            if "regex" not in cv:
                warns.append(f"{p.name}: checkver 未指定 regex，预发布版本号可能被截断")
            elif cv["regex"] != CHECKVER_TAG_REGEX:
                warns.append(f"{p.name}: checkver.regex 与仓库约定不一致")

        # bin 指向的文件名含版本号时，升级后 shim 会失效 —— 必须有 pre_install 重命名
        def has_rename(hooks):
            return any("Rename-Item" in s for s in (hooks or []))

        if m.get("bin"):
            b = m["bin"]
            if version and version in os.path.basename(b) and not has_rename(m.get("pre_install")):
                errors.append(f"{p.name}: bin {b} 含版本号但无 pre_install 重命名")
        for a, item in arch.items():
            if not item.get("bin"):
                continue
            b = item["bin"]
            if version and version in os.path.basename(b) and not has_rename(item.get("pre_install")):
                errors.append(f"{p.name}[{a}]: bin {b} 含版本号但无 pre_install 重命名")

        if args.deep:
            for a, item in arch.items():
                url = item.get("url")
                if url:
                    err = _check_url_reachable(url)
                    if err:
                        errors.append(f"{p.name}[{a}]: {err}")
            url = m.get("url")
            if url:
                err = _check_url_reachable(url)
                if err:
                    errors.append(f"{p.name}: {err}")

    log(f"检查了 {len(iter_manifests())} 个清单")
    for w in warns:
        log(f"  ⚠ {w}")
    for e in errors:
        log(f"  ✗ {e}")
    if errors:
        log(f"\n{len(errors)} 个错误")
        sys.exit(1)
    log("✓ 全部通过")


# --------------------------------------------------------------------------- #
# 命令：list
# --------------------------------------------------------------------------- #
def cmd_list(args):
    rows = []
    for p in iter_manifests():
        try:
            m = load_manifest(p)
        except Exception:  # noqa: BLE001
            continue
        rows.append((p.stem, m.get("version", "?"), m.get("description", "")))
    if args.query:
        q = args.query.lower()
        rows = [r for r in rows if q in r[0].lower() or q in r[2].lower()]
    for name, ver, desc in rows:
        log(f"{name:28} {ver:16} {desc}")
    log(f"\n共 {len(rows)} 个")


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="scoop-bucket 清单维护脚本")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("add", help="从 GitHub 仓库收录软件")
    p.add_argument("url")
    p.add_argument("--name")
    p.add_argument("--exe-name", help="主程序 exe 名（zip 内可带子路径）")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("add-script", help="收录自研脚本")
    p.add_argument("file")
    p.add_argument("--name")
    p.add_argument("--repo", default="JcLoveCode/scoop-bucket")
    p.add_argument("--branch", default="main")
    p.add_argument("--raw-base")
    p.add_argument("--description")
    p.add_argument("--homepage")
    p.add_argument("--license")
    p.add_argument("--exe-name")
    p.set_defaults(func=cmd_add_script)

    p = sub.add_parser("publish", help="自托管发布：上传安装包到本仓库 Release 并生成清单")
    p.add_argument("source", help="本地安装包路径或下载直链")
    p.add_argument("--name", required=True)
    p.add_argument("--version")
    p.add_argument("--repo", default="JcLoveCode/scoop-bucket")
    p.add_argument("--tag")
    p.add_argument("--mode", choices=["manual", "portable"], default="manual")
    p.add_argument("--exe-name")
    p.add_argument("--shortcut-name")
    p.add_argument("--asset-name", help="上传到 Release 的资产文件名（默认沿用源文件名）")
    p.add_argument("--installer-args", action="append",
                   help="静默安装参数，空格分隔，可多次传；例: '/VERYSILENT /NORESTART /DIR=$dir' 或 '/S /D=$dir'。"
                        "传入后生成 installer.args 块，不再弹安装向导")
    p.add_argument("--no-uninstall-hook", action="store_true",
                   help="不生成 pre_uninstall 卸载钩子（默认自动生成：停进程、调卸载器、注册表回退、清理目录）")
    p.add_argument("--description")
    p.add_argument("--homepage")
    p.add_argument("--license", default="Freeware")
    p.add_argument("--ime-tip", help="输入法 TIP 字符串，如 0804:{CLSID}{PROFILE}，生成 InstallLayoutOrTip 注册钩子")
    p.add_argument("--notes")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("update", help="更新清单")
    p.add_argument("files", nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("check", help="校验清单")
    p.add_argument("--deep", action="store_true", help="额外做 URL 可达性检查")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("list", help="列出清单")
    p.add_argument("--query")
    p.set_defaults(func=cmd_list)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
