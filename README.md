# pub-tools

微信公众号文章推送中继服务：本机生成文章 → 固定 IP 服务器上的 `pub-tools` 服务（HMAC 鉴权）→ 微信公众平台接口。

AppSecret 只保存在服务器上；本机只需要一个与服务端共享的 HMAC 密钥，即可把本地文章打包成草稿或提交发布。

## 特性

- **安全边界清晰**：客户端不接触 AppSecret / access_token，请求经 HMAC-SHA256 签名、时间窗校验与 nonce 防重放
- **文章打包**：把包含 `meta.json`、HTML 正文、封面与本地图片的目录打包为 zip，服务端校验后上传正文图片、封面并创建草稿
- **幂等推送**：同一幂等键重试不会重复创建草稿（状态落 SQLite，多 worker 安全）
- **多实例安全**：nonce、幂等记录、token、封面缓存共享同一 SQLite 文件，支持 `PUB_TOOLS_WORKERS` 扩容
- **轻量依赖**：服务端仅依赖 `fastapi`、`uvicorn`、`httpx`；客户端仅用 Python 标准库

## 目录结构

```
server/              FastAPI 服务端（鉴权、打包校验、微信 API 代理、SQLite 状态）
client/push.py       本机文章打包与签名推送脚本（仅标准库）
deploy/              systemd / Supervisor / Nginx 部署配置
example/article/     示例文章目录
tests/               单元、端到端与多进程测试
.env.example         服务端配置模板
DEPLOY.md            完整部署与排障文档
```

## 快速开始

### 服务端

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
# 编辑 .env，填写 WX_APPID / WX_APPSECRET / PUB_TOOLS_SHARED_SECRET
# 本地开发可将 PUB_TOOLS_DB_PATH 改为 data/pub-tools.sqlite3

mkdir -p data
.venv/bin/python -m server
```

默认监听 `127.0.0.1:8787`：

- `GET /healthz` 返回 `{"ok":true,"service":"pub-tools"}`
- `POST /v1/push` 接收签名推送请求

### 客户端

在项目根目录准备 `.env`（已被 `.gitignore` 忽略）：

```bash
PUB_TOOLS_SERVER=https://push.example.com
PUB_TOOLS_SHARED_SECRET=与服务端相同的共享密钥
```

然后直接推送即可（脚本会自动读取当前目录或项目根目录的 `.env`，命令行参数和环境变量优先）：

```bash
# 推送仓库自带的示例文章
python3 client/push.py --dir example/article

# 或推送 article/ 下自己生成的文章目录（article/ 已被 .gitignore 忽略，不会提交到仓库）
python3 client/push.py --dir ./article/<文章目录> --mode draft
```

`--dir` 可以指向任意包含 `meta.json` 的文章目录；`example/article` 只是仓库里的演示样例。

常用参数：

| 参数 | 说明 |
|---|---|
| `--dir` | 文章目录（必须含 `meta.json`） |
| `--mode draft\|publish` | `draft` 写草稿箱（默认）；`publish` 建草稿并提交发布（需企业已认证账号） |
| `--idempotency-key` | 默认取 bundle 的 SHA-256 前 32 位，重试不会重复建草稿 |
| `--env-file` | 指定 `.env` 路径（默认先找 `./.env`，再找项目根目录 `.env`） |
| `--timeout` | HTTP 超时，默认 120 秒 |
| `--bundle-out` | 额外保存生成的 zip 便于排查 |

文章目录结构、字段限制与正文 HTML 规则见 [DEPLOY.md](DEPLOY.md) 第 4 节。

## 配置

服务端配置来自环境变量，部署时统一放在 `.env`（已被 `.gitignore` 忽略）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `WX_APPID` | 必填 | 公众号 AppID |
| `WX_APPSECRET` | 必填 | 公众号 AppSecret |
| `PUB_TOOLS_SHARED_SECRET` | 必填，≥ 32 字符 | 客户端与服务端共享的 HMAC 密钥 |
| `PUB_TOOLS_HOST` / `PUB_TOOLS_PORT` | `127.0.0.1` / `8787` | 监听地址与端口 |
| `PUB_TOOLS_DB_PATH` | `data/pub-tools.sqlite3` | SQLite 状态文件；服务器模板默认 `/var/lib/pub-tools/pub-tools.sqlite3` |
| `PUB_TOOLS_WORKERS` | `1` | uvicorn worker 数 |
| `PUB_TOOLS_MAX_BUNDLE_BYTES` / `PUB_TOOLS_MAX_BODY_BYTES` | 20MB / 28MB | zip 与请求体大小上限 |
| `PUB_TOOLS_ALLOWED_IPS` | 空 | 来源 IP 白名单；经 Nginx 反代时留空 |
| `PUB_TOOLS_TLS_CERT` / `PUB_TOOLS_TLS_KEY` | 空 | 服务端自行终止 TLS 时配置 |

完整配置项与错误码见 [DEPLOY.md](DEPLOY.md) 第 5、6 节。

## 接口签名

请求头：`X-Pub-Tools-Timestamp`、`X-Pub-Tools-Nonce`、`X-Pub-Tools-Signature`，可选 `X-Idempotency-Key`。

```text
canonical = "POST\n/v1/push\n{timestamp}\n{nonce}\n{idempotency_key}\n{sha256_hex(body)}"
signature = hex(HMAC_SHA256(shared_secret, canonical))
```

请求体：

```json
{"mode": "draft", "bundle_base64": "<zip 的 base64>"}
```

## 部署

生产环境推荐通过 git 部署到服务器，使用 Nginx 终止 TLS、Supervisor 或 systemd 托管进程：

```bash
sudo git clone <仓库地址> /apt/servers/pub-tools
cd /apt/servers/pub-tools
sudo cp .env.example .env   # 修改配置并 chmod 640
```

systemd、Supervisor、Nginx 配置与证书、公众号 IP 白名单、升级和排障步骤详见 [DEPLOY.md](DEPLOY.md)。

## 测试

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest -q tests/test_service.py
.venv/bin/python tests/smoke_e2e.py
.venv/bin/python tests/multiprocess_store.py
.venv/bin/python tests/probe_issues.py
```
