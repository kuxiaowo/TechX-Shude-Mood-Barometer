# TechX Shude Mood Barometer

一个使用 FastAPI、Jinja2 和 SQLite 的学生心情记录应用。认证由独立部署的
NetHub Accounts 提供，TechX 只保存本网站成员、角色和业务资料，不需要 Node.js
构建流程。

## 账号模型

- 账号由学校在 Accounts 单独创建。本站按 sub 标识成员，登录和被保护请求同步用户名与审核通过的昵称。
- 年级、项目、隐私同意、心情记录及权限仅存本站。本站不存登录密码，不支持注册、修改姓名或自行改昵称。
- 本地会话为不透明 Cookie，支持 Accounts 后端退出通知。中央状态不可用时受保护请求返回 503。
- 访问与操作审计统一在 Accounts，审计不包含心情日记。

## 功能

- 每日 PANAS-C-SF 10 项心情量表、心情日历、历史和趋势图。
- 旧格式 emoji 与文字记录归档。
- 私人设置仅维护年级和项目。
- 管理后台：本地成员搜索、详情、记录与角色管理。

网站用户列表只显示访问过 TechX 的本地成员，不会列出 Accounts 中的全部用户。

## 技术栈和目录

- Python 3.12、FastAPI、Authlib、Jinja2、SQLite、Uvicorn。
- `main.py`：应用、路由和自动数据库升级。
- `techx_auth.py`：OIDC 配置、不透明会话和退出令牌校验。
- `scripts/apply_auth_mapping.py`：将 Accounts 迁移映射应用到 TechX 备份库。
- `deploy-first-run.sh`：Conda 和 systemd 用户服务部署脚本。
- `tests/`：业务及统一认证回归测试。

## Accounts 客户端配置

先在 NetHub Accounts 项目中注册机密 Web 客户端。下面的地址必须替换成 TechX 的
真实 HTTPS 域名，回调地址必须精确匹配：

```bash
python -m app.cli register-client \
  --client-id techx \
  --name TechX \
  --redirect-uri https://techx.example.com/auth/callback \
  --launch-uri https://techx.example.com/ \
  --backchannel-logout-uri https://techx.example.com/auth/backchannel-logout
```

把命令输出的客户端密钥安全地写入 TechX 的 `.env`，不要提交到 Git。若 Accounts
仓库中的 CLI 参数发生调整，以该项目的 `python -m app.cli --help` 为准。

## 本地运行

推荐使用独立 Conda 环境：

```bash
conda create -n techx-shude-mood-barometer python=3.12 pip
conda activate techx-shude-mood-barometer
python -m pip install -r requirements.txt
cp .env.example .env
```

修改 `.env`：

```env
MOOD_HOST=127.0.0.1
MOOD_PORT=5000
MOOD_DB_PATH=data/mood_barometer.sqlite3
MOOD_PUBLIC_BASE_URL=https://techx.example.com
MOOD_SESSION_COOKIE_SECURE=true
ACCOUNTS_ISSUER=https://auth.nethub.wiki
ACCOUNTS_CLIENT_ID=techx
ACCOUNTS_CLIENT_SECRET=replace-with-the-client-secret
```

`MOOD_PUBLIC_BASE_URL` 不得带路径或末尾 `/`。生产环境必须使用 HTTPS 并保持
`MOOD_SESSION_COOKIE_SECURE=true`。启动服务：

```bash
python main.py
```

默认监听 `127.0.0.1:5000`。数据库表和新增列会在启动时自动创建。

## 启用新账号体系

MOOD_DB_PATH 指向新的 SQLite 文件，原库另存。首位管理员首次登录前将 MOOD_ADMIN_SUB 设为其 Accounts sub。之后通过本站后台管理角色。登录时不会按昵称提升权限。

## Linux 简单部署

项目脚本会创建或复用 Python 3.12 Conda 环境、安装依赖、初始化数据库，并默认安装
和启动 systemd 用户服务：

```bash
cp .env.example .env
nano .env
chmod +x deploy-first-run.sh
./deploy-first-run.sh
```

脚本可幂等重复执行，并支持：

```bash
./deploy-first-run.sh --no-systemd
./deploy-first-run.sh --no-start
MOOD_CONDA_ENV=techx ./deploy-first-run.sh
```

查看服务：

```bash
systemctl --user status techx-shude-mood-barometer.service
journalctl --user -u techx-shude-mood-barometer.service -f
```

如需退出 SSH 后继续运行：

```bash
loginctl enable-linger "$USER"
```

Caddy 示例：

```caddyfile
techx.example.com {
    reverse_proxy 127.0.0.1:5000
}
```

应用只应监听回环地址，由 Caddy 负责公网 HTTPS。

## 备份与恢复

SQLite 默认位于 `data/mood_barometer.sqlite3`。停止服务后复制数据库文件即可得到一致
备份；恢复时停止服务、保存当前文件、替换数据库，再启动并检查日志。不要只复制正在
写入的 SQLite 主文件而忽略 WAL 文件。

## 测试

```bash
python -m pytest -q --basetemp data/.pytest-tmp -p no:cacheprovider
python -m compileall -q main.py techx_auth.py scripts
bash -n deploy-first-run.sh
```

测试覆盖旧入口关闭、OIDC 回调、首次建档、角色/隐私资料保留、Accounts 故障下的
本地会话、签名退出通知和迁移幂等性。测试不会访问真实网站。

## 安全说明

- 会话 Cookie 使用 `HttpOnly + SameSite=Lax`，生产环境同时使用 `Secure`。
- OIDC 客户端密钥只保存在权限受限的 `.env` 中。
- TechX 只接受 Accounts 使用 RS256 签名、受众为本客户端且未重放的退出令牌。
- 本地角色仍由 TechX 管理；不要根据中央账号名称或首次访问顺序授予管理员。
