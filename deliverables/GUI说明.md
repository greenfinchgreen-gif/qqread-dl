# GUI 说明 —— qq_gui.py（tkinter 桌面界面）

- 日期：2026-12-26
- 编写：GUI 子代理
- 产出文件（仅这 3 个，未改动任何现有模块）：
  1. `qq_gui.py` —— 单文件 tkinter 应用（标准库 + Pillow；Pillow 可缺省，仅二维码内嵌显示失效）
  2. `GUI运行.bat` —— 启动器（纯 ASCII、UTF-8 无 BOM、CRLF、无 goto）
  3. `deliverables/GUI说明.md` —— 本文件

---

## 1. 启动方式

| 方式 | 说明 |
|---|---|
| 双击 `GUI运行.bat` | 无控制台窗口（`pythonw`）。按顺序选解释器：`C:\dev\venvs\playwright\Scripts\pythonw.exe`（存在则用）→ `C:\dev\python\pythonw.exe` → PATH 里的 `pythonw` → PATH 里的 `python`。`cd /d "%~dp0"` 后 `start "" "%PYW%" "%~dp0qq_gui.py" %*` 启动 |
| `C:\dev\venvs\playwright\Scripts\python.exe qq_gui.py` | 带控制台，便于看报错 |
| `python qq_gui.py --smoke` | 自测入口：创建完整窗口 0.8s 后自动关闭，打印 `SMOKE OK`，退出码 0（不联网） |

> **解释器现状（实测，与交接文档早先记载不同，需主代理更新文档）**：
> `C:\dev\python\python.exe` 现在只剩 pip，**没有 Pillow / numpy / playwright**（tkinter 仍在）；依赖全部在
> `C:\dev\venvs\playwright`（3.12.10，numpy 2.5.5、Pillow 13.0.0、playwright 1.66.1，带 tkinter 8.6，Scripts 下有 python.exe / pythonw.exe）。
> 因此 `GUI运行.bat` 默认指向 venv 的 `pythonw.exe`（二维码显示、VIP 章解密都需要它）。
> `qq_gui.py` 本身不写死任何解释器路径；若在缺 Pillow 的解释器上运行，启动日志会提示，仅登录对话框无法内嵌显示二维码（其余功能照常）。

`--smoke` 只创建窗口并销毁，不发起网络请求、不启动登录器、不下载。

---

## 2. 界面结构与功能

```
┌ 顶部：账号状态：已登录/未登录 … 昵称 memberType 书券 到期      [刷新账号状态] [微信扫码登录]
├ 页签1「我的书架」： [刷新书架] 共 N 本 / 未登录提示      [逐章预检所选] [下载所选]
│    表格：bid | 书名 | 作者 | 已读章(lastReadChapterId) | 总章(lastChapterId)
├ 页签2「搜索 & 下载」：关键词 [____] [搜索]   单次最多章数 max_chapters [0] 0=全部；大书较慢
│    结果表：书名 | 作者 | bid（单选）     当前目标：…
│    操作：[逐章预检] [下载]
├ 运行日志（ScrolledText 只读、可滚动，最多保留 4000 行）       [打开文件][打开目录][打开预检报告][清空日志]
└ 进度条 + 进度文字（预检 30/40、下载 5/30、进行中…）+ 状态文字
```

### 2.1 账号 / 登录
- 账号栏：`vip.load_cookies()` 无凭据 → 「未登录（匿名模式）」；有凭据 → `qqread_vip.Client(cookies).homepage()`，显示 `昵称 / memberType / 书券(tickets) / 到期(content)`；请求异常 → 「homepage 请求失败：…」；`homepage()` 返回空（如 code=-4）→ 「已配置凭据，但 homepage 未返回用户信息（可能 homepage 鉴权失败；仍可尝试书架/预检/下载）」。失败不崩溃。
- 「微信扫码登录」→ `subprocess.Popen([python, qq_login_win.py, --timeout 600])`（`cwd=项目目录`、清代理环境变量、stdio=DEVNULL、`CREATE_NO_WINDOW`；若当前是 `pythonw.exe` 优先用同目录 `python.exe`）。弹出**登录对话框**：
  - 每 1s 轮询 `cache/login_status.json`（`starting → waiting_scan → scanned → done`，异常 `error` / `timeout`）；
  - `waiting_scan` 时用 `PIL.Image` + `PIL.ImageTk` 把 `cache/login_qr.png`（162×162）放大到 220×220 显示在窗口内（截图缺失时提示「未截到二维码，请在浏览器窗口中直接扫码」）；
  - `done`：关闭对话框、刷新账号栏与书架、弹「登录成功」；
  - `error` / `timeout`：在对话框（若已隐藏则弹窗）显示原因；
  - 「取消登录」终止登录器进程；「关闭窗口」仅隐藏（登录器继续等扫码，可再次点「微信扫码登录」重新显示）；
  - 启动前的旧状态文件按 `updated_at` 过滤，不会被误判为本次成功；同时检测子进程提前退出并提示退出码。

