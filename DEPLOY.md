# pub-tools 部署说明

本机生成文章 → 固定 IP 服务器上的 pub-tools 服务（带 HMAC 认证）→ 微信公众平台接口。
AppSecret 只保存在服务器上，本机只需要一个与服务器共享的 HMAC 密钥。

适用版本：当前仓库（`server/__main__.py` 支持 `PUB_TOOLS_WORKERS`，状态落 SQLite）。

---

## 1. 架构与安全边界

```
 本机（Windows / macOS / Linux）                固定 IP 服务器（Linux）                  微信
┌──────────────────────────────┐        ┌──────────────────────────────────┐      ┌──────────────┐
│ client/push.py               │  HTTPS │ Nginx (TLS, 限流)                │      │ api.weixin.  │
│  打包 zip → base64 → HMAC 签名│──────▶│   └─▶ pub-tools (127.0.0.1:8787)    │─────▶│ qq.com       │
│  PUB_TOOLS_SHARED_SECRET        │        │        WX_APPSECRET (仅此处)     │      │              │
│  不接触 AppSecret / token     │        │        SQLite 共享状态            │      │              │
└──────────────────────────────┘        └──────────────────────────────────┘      └──────────────┘
```

| 位置 | 职责 | 不接触 |
|---|---|---|
| 本机 | 生成并排版文章、打包、签名、发起 POST | AppSecret、access_token |
| 服务器 | 验签、校验内容、上传正文图片与封面、建草稿（可选提交发布） | 原始素材库、本机其他文件 |
| 公众号后台 | 白名单只填**服务器公网 IP** | — |

---

## 2. 前置条件

| 项 | 要求 |
|---|---|
| 服务器 | Linux x86_64 / arm64，有固定公网 IP，Python ≥ 3.10（已在 3.13 验证） |
| 域名与证书 | 一个指向服务器公网 IP 的域名，用 Let's Encrypt 即可（客户端只允许 `https://`，`http://127.0.0.1` 仅供本机测试） |
| 公众号 | 已拿到 AppID / AppSecret（公众平台 → 设置与开发 → 基本配置） |
| 账号权限 | 个人订阅号 / 未认证账号：只能写到草稿箱（`--mode draft`）。企业已认证的公众号或服务号：可用 `--mode publish` 提交发布 |
| 服务器时间 | 已开启 NTP 对时（签名时间窗默认 300 秒） |

---

## 3. 服务器部署

以下命令假设代码放在 `/apt/servers/pub-tools`，服务以系统用户 `ming` 运行。

### 3.1 用 git 拉取代码

服务使用服务器已有用户 `ming`（可用 `id ming` 确认），无需创建新用户。

```bash
sudo git clone <你的仓库地址> /apt/servers/pub-tools
```

> 用 git 管理代码后，升级只需 `sudo git pull`（见 8.4），不用再手工拷贝文件。
> 本地开发目录里的 `.venv/`、`tests/`、`data/` 已被 `.gitignore` 忽略，不会被带到服务器。

### 3.2 安装依赖（独立虚拟环境）

```bash
cd /apt/servers/pub-tools
sudo python3 -m venv .venv
sudo .venv/bin/pip install --upgrade pip
sudo .venv/bin/pip install -r requirements.txt
```

依赖只有三个：`fastapi`、`uvicorn`、`httpx`。

### 3.3 填写服务器端配置

配置直接放在项目根目录的 `.env`（已在 `.gitignore` 中忽略，**不会**被 `git pull` 覆盖）：

```bash
cd /apt/servers/pub-tools
sudo cp .env.example .env
sudo nano .env
```

必须修改的三项：

```dotenv
WX_APPID=wx你的appid
WX_APPSECRET=你的appsecret
PUB_TOOLS_SHARED_SECRET=<随机串，至少 32 字符>
```

生成随机串：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

其余保持默认即可（默认值见第 6 节）。设置权限：

```bash
sudo chown root:ming /apt/servers/pub-tools/.env
sudo chmod 640 /apt/servers/pub-tools/.env
```

> `.env` 里含真实密钥，已被 `.gitignore` 忽略，不要 `git add -f` 提交，也不要放在 `article` 目录里。

### 3.4 安装 systemd 服务

不要复制单元文件，直接软链接到仓库里的版本，后续 `git pull` 更新配置后只需 `daemon-reload`：

