# drissionpage-devtools-mcp

基于 **DrissionPage 和原生 Python CDP** 的浏览器调试 MCP 服务。提供 39 个工具，支持源码搜索、断点单步、网络与 WebSocket 分析、临时代理和独立 HTTP 请求。

[AGPL-3.0-only](LICENSE) · [第三方许可与商用说明](#许可证)

## 快速安装

需要 Python 3.11+。浏览器调试需要 Chrome、Edge 或兼容 Chromium 的浏览器。无需 Node.js、npm 或 Git。

**从 GitHub 安装或升级**，在 Python 虚拟环境中运行以下命令。

```bash
python -m pip install --upgrade "https://github.com/asidExxX/drissionpage-devtools-mcp/archive/refs/heads/main.zip"
```

**接入 Codex CLI**，在已安装服务的环境中执行。使用 Python 的绝对路径，方便 Codex 在其他终端或桌面端启动服务。

```bash
codex mcp add drissionpage-devtools -- "$(python -c 'import sys; print(sys.executable)')" -m drissionpage_devtools_mcp.server --port 9222
```

以上命令适用于 PowerShell、bash 和 zsh。用 `drissionpage-devtools-mcp --help` 检查安装。已有配置指向同一个 Python 环境时，升级后重新连接 MCP 即可。

[其他 MCP 客户端](#mcp-配置) · [临时使用代理](#临时使用代理) · [工具清单](#工具清单) · [启动参数](#参数) · [源码安装](#源码安装)

## 工作原理

```text
MCP 客户端
    │ stdio / MCP
Python 服务
    ├─ DrissionPage：启动或接管 Chrome/Chromium
    └─ Python CDP：源码、断点、调用栈、作用域、单步、网络、WebSocket
          │ WebSocket / Chrome DevTools Protocol
        浏览器
```

DrissionPage 管理浏览器，Python 直接连接浏览器的 CDP 接口。网页内的 JavaScript 由浏览器执行。

## 源码安装

需要修改代码或运行测试时，可克隆仓库并用安装脚本创建项目专用的 `.venv`。

```bash
git clone https://github.com/asidExxX/drissionpage-devtools-mcp.git
cd drissionpage-devtools-mcp
```

**Windows PowerShell**

```powershell
.\install.ps1
.\.venv\Scripts\drissionpage-devtools-mcp.exe --help
```

**macOS / Linux**

```bash
bash install.sh
./.venv/bin/drissionpage-devtools-mcp --help
```

## MCP 配置

以下为通用 stdio 配置。把 `command` 替换成安装服务的 Python 绝对路径，使用 `python -c "import sys; print(sys.executable)"` 可以查看当前路径。为调试选择单独的浏览器数据目录。

```json
{
  "mcpServers": {
    "drissionpage-devtools": {
      "command": "C:/path/to/drissionpage-devtools-mcp/.venv/Scripts/python.exe",
      "args": [
        "-m", "drissionpage_devtools_mcp.server",
        "--port", "9222",
        "--user-data-dir", "C:/path/to/dedicated-debug-profile"
      ]
    }
  }
}
```

macOS / Linux 将 `command` 改为 `.venv/bin/python` 的绝对路径即可。也可直接使用安装后的 `drissionpage-devtools-mcp` 命令。

浏览器和 CDP 连接在第一次调用浏览器工具时懒启动。MCP 握手、`tools/list` 和 `http_request` 不会启动浏览器。退出时保留普通浏览器窗口，释放本连接创建的临时代理上下文。

## 临时使用代理

0.4.0 支持按页面或按请求指定代理。临时换代理无需重启 Chrome，也无需改系统代理。

| 你可以直接说 | 对应调用 |
| --- | --- |
| 用 127.0.0.1:7890 代理打开 example.com，后面我要调试 JS | `new_page(url="https://example.com/", proxy="127.0.0.1:7890")` |
| 只用 SOCKS5 请求这个接口，返回前 4 KB | `http_request(url="https://example.com/api", proxy="socks5://127.0.0.1:1080", maxBytes=4096)` |
| 用预设代理查看这个站的 HTTP 状态 | `http_request(url="https://example.com/", method="HEAD", proxy="configured")` |
| 查看哪些标签页在用临时代理 | `list_pages()` |
| 关闭刚才的代理窗口及其弹窗 | `close_proxy_context(proxyContextId="上一步返回的 ID")` |

两种工具都接受单个 `host:port`（默认 HTTP）、`http://`、`https://`、`socks5://` 代理地址。SOCKS5 由代理解析域名。可选地为 MCP 进程设置环境变量 `DRISSIONPAGE_PROXY`，用 `proxy="configured"` 显式引用。缺少预设或地址无效时会报错。示例端口仅供演示，需已有代理服务。

**浏览器访问** 每次带代理调用 `new_page` 都创建独立的临时上下文，和原窗口隔离 Cookie、缓存及本地存储。该页子资源、后续 `navigate_page` 和同一上下文的弹窗沿用代理。指定代理时连回环地址也会交给代理，请只使用可信代理。`list_pages` 中的 `proxy` 表示本 MCP 设置的路由，不能证明实际出口 IP。省略代理的 `new_page` 沿用普通浏览器配置。切换回已有页面用 `select_page`。

Chrome 不支持代理 URL 内嵌账号密码。需认证时可用独立请求，或者让浏览器连接本机已认证的转发代理。仅本 MCP 创建的代理上下文允许通过 `close_proxy_context` 关闭。创建或首次导航失败时会尝试清理，不会自动改走直连重试。

**独立请求** `http_request` 支持 GET、HEAD，默认跟随重定向，设 `followRedirects=false` 可查看首跳。每次使用全新会话，不使用浏览器登录态，不运行 JS，不进入浏览器网络列表。省略代理时直连，忽略环境中的系统代理。需要认证时建议通过受保护的环境变量配置，避免把密码写进聊天或工具日志。返回 `status`、最终 `url`、`contentType`、`body`、`base64Encoded` 和 `bodyTruncated`。正文预览按解码前字节数限制，上限为 `--max-payload`。超时参数按毫秒设置连接和单次读取超时。

### 查找并等待接口

1. 可先调用 `clear_network_requests()` 清空当前页的 HTTP 记录，包括保留的导航历史。Cookie、浏览器缓存、WebSocket 记录不会受影响，旧 reqid 不复用。
2. 触发页面动作，调用 `wait_for_network_request(urlFilter="/api/", methods=["GET"], status=200, timeout=5000)`。先查当前导航已采集的记录，再等待新事件。可传 `afterReqid` 排除之前的请求。
3. 使用 `get_network_request(reqid=...)` 查看详情，或通过 `list_network_requests` 组合相同条件分页筛选。URL 子串忽略大小写，多个过滤条件同时生效，方法或资源类型列表内任一项匹配即可。

默认等请求完成，失败请求也会返回 `errorText`。流式接口或未读取正文的 fetch 可用 `waitFor="response"` 等到响应头，此时 `finished` 可能仍为 false。等待工具不会补发请求。

### 本版功能来源

DrissionPage 4.1.1.4 的[浏览器启动设置](https://www.drissionpage.cn/browser_control/browser_options/)说明代理在启动时生效。本版使用 [CDP Target.createBrowserContext](https://github.com/ChromeDevTools/devtools-protocol/blob/master/pdl/domains/Target.pdl) 对单个临时上下文指定代理。独立请求沿用 [Session 配置](https://www.drissionpage.cn/SessionPage/session_opt/) 的会话隔离思路，直接使用 Requests 控制流式读取和预览上限。

网络筛选与清理参考 [js-reverse-mcp 工具文档](https://github.com/zhizhuodemao/js-reverse-mcp/blob/main/docs/tool-reference.md)。等待行为参考 [DrissionPage 监听器](https://www.drissionpage.cn/browser_control/listener/)，复用已有 CDP 事件，保持原有 reqid 和调试会话。

## 工具清单

| 类别 | 工具 |
| --- | --- |
| 标签页 | `list_pages`, `select_page`, `new_page`, `navigate_page`, `close_proxy_context` |
| Frame | `list_frames`, `select_frame` |
| 执行与源码 | `evaluate_script`, `list_scripts`, `get_script_source`, `search_in_sources` |
| 断点与跟踪 | `set_breakpoint_on_text`, `list_breakpoints`, `remove_breakpoint`, `remove_all_breakpoints`, `trace_function`, `break_on_xhr`, `remove_xhr_breakpoint` |
| 暂停与单步 | `pause`, `resume`, `step_into`, `step_over`, `step_out`, `get_paused_info` |
| 页面预注入 | `inject_before_load`, `remove_injected_script` |
| 网络 | `list_network_requests`, `get_network_request`, `get_request_initiator` |
| 请求与等待 | `http_request`, `wait_for_network_request`, `clear_network_requests` |
| Console | `list_console_messages`, `get_console_message` |
| WebSocket | `list_websocket_connections`, `analyze_websocket_messages`, `get_websocket_messages`, `get_websocket_message` |
| 截图 | `take_screenshot` |

工具定义位于 `src/drissionpage_devtools_mcp/tool_snapshot.json`，现在它是 Python 服务的接口定义，不是子 MCP 的运行时快照。返回结果同时提供 JSON 文本和 `structuredContent`；内联截图返回 MCP 图片内容。错误使用 `isError=true`，不再把导航失败伪装成成功文本。

### 推荐的深度调试流程

1. `list_pages` → `select_page`，必要时 `list_frames` → `select_frame`。
2. `list_scripts` / `search_in_sources` 找到实际加载的脚本。
3. `get_script_source(url=..., startLine=..., endLine=...)` 读取局部源码。
4. `set_breakpoint_on_text(text=..., urlFilter=..., condition=...)` 设置断点。
5. 操作网页，或用 `evaluate_script(function="() => window.yourFunction()", mainWorld=true)` 触发。
6. `get_paused_info` 查看调用栈与作用域；暂停时 `evaluate_script` 可以直接读取当前顶层调用帧中的局部变量或执行表达式。
7. `step_into` / `step_over` / `step_out` / `resume` 继续调试。
8. `remove_all_breakpoints`、`remove_injected_script` 清理测试状态。

### 暂停、执行上下文与并发

- CDP 回复与事件由独立 Python 接收线程处理，没有把所有工具串行阻塞的全局锁。
- `evaluate_script` 命中断点时会立即返回 `paused=true` 和 `evaluationId`，而不是占住调用等待脚本完成。使用暂停信息工具继续检查；执行完成后，`resume` 或 `get_paused_info` 会返回 `completedEvaluations`。
- 默认在所选 frame 的隔离世界执行；`mainWorld=true` 直接在该 frame 主世界执行，支持同步和 async 函数。主世界可访问页面自己的全局变量，不依赖插入 `<script>` 标签。
- 暂停时使用 `Debugger.evaluateOnCallFrame`。局部赋值的求值返回值不等于恢复后业务执行一定采用该值，修改状态必须恢复后验证。此时不要返回需要恢复脚本才能完成的 Promise，应直接求值局部表达式。
- 支持同进程 iframe 与跨进程 iframe（OOPIF）；每个调试 session 独立记录脚本、断点和暂停状态。
- URL 断点跨导航保留，XHR 断点在导航时恢复；匿名 eval 脚本也能设置断点，但没有稳定 URL，因此不保证跨导航。
- `trace_function` 使用源码定位和条件断点，可跟踪不挂在 `window` 上的模块内部函数。不承诺识别所有 JavaScript 定义语法；无法自动识别时，用源码搜索和文本断点定位。函数跟踪不会替换原函数。

### 数据、ID 与可观测性

- 网络、Console、WebSocket 从服务接管所选页面后开始采集，不能补回接管前的完整历史。
- 默认只列出当前导航数据；`includePreserved*` 可以查看最多三次导航的保留数据。
- 记录数量、WebSocket 帧与载荷均有上限。被淘汰的 ID 会明确报错，不会把同一编号悄悄指向另一条记录。
- WebSocket 分组使用方向、前四字节和大小区间；二进制详情保留 CDP 的 base64 编码。类型提示仅是启发式判断，不是协议解码。
- WebSocket 的 `frameIndex` 始终是原始采集编号，方向过滤不会重编号；分组编号从未经过方向过滤的当前保留数据计算，流量变化后应重新分析。
- 源码行号对用户使用 1-based；CDP `lineNumber` / `columnNumber` 原始位置使用 0-based，列与字符 offset 按 JavaScript UTF-16 计算。
- `get_network_request` 推荐传入明确 `reqid`。省略时尝试读取 Chrome DevTools Network 面板当前选中项；该能力依赖 Chrome 前端内部模块，版本不兼容、面板未打开或请求未被采集时会明确提示使用 `reqid`。
- 工具超时并不意味着浏览器中的副作用已撤销。不要直接重放提交、支付或其他有副作用的脚本。

## 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--port` | `9222` | 浏览器本地调试端口 |
| `--browser-path` | 自动查找 | 浏览器可执行文件；也可用 `DRISSIONPAGE_BROWSER_PATH` |
| `--user-data-dir` | DP 默认 | 浏览器 profile，建议使用专门的调试目录 |
| `--headless` | 关闭 | 无界面模式 |
| `--chrome-arg=--xxx` | 无 | 可重复，直接交给浏览器启动器 |
| `--timeout` | `10` | CDP 命令和导航超时，秒 |
| `--script-timeout` | `30` | 脚本求值超时，秒 |
| `--max-records` | `2000` | 每页各类记录、每个连接的帧、每 session 脚本数上限 |
| `--max-payload` | `1000000` | 返回 body 或保存 WS 载荷的最大字符数 |
| `--no-category-network` | 关闭 | 隐藏原有六个 Network/WebSocket 工具及新增的三个请求与等待工具 |
| `--log-level` | `INFO` | Python 日志级别，日志只写 stderr |

工具的导航 `timeout` 参数仍使用毫秒；`0` 表示使用默认值。浏览器已经在指定端口运行时，新增 Chrome 启动参数或 profile 设置不一定生效，需要重启对应浏览器实例。

0.3.0 移除了 `--node-bin`、`--npm-bin`、`--devtools-project`、`--skip-build` 和任意参数转发；原浏览器参数与工具参数保留。旧的 `-- --no-category-network` 写法仍可识别。

本项目是调试器，不承诺反自动化检测。启用 Runtime/Debugger/Network 等调试域会改变页面可观察到的运行环境。


## 直接从 Python 调用

不通过 MCP 客户端，也可以复用同一套 Python 调试实现：

```python
from drissionpage_devtools_mcp.config import LauncherConfig
from drissionpage_devtools_mcp.runtime import BrowserRuntime

runtime = BrowserRuntime(LauncherConfig(port=9222))
try:
    print(runtime.call("list_pages", {}))
    print(runtime.call("list_scripts", {"filter": "app"}))
    print(runtime.call("evaluate_script", {
        "function": "() => document.title",
        "mainWorld": True,
    }))
finally:
    runtime.close()  # 断开自身调试连接，不关闭用户浏览器
```

## 测试

安装测试依赖：

```bash
python -m pip install -e '.[test]'
python -m pytest -q
```

- 单元测试：协议回复分发、断线、超时、接口定义、UTF-16 位置、WebSocket 分组。
- 浏览器测试使用本机临时 profile、本地 HTTP/WebSocket 测试页和模拟代理，检查路由、存储隔离、等待、清理与调试行为。没有浏览器时会跳过。
- MCP 集成测试：实际启动 stdio 服务，在 `PATH` 中没有 Node 的条件下验证工具发现、断点、暂停求值、恢复、截图与错误返回。
- 只跑不需要浏览器的测试：`python -m pytest -q -m 'not browser'`。

浏览器测试只关闭自己创建的隔离实例，不接管日常使用的端口或 profile。

## 许可证

从 **0.4.1** 起，本项目整体采用 [GNU Affero General Public License 第 3 版](LICENSE)（`AGPL-3.0-only`，仅第 3 版）。此前已按 Apache-2.0 发布的版本仍可按原许可使用。

如果你修改本程序并允许用户通过网络与修改版远程交互，须按 AGPL 第 13 条向这些用户显著提供免费获取该修改版对应源代码的途径。

源自 js-reverse-mcp 和 chrome-devtools-mcp 的第三方内容保留 [Apache-2.0 许可](LICENSES/Apache-2.0.txt)，详见 [NOTICE](NOTICE)。

DrissionPage 由包管理器单独安装，适用其自身许可。**商用 DrissionPage 需要另行获得作者授权**，请参阅[官方授权说明](https://www.drissionpage.cn/support/)。如需将其与本项目打包分发，请事先核对双方许可的兼容性。