### 2.2 我的书架
- `GET /api/bookshelf/query?pageNo=N&pageSize=100`，`code==0` 时合并 `data.topBookList + data.bookList`（按 bid 去重、保序），`hasNext` 为真继续翻页直到为假（上限 100 页防死循环；空页立即停止）。
- `code==-4` → 状态栏与标签显示「未登录，请先扫码登录（书架接口 code=-4：登陆鉴权失败）」，表格为空，不崩溃。
- 登录成功（`done`）后自动刷新书架；书架为空显示「书架为空（0 本）」。
- 书架里也能选中后直接「逐章预检所选 / 下载所选」（范围取「搜索 & 下载」页的 max_chapters）。

### 2.3 搜索 & 下载
- 搜索：`GET /api/booksearch/query?keyWord=&pageNo=1&pageSize=10` → `data.bookList` 的 `title/author/bid`（自己实现，未用 `main.search`，避免其异常类型依赖）。
- 选中结果后启用「逐章预检」「下载」（默认禁用，避免误点）。
- **逐章预检**：后台线程取目录 `client.chapters(bid)`，`scope = 目录前 max_chapters 章 if max_chapters>0 else 全部`，调 `qqread_precheck.precheck_book(client, bid, scope, title=title, progress=…)` + `save_report`；日志区显示 `summary_line(report)` 与报告路径，`打开预检报告` 按钮变可用。
- **下载**：后台线程调 `main.download_book(client, bid, title, max_chapters)`；完成后日志显示输出文件，弹「下载完成」窗（`打开文件` / `打开目录`，`os.startfile`），底部常驻按钮亦可再次打开。
- `max_chapters` 校验：空=0；非整数或负数弹「参数错误」。
- 同一时刻只允许一个预检/下载任务（运行中所有预检/下载按钮禁用，再点提示已有任务）。

### 2.4 进度与日志
- 预检：由 `precheck_book` 的 `progress(done,total)` 回调节流送入队列 → 进度条 determinate `预检 d/t`；下载：解析 `main.download_book` 的固定日志 `[预检] d/t` 与 `[d/t] 章名`（`[VIP]` 等其它日志不匹配）；任务开始为 indeterminate「进行中…」，结束为「预检完成/下载完成/失败」。
- 日志区只读（`state="disabled"`，可滚动），带 `[HH:MM:SS]` 前缀；界面自身消息与 4 个模块日志同一队列。
- **日志重定向**：`main._log`、`qqread_vip._log`、`qqread_precheck._log`、`qqread_config._log` 均替换为写入 `queue.Queue`；入库前用正则把 Cookie 键值形状（`uid=/fuid=/usid=/ywkey=/accesstoken=…`）的值替换为 `***`（纵深防御；模块本身只打印字段名/长度/脱敏值）。不读取、不显示、不写任何 Cookie 值。

### 2.5 线程模型
- 账号探测、书架、搜索、预检、下载均在 `threading.Thread(..., daemon=True)` 中执行；工作线程只做 `queue.put` 与调用被重定向的 `_log`，不碰任何 Tk 控件。
- 主线程 `root.after(100, _poll)` 消费队列并更新界面；登录状态 `root.after(1000, _poll_login)` 轮询；退出时 `WM_DELETE_WINDOW` 置 `_closing`，若登录器仍在跑则 `terminate()`。
- `import qq_gui` 不创建 Tk（入口在 `if __name__ == "__main__": main()`）；`main()` 开头清空 `HTTP_PROXY/HTTPS_PROXY/http_proxy/https_proxy/ALL_PROXY/all_proxy`。

---