```bash
sudo ln -sf /apt/servers/pub-tools/deploy/pub-tools.service /etc/systemd/system/pub-tools.service
sudo systemctl daemon-reload
sudo systemctl enable --now pub-tools
sudo systemctl status pub-tools --no-pager
```

单元文件做了三件事：

- `EnvironmentFile=/apt/servers/pub-tools/.env` 注入密钥与 `PUB_TOOLS_DB_PATH`（`.env.example` 默认 `/var/lib/pub-tools/pub-tools.sqlite3`）；
- `StateDirectory=pub-tools` 由 systemd 创建 `/var/lib/pub-tools` 并归属 `pub-tools`；
- `ProtectSystem=strict` + `ReadWritePaths=/var/lib/pub-tools`，进程只能写这一个目录（若把数据库改到其他路径，需同步修改 `ReadWritePaths` 并给 `pub-tools` 写权限）。

本机自检：

```bash
curl -s http://127.0.0.1:8787/healthz          # {"ok":true,"service":"pub-tools"}
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:8787/v1/push \
     -H "Content-Type: application/json" -d '{"mode":"draft"}'   # 401
```

### 3.5 配置 Nginx 与 TLS

```bash
sudo ln -sf /apt/servers/pub-tools/deploy/nginx-pub-tools.conf /etc/nginx/conf.d/pub-tools.conf
# 把仓库里 deploy/nginx-pub-tools.conf 的 server_name 和证书路径改成你的域名；证书可用 certbot 申请：
sudo certbot certonly --nginx -d push.example.com
sudo nginx -t && sudo systemctl reload nginx
```

> 用软链接后，改动仓库里的 `deploy/nginx-pub-tools.conf` 即生效（`git pull` 后记得 `sudo nginx -t && sudo systemctl reload nginx`）。若 certbot 自动改写了该文件，请把有意的改动提交回仓库，避免工作区变脏。

需要按实际情况修改的地方：

| 位置 | 改什么 |
|---|---|
| `server_name push.example.com;`（两处） | 你的域名 |
| `ssl_certificate` / `ssl_certificate_key` | 实际证书路径 |
| `http2 on;` | 需要 Nginx ≥ 1.25.1。更老的版本删掉这一行，把 `listen 443 ssl;` 改成 `listen 443 ssl http2;` |
| `limit_req ... rate=10r/m` | 推送频率上限（每客户端 IP 每分钟 10 次，突发 5） |
| `client_max_body_size 32m` | 必须大于 `PUB_TOOLS_MAX_BODY_BYTES`（默认 28MB） |
| `# allow ... / # deny all;` | 可选：只允许你的出口 IP 访问 `/v1/push` |

### 3.6 配置公众号 IP 白名单

公众平台 → 设置与开发 → 基本配置 → IP 白名单：**只填这台服务器的公网出口 IP**。
本机出口 IP 不要加。填错或不填时，服务会返回 502 并带错误码 `40164`。

### 3.7 备选：用 Supervisor 启动（不装 systemd 服务）

如果服务器习惯用 `supervisord` 管理进程（或容器里没有 systemd），跳过 3.4，改做下面几步。
前置条件 3.1–3.3 不变。

**第一步：代替 systemd 的 `StateDirectory`，手动建目录并授权**

```bash
sudo mkdir -p /var/lib/pub-tools /apt/logs/pubtools
sudo chown ming:ming /var/lib/pub-tools /apt/logs/pubtools
sudo chmod 750 /var/lib/pub-tools /apt/logs/pubtools
```

> `/var/lib/pub-tools` 必须对 `ming` 用户可写，否则启动时报 `unable to open database file`。
> `deploy/run.sh` 的可执行位已由 git 跟踪（100755），`git clone` / `git pull` 后无需再手动 `chmod`。

**第二步：放置启动脚本与 Supervisor 配置**

`deploy/run.sh` 负责加载 `/apt/servers/pub-tools/.env` 再 `exec` 服务进程，因此密钥不会写进 Supervisor 配置文件。配置里的 `environment=` 只传 `PUB_TOOLS_ENV_FILE` 等非敏感变量。

```bash
# 配置文件位置：Debian/Ubuntu 为 /etc/supervisor/conf.d/pub-tools.conf
#               RHEL/CentOS 为 /etc/supervisord.d/pub-tools.ini
sudo ln -sf /apt/servers/pub-tools/deploy/supervisor-pub-tools.conf /etc/supervisor/conf.d/pub-tools.conf
```

