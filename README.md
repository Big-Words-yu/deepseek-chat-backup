# DeepSeek 网页端对话备份

一键把 [chat.deepseek.com](https://chat.deepseek.com) 的全部对话保存成本地 Markdown，支持增量同步。

> 现有的 DeepSeek 导出工具几乎都是浏览器扩展，解决的是「导出当前这一个对话」。
> 这个项目解决的是另一件事：**把几百个对话一次性备份下来，以后有新对话只补差异**。
> 不装扩展，一个 Python 脚本 + 一个 bat。

## 特性

- **全量 + 增量**：首次拉全部历史，之后按会话 `updated_at` 判重，没有变化的直接跳过
- **不装扩展**：通过 Chrome DevTools Protocol 连上你已登录的 Edge，不需要导出 Cookie 或重新扫码
- **保留完整结构**：用户提问、模型回答、思考过程（折叠）、工具调用次数、附件名、原会话链接
- **断点续传**：中断后重跑，已完成的会话不会重复下载
- **单文件脚本**：除了 `websocket-client` 没有别的依赖

## 快速开始

前置：Windows + Microsoft Edge + Python 3.8 以上

1. 确认 Edge 已登录 https://chat.deepseek.com
2. 双击 `一键保存.bat`

首次运行会自动准备一个专用浏览器配置（从主 Edge 复制登录态），开一个独立窗口，
然后拉取全部历史会话（500 个约 7 分钟）。之后每次只同步差异（实测 4 秒）。

这个专用实例和你日常用的浏览器互不干扰：不共享扩展，不会关你的标签页，
也不会触发 Edge 的远程调试确认弹窗。

### 命令行

```bash
python save_deepseek.py            # 增量同步（默认）
python save_deepseek.py --full     # 全量重拉
python save_deepseek.py --stats    # 只看统计，不下载
python save_deepseek.py --limit 5  # 本次最多处理 5 个
python save_deepseek.py --delay 1  # 放慢请求间隔（默认 0.6 秒）
python save_deepseek.py --no-launch  # 不要自动启动浏览器
```

### 输出

```
data/
├── index.json          会话索引：标题、消息数、更新时间、文件名
├── .state.json         同步状态（增量判断依据）
└── sessions/
    └── 2026-11-28_域名年费120元贵不贵_4aa0feab.md
```

单个 Markdown 的结构：

```markdown
# 会话标题

| 项目 | 内容 |
| --- | --- |
| 会话 ID | `4aa0feab-...` |
| 模型 | default |
| 最后更新 | 2026-11-28 02:04 |
| 消息数 | 4 |
| 原始链接 | https://chat.deepseek.com/a/chat/s/4aa0feab-... |

---

## 1. 🧑 用户 · 2026-11-28 02:03

一年120的域名费用贵不贵

---

## 2. 🤖 DeepSeek · 2026-11-28 02:03

<details>
<summary>思考过程</summary>

用户想知道每年120元的域名费用是否贵……

</details>

一年120元的域名费用贵不贵，**关键要看域名的后缀是什么**……

> 工具调用：联网检索 1 次、打开网页 3 次
```

## 原理

### 为什么用接口而不是抓 DOM

DOM 抓取要处理虚拟滚动、折叠块、代码高亮结构，而且 DeepSeek 一改版选择器就失效。
换成直接调页面自己的接口，拿到的就是结构化 JSON，一次请求一个会话，不用担心滚动加载漏消息。

三个关键接口（都在页面上下文里 `fetch`，自动带上同源 Cookie）：

| 用途 | 接口 |
| --- | --- |
| 会话列表 | `GET /api/v0/chat_session/fetch_page` |
| 会话消息 | `GET /api/v0/chat/history_messages?chat_session_id=<id>` |
| 当前用户 | `GET /api/v0/users/current` |

鉴权头是 `Authorization: Bearer <localStorage.userToken.value>` —— 这个值本身就是可直接使用的 token，不需要解密。

### 踩坑一：分页参数

`fetch_page` 的分页参数不是常见的 `offset` / `page` / `cursor`，试这些全部返回第一页。
真实参数只能从前端 bundle 里翻出来：

```js
http.get("/api/v0/chat_session/fetch_page", {
  query: mode === "gte"
    ? { "gte_cursor.pinned": pinned, "gte_cursor.updated_at": updatedAt, count }
    : { "lte_cursor.pinned": pinned, "lte_cursor.updated_at": updatedAt, count }
})
```

引号里那两个带点的键名是字面量，请求会变成：

```
/api/v0/chat_session/fetch_page?count=100&lte_cursor.pinned=false&lte_cursor.updated_at=1794317372.951
```

两个额外约束：

- `count` 上限是 **100**，超过返回 `{"biz_code":1,"biz_msg":"illegal count"}`；小于等于 1 也非法
- 游标是**闭区间**，下一页会重复上一页的最后一条，按会话 ID 去重即可

### 踩坑二：Edge 136+ 不让默认配置目录开调试端口

从 Chromium 136 开始，`--remote-debugging-port` 如果作用于**默认用户数据目录**，会被**静默忽略**——
浏览器正常启动、不报错、端口就是不监听。启动日志里只有一句：

```
DevTools remote debugging requires a non-default data directory
```

而 DeepSeek 的登录态正好就在默认目录里。

**试过的弯路：目录联接（junction）**

用 `mklink /J` 给同一份数据换个访问路径，确实能绕过端口限制（Edge 只做字符串比对），
但有两个副作用：

1. Edge 对默认目录启动的实例，每次连接都会弹「是否允许远程调试」的确认框，点过也不记住
2. 必须关掉用户正在使用的浏览器，才能独占那份配置

**最终方案：独立配置目录 + 首次迁移登录态**

`--user-data-dir` 指向一个全新的目录，Edge 就把它当成普通开发环境，端口正常开、**不弹确认框**。

登录态按需要的那几样文件复制过去即可：

```
%LOCALAPPDATA%\Microsoft\Edge\User Data\Local State          → 加密密钥
%LOCALAPPDATA%\Microsoft\Edge\User Data\Default\Local Storage → 含 userToken 的 localStorage
```

`Local State` 里的密钥用 Windows DPAPI 加密，同一用户同一台机器可直接解密，所以复制过去就能用：
DeepSeek 仍是登录状态，不需要重新扫码。Cookies、扩展、书签都不复制，目录保持干净。

脚本在首次运行时自动完成这一步；之后这个专用实例就一直带着登录态，随用随开。

### 为什么用 CDP 而不是 Selenium / Playwright

这两者通常要自己管理浏览器实例，而这里的需求是「接管用户已经登录的那个浏览器」。
直接用 CDP 的 WebSocket，不引入额外框架，脚本能保持单文件。

## 已知限制

- **只在 Windows + Edge 上验证过**。Chrome 同理，改一下可执行文件路径即可，但没实测
- **依赖 DeepSeek 内部接口**。`/api/v0/` 不是公开 API，随时可能变更；变更后需要重新对齐参数
- **需要 Python**。如果你不想装 Python，用现成的浏览器扩展更合适
- 首次运行会在 `%LOCALAPPDATA%\DSBackupProfile` 建一个专用配置目录，并开一个独立的 Edge 窗口；
  之后它会一直存在，脚本只连接、不重启它，也不影响你日常用的浏览器
- 如果 DeepSeek 登录失效，删掉 `DSBackupProfile\Default\Local Storage` 再运行，会重新从主配置迁移
- 在网页端删除的会话，本地已备份的 Markdown 不会被自动删除，只从 `index.json` 移除

## 免责声明

本工具通过浏览器调试协议读取**当前已登录账号自己**的对话数据，用途是个人备份。
请勿用于获取他人数据。使用前请自行确认符合 DeepSeek 的服务条款。

## License

[MIT](LICENSE)

---

## English

A CLI tool to back up **all** your DeepSeek web chats to Markdown, with incremental sync.

Most existing tools are browser extensions that export one conversation at a time.
This one connects to your already-logged-in Edge via the Chrome DevTools Protocol,
pulls every session through DeepSeek's own API, and only re-fetches what changed.

```bash
python save_deepseek.py          # incremental
python save_deepseek.py --full   # full re-sync
```

**Requires:** Windows, Microsoft Edge (logged in to chat.deepseek.com), Python 3.8+.

Two non-obvious things this project documents:

1. `fetch_page` pagination uses literal dotted keys — `lte_cursor.pinned` / `lte_cursor.updated_at`, `count` ≤ 100.
2. Chromium 136+ silently ignores `--remote-debugging-port` on the default user-data-dir.
   Workaround: a dedicated profile directory (`%LOCALAPPDATA%\DSBackupProfile`), with the
   login state copied over once from `Local State` + `Default\Local Storage`.
   A separate profile also avoids Edge's recurring "allow remote debugging?" prompt.
