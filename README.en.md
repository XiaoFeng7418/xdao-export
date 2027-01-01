<h1 align="center">Xdao Thread Exporter</h1>
<p align="center">Save X island and public B island threads for offline reading, with images and replies in context.</p>
<p align="center">
  <a href="https://github.com/XiaoFeng7418/xdao-export/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/XiaoFeng7418/xdao-export/actions/workflows/tests.yml/badge.svg"></a>
  <a href="https://github.com/XiaoFeng7418/xdao-export/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/XiaoFeng7418/xdao-export"></a>
  <a href="LICENSE"><img alt="MIT" src="https://img.shields.io/github/license/XiaoFeng7418/xdao-export"></a>
</p>
<p align="center">
  <a href="https://github.com/XiaoFeng7418/xdao-export/releases/latest"><b>Download for Windows</b></a> · <a href="docs/USAGE.md">User guide (中文)</a> · <a href="CHANGELOG.md">Changelog</a> · <a href="https://github.com/XiaoFeng7418/xdao-export/issues">Issues</a><br>
  <a href="README.md">简体中文</a> · <b>English</b>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshot-dark.png">
  <img src="docs/screenshot.png" alt="WebView2 workspace with export controls on the left and a thread preview with quoted replies on the right" width="100%">
</picture>

Windows desktop workspace with sample posts. [Desktop guide (中文)](docs/desktop.md) · [Light](docs/screenshot.png) · [Dark](docs/screenshot-dark.png)