**第三步：加载并启动**

```bash
sudo supervisorctl reread
sudo supervisorctl update
sudo supervisorctl status pub-tools
```

`status` 显示 `RUNNING` 即可，再按 3.4 末尾的两条 `curl` 自检。

**第四步：确保 Supervisor 本身开机自启**

```bash
# Debian / Ubuntu（apt 安装的 supervisor）
sudo systemctl enable --now supervisor
# RHEL / CentOS
sudo systemctl enable --now supervisord
```

**日常操作**

```bash
sudo supervisorctl restart pub-tools          # 改完 /apt/servers/pub-tools/.env 后重启
sudo supervisorctl tail -f pub-tools stderr   # 看错误日志
sudo supervisorctl tail -f pub-tools          # 看标准输出日志
sudo supervisorctl stop pub-tools             # 停止
```

**Supervisor 下需要注意的五点**

| 事项 | 说明 |
|---|---|
| 不要同时启用 systemd 单元 | 两者都会监听 8787，同时启用会启动失败。用了 Supervisor 就不要再 `systemctl enable pub-tools` |
| 扩容不要用 `numprocs` | 多个 program 进程会争抢同一端口而失败。改 `PUB_TOOLS_WORKERS`（写在 `/apt/servers/pub-tools/.env` 里）让 uvicorn 自己开 worker |
| 日志位置 | 默认写到 `/apt/logs/pubtools/pubtools.out.log` 与 `pubtools.err.log`，由 Supervisor 按 20MB × 5 轮转；不再用 `journalctl -u pub-tools` |
| `.env` 需是 shell 可加载格式 | 每行 `KEY=value`，不要写 `export`，值里不要有未加引号的空格或 `$`；用 `secrets.token_urlsafe` 生成的密钥是安全的 |
| `stopasgroup=true` / `killasgroup=true` | 已在配置里，停止时会把 uvicorn 的 worker 子进程一起收掉，避免端口残留 |

---

## 4. 本机客户端使用

客户端 `client/push.py` 只依赖 Python 标准库（Python ≥ 3.10），可以整个目录单独拷走使用。

### 4.1 文章目录结构

```
my-article/
├── meta.json
├── article.html        # 文件名可通过 meta.json 的 "content" 字段改
├── cover.jpg           # 封面，供 meta.json 的 "cover" 引用
└── images/
    ├── a.jpg
    └── b.png
```

`meta.json` 示例：

```json
{
  "title": "示例文章：本机生成，服务器代推",
  "author": "作者名",
  "digest": "这是一段不超过 120 字的摘要。",
  "cover": "cover.jpg",
  "content_source_url": "https://example.com/post/1",
  "need_open_comment": 1,
  "only_fans_can_comment": 0
}
```

| 字段 | 必填 | 限制 |
|---|---|---|
| `title` | 是 | ≤ 32 字 |
| `cover` | 是 | 包内相对路径，`.jpg/.jpeg/.png`，≤ 1MB |
| `content` | 否 | 正文文件名，默认 `article.html` |
| `author` | 否 | ≤ 16 字 |
| `digest` | 否 | ≤ 120 字 |
| `content_source_url` | 否 | ≤ 1024 字 |
| `need_open_comment` / `only_fans_can_comment` | 否 | 只能是整数 `0` 或 `1` |

正文（`article.html`）规则，不满足会在上传前直接报 `400 invalid_bundle`，不会悄悄丢图：

- 正文 UTF-8 字符数 < 20000，字节数 < 1MB（含图片链接替换后复核一次）；
- 本地图片写成 `<img src="images/a.jpg">`，**必须加引号**，路径相对正文文件所在目录，支持 `.jpg/.jpeg/.png`，单张 ≤ 1MB，本地图片 ≤ 50 张；
- 外链图片只允许 `mmbiz.qpic.cn` / `mmbiz.qlogo.cn`（微信会过滤其他域名）；
- 不要出现 `data:` URI、CSS `url(...)`、`<script>/<iframe>/<object>/<embed>/<form>`（微信会剔除，服务端会拒绝）；
- 已上传过的微信图片链接可以直接写在正文里，服务端原样保留。

### 4.2 推送

