# 临时邮箱工具包 (email_kit)

从 `grok_reg_clean` 抽出的**独立**模块：生成随机邮箱 + 拉取邮件验证码。  
复制本文件夹到任意项目即可使用，**不依赖**原注册机其它代码。

## 目录结构

```
email_kit/                      ← 复制这一整个文件夹
├── README.md
├── requirements.txt
├── config.example.json         ← 复制为 config.json 后填写
├── mail_credentials.example.txt
├── .env.example
├── demo.py                     ← 快捷入口
└── email_kit/
    ├── __init__.py             ← 对外 API
    ├── mail.py                 ← 核心实现
    ├── demo_cli.py
    └── __main__.py
```

## 安装

```bash
cd email_kit
pip install -r requirements.txt
# 或: uv pip install -r requirements.txt
```

依赖仅需：`curl_cffi`（HTTP，带 TLS 指纹）。Hotmail/Outlook 收信用标准库 `imaplib`，无需额外包。

## 配置

```bash
copy config.example.json config.json
# 按 provider 填写对应字段
```

**域名临时邮箱没有密码。** 创建地址 = 随机用户名 + 你的域名；收信走 Worker/公开 API。

| provider | 必填配置 |
|----------|----------|
| `cloudflare`（推荐） | `cloudflare_api_base` + `defaultDomains`；一般**不需要**任何密码 |
| `cloudmail` | `defaultDomains` + 管理端 `cloudmail_url` / `cloudmail_admin_email` / `cloudmail_password`（这是**后台管理员**登录，不是临时邮箱密码） |
| `duckmail` | 可选 `duckmail_api_key` |
| `yyds` | `yyds_api_key` 或 `yyds_jwt` |
| `hotmail` / `outlookmail` | 才需要真实邮箱凭证文件（与域名临时邮箱无关） |

按你当前 `grok_reg_clean` 的用法，通常这样即可：

```json
{
  "email_provider": "cloudflare",
  "cloudflare_api_base": "https://mail-worker.xxx.workers.dev",
  "defaultDomains": "reg.example.com",
  "proxy": ""
}
```

## 在其它项目中使用

把整个 `email_kit` 文件夹拷到目标项目根目录（或任意位置），然后：

```python
import sys
from pathlib import Path

# 若 email_kit 与业务代码同级：
sys.path.insert(0, str(Path(__file__).resolve().parent / "email_kit"))
# 若直接把包放在 PYTHONPATH / 项目根下，可省略上一行

from email_kit import get_email_and_token, get_oai_code, configure, mark_used, mark_error

# 可选：运行时改配置（也可用 config.json）
configure(
    email_provider="cloudmail",
    cloudmail_url="https://mail.example.com",
    cloudmail_admin_email="admin@example.com",
    cloudmail_password="secret",
    defaultDomains="reg.example.com",
    proxy="http://127.0.0.1:7890",  # 不需要代理就留空
)

email, token = get_email_and_token()
print("邮箱:", email)

# 业务侧向 email 发送验证码后：
code = get_oai_code(
    token,
    email,
    timeout=180,
    log_callback=print,   # 可选
)
print("验证码:", code)

# 可选：记录已用/失败邮箱（Hotmail 别名去重会用到）
mark_used(email)
# mark_error(email, reason="timeout")
```

### 作为包放进项目

也可以把内层 `email_kit/` 目录放到你的项目里（使 `from email_kit import ...` 可直接 import），并把 `config.json` 放在**内层包的上一级目录**（与 `__init__.py` 的父目录同级）。  
本仓库的布局已经是这种约定：`config.json` 与内层包文件夹并列。

## 命令行自测

在外层 `email_kit` 目录下：

```bash
# 连通性自检
python demo.py check

# 只创建随机邮箱
python demo.py create

# 创建后等待验证码（需有真实邮件进来）
python demo.py wait --timeout 180
```

或：

```bash
python -m email_kit check
```

## 对外 API

| 函数 | 说明 |
|------|------|
| `get_email_and_token()` | 返回 `(email, token)` |
| `get_oai_code(token, email, timeout=180, ...)` | 轮询收件并提取验证码；提不出码时默认返回邮件正文 |
| `extract_verification_code(text, subject="")` | 从正文/标题解析验证码 |
| `configure(**kwargs)` | 运行时覆盖配置 |
| `preflight_connectivity_check(log_callback=None)` | 启动前自检 |
| `mark_used` / `mark_error` / `is_email_used` | 邮箱占用台账 |

验证码格式优先匹配 `XXX-XXX`（如 xAI），其次匹配常见 `verification code: 123456` 数字码。

## 注意

- 原 `grok_reg_clean` 项目**未被修改**，本目录为独立副本。
- Python 建议 3.10+；若遇 TLS 异常可试 3.12 / 3.13。
- `proxy` 填本地代理；留空则直连（代理不可达时也会自动回退直连）。