## 3. 自测记录（2026-12-26，全部只读/离线，未调用任何写接口、未启动真实登录器）

| 项 | 命令/方法 | 结果 |
|---|---|---|
| 语法编译 | `C:\dev\venvs\playwright\Scripts\python.exe -m py_compile qq_gui.py` | 通过 |
| 窗口自测（venv） | `...\Scripts\python.exe qq_gui.py --smoke` | 输出 `SMOKE OK`，退出码 0，约 2.0s |
| 窗口自测（无 Pillow 的 C:\dev\python） | `C:\dev\python\python.exe qq_gui.py --smoke` | 输出 `SMOKE OK`，退出码 0（降级路径可用） |
| import 不含窗口 | `python -c "import qq_gui; ... tkinter._default_root"` | 0.09s，`_default_root is None`，不弹窗 |
| 离线逻辑 + GUI 事件自测（假 client，46 项断言） | 假 `fetch_bookshelf`（2 页合并/去重、pageSize=100、hasNext、code=-4→None、非 0 抛错、空页停止）；假 `search_books`；`App(auto=False)` 注入 `bookshelf/search_done/precheck_done/download_done/task_error/log/progress` 等事件；临时 `login_status.json` 驱动 `waiting_scan→scanned→done/error/timeout` 与旧状态过滤 | 46/46 PASS（含二维码 ImageTk 220×220 显示、下载完成弹窗、按钮启停、进度解析） |
| 启动器选解释器 | 同逻辑脚本 + `cmd /c GUI运行.bat --smoke` | 选中 `C:\dev\venvs\playwright\Scripts\pythonw.exe`；`--smoke` 运行后无残留 pythonw 进程 |
| `GUI运行.bat` 格式 | 字节检查 | 796 字节；纯 ASCII、无 BOM、20 处 CRLF、0 处裸 LF、无 goto |
| 真实匿名只读探测 | `probe_account()` / `fetch_bookshelf()` / `search_books("剑来")`（清代理后） | 账号 `anon`；书架 `code=-4` → 返回 None；搜索返回 10 条，首条《剑来》bid=22261199 |
| 界面目检 | 离线渲染截图（主窗 1180×800、登录对话框） | 布局正常，二维码/日志/进度条/按钮均正常显示 |

未做（按分工留给测试子代理/真实使用）：真实扫码登录全流程、真实已购章预检与下载、真实书架数据。

---

## 4. 已知限制 / 注意

1. **解释器**：只有 `C:\dev\venvs\playwright\Scripts\python(w).exe` 同时具备 tkinter + Pillow + numpy + playwright；用 `C:\dev\python` 直接跑 GUI 时窗口内二维码无法显示、VIP 章解密流水线不可用（免费章仍可下）。`GUI运行.bat` 已优先选 venv。
2. **扫码登录需要网络与桌面会话**：登录器会打开 Edge 窗口；「取消登录」只终止 `qq_login_win.py` 进程，Edge 窗口可能需手动关闭。登录失败最多尝试 3 次（与交接约定一致），仍失败请向用户求助。
3. **`homepage` 鉴权口径**：凭据存在但 `homepage` 返回 `code=-4`（data 为空）时，账号栏只能提示「未返回用户信息」，此时建议看日志里书架/预检的实际返回判断登录态。
4. **书架字段**：条目字段以接口文档 §1.2 为准（`bid/title/author/lastReadChapterId/lastChapterId`），GUI 对 `bookId/bookName/authorName` 等做了少量别名兜底；若登录后真实响应结构不同，界面会显示为空列，日志会记录每页返回条数便于排查（届时请主代理回填文档 §8）。
5. **下载耗时**：`max_chapters=0` 为全书（含逐章预检 + VIP 批量解密）；大书（如《剑来》1396 章）较慢，建议先用较小值预检/下载验证，界面有提示「0=全部；大书较慢」。下载中没有取消按钮（关闭窗口会结束进程，但不会清理 `output/` 里写了一半的 txt）。
6. **日志进度**依赖 `main.download_book` 的现有日志格式（`[预检] d/t`、`[d/t] 章名`）；若主代理后续改动这些字符串，进度条会退回「进行中…」不定进度，不影响功能。
7. **只用只读接口**：GUI 不调用 `bookshelf/add|delete|update/reading/process` 等任何写接口；不修改现有模块。