Linux / macOS（推荐：把配置放进本机 `.env`，脚本自动读取）：

```bash
# 项目根目录或当前目录的 .env
PUB_TOOLS_SERVER=https://push.example.com
PUB_TOOLS_SHARED_SECRET=与服务器 /apt/servers/pub-tools/.env 中相同的值

python3 client/push.py --dir ./my-article                    # 默认 --mode draft
```

也可以用环境变量（优先级高于 `.env`）：

```bash
export PUB_TOOLS_SERVER="https://push.example.com"
export PUB_TOOLS_SHARED_SECRET="与服务器 /apt/servers/pub-tools/.env 中相同的值"
python3 client/push.py --dir ./my-article
```

Windows PowerShell：

```powershell
$env:PUB_TOOLS_SERVER = "https://push.example.com"
$env:PUB_TOOLS_SHARED_SECRET = "..."
python client\push.py --dir .\my-article
```

参数：

| 参数 | 说明 |
|---|---|
| `--dir` | 文章目录（必须含 `meta.json`） |
| `--env-file` | 指定 `.env` 路径，默认先找 `./.env`，再找项目根目录 `.env` |
| `--server` | 服务地址，默认取 `PUB_TOOLS_SERVER`（命令行 > 环境变量 > `.env`） |
| `--secret` | 共享密钥，默认取 `PUB_TOOLS_SHARED_SECRET`（建议用环境变量或 `.env`，避免进命令历史） |
| `--mode draft\|publish` | `draft` 写草稿箱（默认）；`publish` 建草稿后提交发布（需企业已认证） |
| `--idempotency-key` | 默认取 bundle 的 SHA-256 前 32 位，**同一内容重试不会重复建草稿**；同内容确实要再发一篇时手工指定一个新 key |
| `--timeout` | HTTP 超时，默认 120 秒 |
| `--bundle-out` | 额外把生成的 zip 存到指定路径，便于排查 |

成功返回：

```json
{
  "ok": true,
  "mode": "draft",
  "title": "示例文章",
  "draft_media_id": "MEDIA_ID",
  "thumb_media_id": "THUMB_MEDIA_ID",
  "images_uploaded": 1
}
```

`--mode publish` 且账号有权限时会多一个 `publish_id`。

返回 `409 idempotency_in_progress` 时客户端会自动换 nonce 重试（最多 3 次，幂等键不变），无需人工干预。

### 4.3 定时推送

Linux 用 cron 或 systemd timer，密钥放权限 600 的 env 文件，不要写在 crontab 行里：

```bash
# ~/.config/pub-tools/client.env  (chmod 600)
PUB_TOOLS_SERVER=https://push.example.com
PUB_TOOLS_SHARED_SECRET=与服务器相同的值
```

```cron
# crontab -e   每天 08:00 推送 ./article
0 8 * * * cd /home/me/pub-tools && set -a && . /home/me/.config/pub-tools/client.env && set +a && /usr/bin/python3 client/push.py --dir ./article >> /home/me/pub-tools/push.log 2>&1
```

> cron 不会加载 shell profile，所以要在命令里显式 source env 文件。

Windows 任务计划程序：程序填 `python.exe`，参数填 `client\push.py --dir D:\articles\today`；在任务属性里设置环境变量（或用一个调用脚本先设置 `$env:PUB_TOOLS_SERVER` / `$env:PUB_TOOLS_SHARED_SECRET` 再执行）。密钥会以当前用户环境变量形式保存在本机，注意该账号的登录安全。

---

## 5. 接口约定（自研客户端时参考）

`POST /v1/push`，`Content-Type: application/json`。

请求头：

| 头 | 说明 |
|---|---|
| `X-Pub-Tools-Timestamp` | Unix 秒，与服务器时间偏差 ≤ `PUB_TOOLS_MAX_SKEW_SECONDS`（默认 300） |
| `X-Pub-Tools-Nonce` | 8–64 字符随机串，服务端按 SQLite 记录去重 |
| `X-Idempotency-Key` | 可选，≤ 128 字符；参与签名 |
| `X-Pub-Tools-Signature` | 见下 |

签名（hex，小写）：

```
canonical = "POST\n/v1/push\n{timestamp}\n{nonce}\n{idempotency_key}\n{sha256_hex(body)}"
signature = hex(HMAC_SHA256(shared_secret, canonical))
```