[Version 0.27.1](docs/releases/RELEASE_NOTES_v0.27.1.md) fixes cache reuse after cancellation and applies the configured request interval to network retries. You can still stop an export at a specific post number or reply ID, including the selected post. Windows opens the WebView2 workspace by default and falls back to the classic interface if the runtime is unavailable. You can also [set classic mode as the startup preference](docs/desktop.md#打开工作区). The desktop UI is in Chinese.

## Your first export in three steps

1. **Verify and unzip.** Use the archive and checksum file for the same version. For v0.27.1, download `xdao-export-v0.27.1-win64.zip` and `xdao-export-v0.27.1-win64.zip.sha256`. Verify the checksum, extract to a writable folder and run `xdao-export.exe` alongside its `_internal` folder.
2. **Paste a thread URL.** Enter one X island (nmbxd1.com) or public B island (bog.ac) URL per line. Numeric IDs default to X island. Public B island threads require no login. To sign in to X island, select “登录 X 岛” at the top of the workspace. The native dialog opens without losing your list or settings. In classic mode, select “登录 / 设置饼干”.
3. **Choose a format and destination.** In WebView2, click “预览” to preview the first page. Choose HTML with embedded images for a single offline file. Click “开始导出” or press `Ctrl+Enter` in the thread list to export.

**If a long thread ends early**, check the log and export report. The app detects repeated pages in older caches and fetches them again. If pages are still missing, it adds “（未完整）” to the new filename and preserves the existing document. The app and your everyday browser use separate logins. Check your login in the app, review the post and page limits, keep caching enabled and turn off “跳过已有” (skip existing files) before retrying. See the [recovery steps in Chinese](docs/USAGE.md#长串只导出了一部分).

The portable build is unsigned. Check its source before opening it. Selecting “记住登录状态” saves the login cookie **unencrypted** on your device.

<details>
<summary>Verify the SHA256 checksum and review signing status</summary>

Put the archive and checksum file in the same folder. These PowerShell commands use the v0.27.1 filenames. Substitute the filenames for your version.

```powershell
Get-FileHash .\xdao-export-v0.27.1-win64.zip -Algorithm SHA256
Get-Content .\xdao-export-v0.27.1-win64.zip.sha256
```

The SHA256 values should match. This checks the archive against the checksum file. Verify the source separately, as a matching pair of files could both have been replaced.

**Code signing**

Current releases are unsigned. Windows may show “Unknown publisher” or a SmartScreen warning. Download from the official Releases page and verify file integrity with the matching `.sha256` file. The GitHub Actions + SignPath configuration is retained only as a historical archive. The workflow remains disabled, with no current plans to enable it. See [signing status and release integrity (Chinese)](docs/SIGNING.md).

</details>

<details>
<summary>Browser support and login profiles</summary>

Browser login and PDF export support Edge, Chrome, Chromium and Brave. Firefox is unsupported. Login uses a separate, app-managed browser profile and does not read your everyday browsing profile. It normally starts with a temporary profile, but may reuse an existing app window or fall back to a persistent profile that retains site login data. Complete any CAPTCHA yourself. If no compatible browser is available, use cookie paste or account/password login.

</details>

## Choose a workflow

| Goal | Try | Details |
| --- | --- | --- |
| Read offline | HTML with embedded images or an image folder | Follow quotes to included posts in the same thread. See author IDs and original-poster markers, switch themes or open images in a lightbox |
| Read on an e-reader or print | EPUB or PDF | One EPUB per thread. PDF requires a local Chromium browser. The HTML fallback respects the option to skip existing files |
| Organize an archive | Markdown or TXT, with author and range filters | Customize filenames. Merge threads in HTML, PDF, Markdown or TXT |
| Resume a batch | Cached pages and images, incremental updates | Retry failed items or skip existing exports. Threads with matching names get separate files within a batch |
| Follow a thread | Scheduled checks, automatic exports and desktop notifications | Import or export watch lists. The default interval is five minutes |

[Formats and images (中文)](docs/USAGE.md#格式与图片模式) · [Privacy](docs/PRIVACY.md) · [Documentation](docs/README.md)

## Run from source

The **Windows workspace** requires Python 3.11+ and the system WebView2 Runtime. Install the desktop dependencies in a virtual environment. Dual-interface portable builds include Python and these dependencies.

```powershell
python -m pip install -r requirements/desktop.txt
python main.py
```

- Select “预览” to fetch the first page of the first thread within the ID limit, without attachments. The list stays in input order. Filter by author or original poster, expand the reading pane or press `Ctrl+Enter` to export.
- To stop at a specific post, open “高级选项” in the workspace or “筛选与范围” in classic mode. Set “截止楼层” to a position such as `120` or “截止回复号” to a reply ID such as `No.50577215`. The opening post counts as 1. The export includes the selected post and stops before the next reply.
- Copy any unsaved input before switching to classic mode via “设置 → 切换到经典版” for proxy settings, diagnostics or updates. Both interfaces share saved preferences.
- To start in classic mode, check “启动时优先打开经典版” at the bottom of the classic settings dialog and save. Clear it to restore the default. Setting `XDAO_UI=tk` or `XDAO_UI=webview` overrides this preference.
- Preview classic mode in [light](docs/classic.png) or [dark](docs/classic-dark.png) mode.
- **CLI and classic mode** use only the Python 3.10+ standard library. Classic mode requires tkinter. `python main.py` falls back to classic mode if desktop components are unavailable. Set `$env:XDAO_UI = 'tk'` in PowerShell to select it directly.

<details>
<summary>Command line, batches, watches and offline checks</summary>

The command line supports batches and long-running watches. Numeric IDs and X-island URLs default to X island; public B-island threads use URLs such as `https://bog.ac/t/7001234`. Examples use the official test thread `50000001`:

```powershell
python main.py 50000001 -f html -o exports
python main.py 50000001 --scope po -f markdown -o exports
python main.py 50000001 --until-floor 120
python main.py 50000001 --until-post No.50577215
python main.py 50000001 --watch --interval 600 -f html
python main.py https://bog.ac/t/7001234 --site auto -f html -o exports
python main.py --selftest --offline
python main.py --help
```

For the portable build, replace `python main.py` with `xdao-export.exe`. The [user guide (Chinese)](docs/USAGE.md) covers all flags, image folders, PDF settings, watch-list backups and troubleshooting.

</details>

<details>
<summary>Privacy, request limits and responsible use</summary>

- In either interface, clear “记住登录状态” to keep the login for this workspace only. Closing it ends the temporary session and leaves any saved login unchanged. Both interfaces and the CLI can use a saved login. The separate browser profile may retain site login data.
- Saved cookies are **unencrypted** in the local configuration file. The app does not save plaintext passwords. Do not share the configuration folder or include cookies, account details or private thread content in an issue.
- No telemetry, advertising or crash reporting. Cookies are sent only to the site; network activity serves login, thread/image retrieval, GitHub update checks and upgrades explicitly started in the app. Export processing stays local. See the [privacy policy](docs/PRIVACY.md).
- `--offline` selects local self-checks; it is not a global network-blocking option.
- Defaults use a 0.08-second request interval, up to two retries, and the server's `Retry-After` response. Watches check every five minutes by default. Keep a reasonable request rate; do not bypass limits or scrape at scale.
- Follow the [site rules](https://www.nmbxd.com/t/50000001), [official guide](https://www.nmbxd.com/t/50577215) and [site disclaimer](https://www.nmbxd.com/t/11689471). Export only content that is available to your account and that you may lawfully save for personal reading or backup.

</details>

## Development

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Maintenance](MAINTENANCE.md) · [Architecture and tests](HANDOFF.md)

Run `python -m pytest -q -rs` and `python -m ruff check .` from the repository root. The tests use isolated settings and fake services. Headless runs skip Tk tests and cannot validate the GUI. Run `python tools/repo_check.py` for a local repository check.

## License and copyright

**MIT License** · Copyright (c) 2026 XiaoFeng7418. Use, modify and redistribute the software, including commercially, while retaining the copyright and license notices. See [`LICENSE`](LICENSE), shipped as `LICENSE.txt` in the portable build.

<details>
<summary>Bundled licenses and acknowledgements</summary>

Bundled Python(PSF), Tcl/Tk (BSD-style), PyInstaller (GPL with bootloader exception) and OpenSSL (Apache-2.0) retain their upstream licenses. `THIRD_PARTY_LICENSES/` includes byte-for-byte copies of the build environment's `Python-LICENSE.txt` and `PyInstaller-COPYING.txt`, plus the matching upstream `OpenSSL-LICENSE.txt` and copyright-bearing `OpenSSL-README.md`; existing Tcl/Tk notices are retained. Its `README.txt` records actual versions, sources and SHA256 hashes. Builds without a matching OpenSSL original explicitly report `MISSING`; review this inventory before redistribution. Dual-interface builds also include license notices for pywebview, pythonnet, the WebView2 SDK and their dependencies. They use the system WebView2 Runtime. Exported content belongs to the respective X island or B island platform and its original authors. Thanks to Python, Tcl/Tk, PyInstaller, Rcrwrate/Xdnmb_downer and the DeepSeek agent that contributed implementation and tests.

</details>

## Disclaimer

<details>
<summary>Terms of use and rights</summary>

This is an independent, **unofficial** project, with no affiliation, partnership, sponsorship or authorization from X island or its operators. The software is provided **“as is”**, without warranties of availability, accuracy or fitness for a particular purpose. To the extent permitted by applicable law, the author is not liable for losses caused by using or being unable to use it.

Respect the rights and privacy of content owners. Do not use the tool for harassment, tracking or unlawful activity. Submit rights concerns and bug reports through [repository issues](https://github.com/XiaoFeng7418/xdao-export/issues), after removing credentials and private content.

</details>
