# scoop-bucket

个人 Scoop 仓库：收录 Windows 常用软件与自研脚本，支持 `scoop install` 一键安装与自动更新。

## 使用

### 1. 添加本仓库到 Scoop

```powershell
scoop bucket add scoop-bucket https://github.com/JcLoveCode/scoop-bucket.git
```

### 2. 安装软件

```powershell
# 查看本仓库收录的软件
scoop search scoop-bucket

# 安装
scoop install scoop-bucket/<应用名>

# 同名软件在其他桶也存在时，指定本仓库
scoop install scoop-bucket/<应用名>
```

### 3. 更新

```powershell
scoop update scoop-bucket        # 更新本仓库清单
scoop update <应用名>             # 更新单个已装软件
scoop update *                   # 更新全部
```

## 收录清单

<!-- LIST:START -->

共收录 **3** 个软件。

| 应用名 | 说明 | 版本 | 许可 | 安装命令 |
|--------|------|------|------|----------|
| [cc-switch](https://ccswitch.io) | A cross-platform desktop All-in-One assistant for Claude Code, Codex, OpenCode,DeepSeek Harness and more. Only official website: ccswitch.io | 4.0.62 | MIT | `scoop install cc-switch` |
| [cmm-plus](https://www.bilibili.com/video/BV1VU5q6KEQr) | Context Menu Manager Plus 是一个强大的实用程序，它可帮助您管理 Windows 上的右键菜单，并避免第三方向你的右键菜单里塞各种垃圾 | 1.9.1 | GPL-3.0 | `scoop install cmm-plus` |
| [hello](https://github.com/JcLoveCode/scoop-bucket) | 示例脚本 | 1.0.0 | MIT | `scoop install hello` |

<!-- LIST:END -->

## 仓库结构

```text
bucket/                Scoop 清单，每个软件一个 JSON
scripts/<名称>/        自研脚本；脚本文件名含版本号，同目录 latest.txt 记录当前版本
tools/scoop_update.py  收录 / 更新 / 校验脚本（仅用 Python 标准库）
.github/workflows/     自动更新与校验
```

## 维护

### 收录第三方软件

```bash
# 从 GitHub 仓库收录（自动分析 release 资产，优选 portable zip）
python3 tools/scoop_update.py add https://github.com/owner/repo

# 指定清单名与主程序名
python3 tools/scoop_update.py add https://github.com/owner/repo --name my-app --exe-name App.exe

# 先看生成结果不写盘
python3 tools/scoop_update.py add https://github.com/owner/repo --dry-run
```

脚本会：

1. 读仓库元信息（描述 / License / 主页）与最新 release 的资产列表；
2. 优先挑便携 zip/7z，按文件名识别 x64 / x86 / arm64 分架构；
3. 哈希优先取 GitHub API 的 `digest` 字段（免下载），没有则实际下载计算；
4. 生成含 `checkver` 与 `autoupdate` 的完整清单，`bin` / `shortcuts` 从 zip 里探测主程序。

生成后仍需人工确认两件事：`bin` 是否指向真正的主程序、`shortcuts` 的显示名是否合适。

### 收录自研脚本

```bash
# 脚本需放在 scripts/<名称>/ 下，文件名含版本号
python3 tools/scoop_update.py add-script scripts/foo/foo-v1.0.0.ps1 --name foo
```

约定：

- 脚本内用 `# version: 1.0.0` 声明版本；
- 文件路径必须含版本号（`scripts/foo/foo-v1.0.0.ps1`），`autoupdate` 的 URL 模板才能随版本变化；
- 同目录 `latest.txt` 是稳定 URL，供 `checkver` 探测最新版本；
- 发新版本时：把脚本改名为 `foo-v<新版本>.ps1`，更新 `latest.txt`，重跑 `add-script` 生成新清单。

### 收录官网直链软件（QQ / 输入法等，自托管 Release）

QQ、微信、搜狗输入法这类软件没有 GitHub Release，只有官网安装包。做法是把包**上传到本仓库自己的 Release**，清单里的 `url` 指向它（自托管清单不设 `checkver` / `autoupdate`，版本手动维护）：

```bash
# 1. 手动从官网下载安装包（或直接传直链，脚本只下一次）
# 2. 上传并生成清单
GH_TOKEN=$(gh auth token) python3 tools/scoop_update.py publish ./qq-9.9.31.exe \
    --name qq --version 9.9.31 \
    --description "QQ - Tencent instant messaging client" \
    --homepage "https://im.qq.com/" --license Freeware

# 输入法（安装后自动登记输入法列表并重启 ctfmon）
GH_TOKEN=$(gh auth token) python3 tools/scoop_update.py publish ./SogouPy-16.6.0.4385.exe \
    --name sougoupy --version 16.6.0.4385 \
    --ime-tip '0804:{CLSID}{PROFILE}'

# zip 便携包（探测内部主程序，生成 bin/shortcuts）
... publish ./app-1.2.3.zip --mode portable --name app

# 静默安装（不弹安装向导）：生成 installer.args，安装完可直接用
# Inno Setup：
... publish ./app-1.2.3.exe --name app --version 1.2.3 \
    --installer-args '/VERYSILENT /NORESTART /DIR=$dir' --exe-name App.exe
# NSIS（注意 /D= 必须是最后一个参数）：
... publish ./app-1.2.3.exe --name app --version 1.2.3 \
    --installer-args '/S /D=$dir' --exe-name App.exe
```

`--installer-args` 的规则：

- 传了它就生成 `"installer": {"args": [...]}`，由 Scoop 自动调用安装器，不再用 `post_install` 启动向导；
- 可多次传，每次按空格拆成一个参数；
- 配合 `--ime-tip` 时，`post_install` 只保留输入法注册钩子（安装完成后执行）；
- 配合 `--exe-name` 时会生成 `bin` / `shortcuts`（指向安装后落在 `$dir` 里的主程序）；
- 默认自动生成 `pre_uninstall` 卸载钩子：停掉 `$dir`/`$persist_dir` 下运行中的进程 → 调用产物自带卸载器（`unins*.exe`）→ 找不到则按应用名搜注册表 `Uninstall` 键定位卸载器 → 清理目录；输入法额外停 `ctfmon`、清除 TIP 注册项并在 `post_uninstall` 重启 `ctfmon`；不想生成用 `--no-uninstall-hook`；
- 与 `--mode portable` 互斥。

脚本会：算 sha256 → 创建 Release（tag 形如 `v9.9.31-qq`）→ 上传资产 → 生成 `bucket/<name>.json`（`url` 指向本仓库 Release，`post_install` 自动启动安装器）。

生成的清单形如：

```json
{
    "version": "9.9.31",
    "description": "QQ - Tencent instant messaging client",
    "homepage": "https://im.qq.com/",
    "license": "Freeware",
    "url": "https://github.com/JcLoveCode/scoop-bucket/releases/download/v9.9.31-qq/qq-9.9.31.exe",
    "hash": "sha256:...",
    "post_install": "Start-Process \"$dir\\qq-9.9.31.exe\"",
    "notes": "QQ 为官网安装包：scoop install 下载后会自动启动安装向导，按提示完成即可。"
}
```

发新版时重跑一次 `publish`（新版本号 + 新包），覆盖同名清单即可。`--dry-run` 可先看清单不写盘。

> 注意：自托管等于把第三方安装包再分发到你的 GitHub Release，需自行确认许可与体积限制（单文件 ≤ 2GB）。

### 更新清单

```bash
python3 tools/scoop_update.py update --all            # 更新全部
python3 tools/scoop_update.py update --all --dry-run  # 只看结果
python3 tools/scoop_update.py update bucket/foo.json   # 更新单个
```

第三方软件的哈希取自 GitHub API `digest`，不下载文件；自研脚本的 URL 变化，需要重新下载计算哈希。

### 校验

```bash
python3 tools/scoop_update.py check           # schema 校验
python3 tools/scoop_update.py check --deep    # 额外检查下载链接可达性
python3 tools/scoop_update.py list            # 列出全部清单
```

### 环境变量

| 变量 | 用途 |
|------|------|
| `GH_TOKEN` / `GITHUB_TOKEN` | 提升 GitHub API 配额（匿名 60 次/小时，5000 次/小时需要令牌） |

### 自动更新

`.github/workflows/auto-update.yml` 每日 UTC 01:00（北京时间 09:00）运行 `update --all`，有变更就提交并推送。`.github/workflows/validate.yml` 在每次 push / PR 时校验清单。

首次使用需在仓库 Settings → Actions 中启用 Actions（本仓库为公开仓库，无需额外配置 secret，`github.token` 已够用）。

## 清单格式

单架构：

```json
{
    "version": "1.2.3",
    "description": "示例软件",
    "homepage": "https://github.com/owner/repo",
    "license": "MIT",
    "url": "https://github.com/owner/repo/releases/download/v1.2.3/App-v1.2.3-Windows.zip",
    "hash": "sha256:...",
    "checkver": { "github": "https://github.com/owner/repo" },
    "autoupdate": { "url": "https://github.com/owner/repo/releases/download/v$version/App-v$version-Windows.zip" },
    "bin": "App.exe",
    "shortcuts": [["App.exe", "App"]]
}
```

多架构用 `architecture` 块替代顶层的 `url` / `hash`，`autoupdate` 同样嵌套一层：

```json
{
    "version": "1.2.3",
    "architecture": {
        "64bit": { "url": "...-x64.zip", "hash": "sha256:..." },
        "arm64": { "url": "...-arm64.zip", "hash": "sha256:..." }
    },
    "autoupdate": {
        "architecture": {
            "64bit": { "url": "...-x64.zip" },
            "arm64": { "url": "...-arm64.zip" }
        }
    }
}
```

## 注意事项

- 收录的是第三方软件的安装包与链接，本仓库不分发任何软件本体；
- 只收录来源明确、许可清晰的软件，商业软件请自行确认授权；
- 清单里的 `hash` 是 Scoop 的完整性校验依据，填错会导致安装失败。

## License

[MIT](LICENSE)