请求体：

```json
{"mode": "draft", "bundle_base64": "<zip 的 base64>"}
```

zip 内结构即第 4.1 节的目录；大小上限 `PUB_TOOLS_MAX_BUNDLE_BYTES`（默认 20MB），base64 后整体不得超过 `PUB_TOOLS_MAX_BODY_BYTES`（默认 28MB），超过返回 `413`。

错误响应统一格式：

```json
{"ok": false, "error": {"code": "invalid_bundle", "message": "..."}}
```

| HTTP | `error.code` | 含义与处理 |
|---|---|---|
| 400 | `bad_request` | JSON / `mode` / base64 / 幂等键长度不合法 |
| 400 | `invalid_bundle` | 文章内容或 zip 结构不合规，`message` 指明具体字段或规则 |
| 401 | `unauthorized` | 缺认证头、时间戳非法、nonce 长度非法 |
| 401 | `stale_timestamp` | 本机与服务器时间偏差过大，检查 NTP |
| 401 | `bad_signature` | 密钥不一致，或 method / path / 幂等键 / body 被改动 |
| 401 | `replay` | nonce 已用过（重发请重新签名、换 nonce） |
| 403 | `ip_not_allowed` | 仅在直连服务并配置 `PUB_TOOLS_ALLOWED_IPS` 时出现 |
| 403 | `wechat_api_error` + `errcode=48001` | 账号无发布权限（`publish` 需企业已认证），改用 `draft` |
| 409 | `idempotency_conflict` | 同一幂等键配了不同的请求体 |
| 409 | `idempotency_in_progress` | 同键请求仍在处理，稍后重试（客户端已自动重试） |
| 413 | `payload_too_large` | 请求体或 bundle 超限，调大配置或压缩图片 |
| 500 | `internal_error` | 未预期异常，看服务日志 |
| 502 | `wechat_api_error` | 微信接口报错，`message` 带 errcode 与提示（如 40164 白名单、40125 AppSecret 错误、45009 配额） |
| 502 | `wechat_network_error` | 服务器访问微信接口网络异常；**不会自动重试**（建草稿非幂等），用同一幂等键重推是安全的 |

---

## 6. 配置项（`/apt/servers/pub-tools/.env`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `WX_APPID` | 必填 | 公众号 AppID |
| `WX_APPSECRET` | 必填 | 公众号 AppSecret |
| `PUB_TOOLS_SHARED_SECRET` | 必填，≥ 32 字符 | 客户端/服务端共享的 HMAC 密钥 |
| `PUB_TOOLS_HOST` | `127.0.0.1` | 监听地址；Nginx 反代时保持默认 |
| `PUB_TOOLS_PORT` | `8787` | 监听端口 |
| `PUB_TOOLS_MAX_SKEW_SECONDS` | `300` | 签名时间窗 |
| `PUB_TOOLS_MAX_BUNDLE_BYTES` | `20971520`（20MB） | zip 解压前大小上限 |
| `PUB_TOOLS_MAX_BODY_BYTES` | `29360128`（28MB） | HTTP 请求体上限；必须大于 bundle × 4/3 + 64KB，启动时会校验 |
| `PUB_TOOLS_MAX_CONCURRENT_PUSHES` | `4` | 每个 worker 内并发处理的推送数，保护微信配额 |
| `PUB_TOOLS_DB_PATH` | `data/pub-tools.sqlite3`（`.env.example` 中设为 `/var/lib/pub-tools/pub-tools.sqlite3`） | 共享 SQLite 文件，**同机所有 worker/实例必须指向同一个文件**；systemd 部署只能写 `/var/lib/pub-tools`，改路径需同步改 `ReadWritePaths` |
| `PUB_TOOLS_WORKERS` | `1` | uvicorn worker 数，多实例安全的扩容方式（建议 2 起步） |
| `PUB_TOOLS_IDEMPOTENCY_WAIT_SECONDS` | `60` | 同键重复请求等待首个请求完成的最长时间 |
| `PUB_TOOLS_PROCESSING_LOCK_TTL` | `300` | 处理中声明的崩溃回收时间；进程被杀后最多等这么久才允许同键重试 |
| `PUB_TOOLS_COVER_WAIT_SECONDS` | `15` | 等其他实例上传同一封面时的等待上限，超时则自行上传 |
| `PUB_TOOLS_ALLOWED_IPS` | 空 | 来源 IP 白名单；**经 Nginx 反代时必须留空**（后端看到的都是 127.0.0.1），来源限制放到 Nginx 层 |
| `PUB_TOOLS_TLS_CERT` / `PUB_TOOLS_TLS_KEY` | 空 | 让服务自己终止 TLS 时同时设置，并把 `PUB_TOOLS_HOST` 改为 `0.0.0.0`；此时可开启 `PUB_TOOLS_ALLOWED_IPS` |

改完配置后：`sudo systemctl restart pub-tools`。

---

## 7. 多实例与扩容

- 状态（nonce、幂等声明与结果、access_token、封面 media_id 缓存）都在同一个 SQLite 文件里，WAL 模式 + `BEGIN IMMEDIATE` 做跨进程原子声明。
- 同机扩容：在 `/apt/servers/pub-tools/.env` 里加 `PUB_TOOLS_WORKERS=2`（或 4），重启即可；所有 worker 自动共享 nonce 去重、幂等结果、token 与封面缓存，同一个幂等键并发到达只会建 1 篇草稿。
- 多机部署**不适用**：SQLite 在网络文件系统上锁不可靠。要多机需先把 `server/store.py` 换成 Postgres / Redis 实现（接口已隔离，其余代码不用动）。
- 单机建议上限 4 个 worker（受微信 API 配额和 `PUB_TOOLS_MAX_CONCURRENT_PUSHES` 制约，不是 CPU 瓶颈）。

---

## 8. 运维

### 8.1 日志

- 用 systemd 启动：`sudo journalctl -u pub-tools -f`
- 用 Supervisor 启动：`sudo supervisorctl tail -f pub-tools stderr`，文件在 `/apt/logs/pubtools/pubtools.err.log` 与 `pubtools.out.log`

服务本身不打印密钥、token；排障主要看 HTTP 状态码与返回的 `error.code / errcode`。Nginx 访问日志在 `/var/log/nginx/access.log`。

### 8.2 备份

需要备份的只有两个东西：`/apt/servers/pub-tools/.env`（离线妥善保管）和 SQLite（丢了只是幂等记录和 token 缓存清空，不影响已发布内容）。

```bash
sudo sqlite3 /var/lib/pub-tools/pub-tools.sqlite3 ".backup '/var/backups/pub-tools-$(date +%F).sqlite3'"
```

### 8.3 已知需要人工照看的两件事

1. **封面永久素材会累积**：每次新封面都会调 `material/add_material` 生成永久素材（同一封面 6 小时内按哈希复用），微信素材库有总量上限。建议定期在公众平台后台「素材管理 → 图片」清理不再使用的封面，或用 `material/del_material` 批量删除。
2. **共享密钥轮换**：目前不支持双密钥并行，轮换时需同时改服务器 `PUB_TOOLS_SHARED_SECRET` 并重启、更新本机环境变量，中间窗口内推送会 401。选在没有定时任务执行的时段操作。

### 8.4 升级代码

```bash
cd /apt/servers/pub-tools && sudo git pull --ff-only
sudo .venv/bin/pip install -r requirements.txt
# 若本次拉取改动了 deploy/ 下的单元或 Nginx 配置（配置已软链接）：
sudo systemctl daemon-reload
sudo nginx -t && sudo systemctl reload nginx
sudo systemctl restart pub-tools && curl -s http://127.0.0.1:8787/healthz
# 用 Supervisor 启动时改为：sudo supervisorctl restart pub-tools
```

`.env` 与 `.venv/`、`data/` 都被 `.gitignore` 忽略，`git pull` 不会覆盖服务器配置和虚拟环境。

SQLite schema 由 `store.py` 启动时 `CREATE TABLE IF NOT EXISTS` 维护；当前无破坏性变更。升级前建议按 8.2 备份一次。

### 8.5 健康检查

`GET /healthz` 无需认证，返回 `{"ok":true,"service":"pub-tools"}`，不暴露版本或配置。可接外部探活；注意 Nginx 示例配置只把它暴露在同域名下。

---

## 9. 常见故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动即退出，日志 `missing required env vars` | `/apt/servers/pub-tools/.env` 缺必填项 | 检查三项必填变量与文件权限（`ming` 用户需可读，`root:ming 640`） |
| 启动报 `PUB_TOOLS_MAX_BODY_BYTES is too small ...` | 调小了 body 上限但没调 bundle 上限 | 保持 body ≥ bundle × 4/3 + 64KB，或同步调小 bundle |
| 启动报 `unable to open database file` | systemd 未创建状态目录，或手工运行 `python -m server` 时目录不存在 | 用 systemd 启动（自动建 `/var/lib/pub-tools`）；手工运行时先 `mkdir -p data` |
| 推送 401 `bad_signature` | 两端密钥不一致；中间有代理改写了 path/method | 核对 `PUB_TOOLS_SHARED_SECRET`；确认经 Nginx 转发后 `request.url.path` 仍为 `/v1/push` |
| 推送 401 `stale_timestamp` | 本机或服务器时间偏差 > 300 秒 | 两端都开 NTP；临时可调大 `PUB_TOOLS_MAX_SKEW_SECONDS` |
| 推送 401 `replay` | 重放了旧请求；自研客户端复用了 nonce | 每次请求重新生成 nonce 与时间戳 |
| 推送 502 `40164` | 服务器公网 IP 不在公众号白名单 | 加到白名单，或确认服务器出口 IP（多网卡/NAT 以实际出口为准） |
| 推送 502 `40125` / `40013` | AppSecret / AppID 错误 | 重新核对，必要时在公众平台重置 AppSecret |
| 推送 403 `48001` | 账号无 `freepublish` 权限 | 改用 `--mode draft`，在后台或订阅号助手手动群发；或升级为企业已认证账号 |
| 推送 502 `wechat_network_error` | 服务器访问 `api.weixin.qq.com` 不通 | 检查服务器出网/DNS/防火墙；用同一幂等键重推即可，不会重复建草稿 |
| 推送 413 | 文章或图片过大 | 单图压到 1MB 内、正文 < 2 万字符；或按第 6 节调大两个上限并同步调大 Nginx `client_max_body_size` |
| 推送 400 `invalid_bundle` | 正文里有外链图、`data:`、未加引号的 `src`、`<script>` 等 | 按 `message` 提示改文章 HTML |
| Nginx 返回 413 而服务未收到请求 | Nginx `client_max_body_size` 小于服务端上限 | 调到 32m 或更大 |
| Nginx 返回 503 | 触发限流 `limit_req` | 正常保护行为；批量补发时降低频率或调大 `rate` |
| 推送成功但公众号里图片裂开 | 图片未走 `uploadimg`，或正文是外链图 | 本服务会拒绝外链图；若仍出现，检查是否用了 `--bundle-out` 后手工改包 |
| 重复建了草稿 | 两次请求 body 不同，导致默认幂等键不同 | 确认文章未在两次之间被修改；若有意重发，显式传新的 `--idempotency-key` |
| 卡在 `409 idempotency_in_progress` | 上一个同键请求仍在处理，或进程崩溃后锁未过期 | 等 `PUB_TOOLS_PROCESSING_LOCK_TTL`（默认 300 秒）后自动可重试；或查日志确认前一个请求状态 |
| 多 worker 下偶发 `database is locked` | 写竞争超出 5 秒 busy timeout | 已自动重试；持续出现说明磁盘过慢，减少 worker 数或换 SSD |

---

## 10. 上线前检查清单

- [ ] `/apt/servers/pub-tools/.env` 权限 `640 root:ming`，`PUB_TOOLS_SHARED_SECRET` ≥ 32 位随机串，未提交到版本库
- [ ] 公众号后台 IP 白名单只含服务器公网 IP
- [ ] `/healthz` 返回 200，未签名 POST 返回 401
- [ ] 本机推送一篇测试文章成功，草稿箱可见、正文图片正常显示
- [ ] Nginx 已启用 TLS（HTTP 80 自动 301 到 HTTPS），客户端使用 `https://` 地址
- [ ] `PUB_TOOLS_ALLOWED_IPS` 留空（走 Nginx）；如需来源限制，已写在 Nginx 的 `allow/deny`
- [ ] 服务器与本机均已开启 NTP 对时
- [ ] 公众号类型确认：个人订阅号 / 未认证账号只使用 `--mode draft`
- [ ] 已了解封面永久素材需定期清理
- [ ] `PUB_TOOLS_WORKERS` 已按需设置（默认 1；扩容从 2 开始）
