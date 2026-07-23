#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""独立临时邮箱工具：生成随机邮箱 + 拉取验证码。

支持 provider: cloudmail | cloudflare | duckmail | yyds | hotmail | outlookmail
从 grok_reg_clean 抽出，可直接复制本目录到任意项目使用。
"""

import json
import os
import random
import re
import secrets
import string
import threading
import time

from curl_cffi import requests


_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(_ROOT, "config.json")

DEFAULT_CONFIG = {
    "email_provider": "cloudflare",
    "defaultDomains": "",
    "duckmail_api_key": "",
    "cloudflare_api_base": "",
    "cloudflare_api_key": "",
    "cloudflare_auth_mode": "none",
    "cloudflare_path_domains": "/domains",
    "cloudflare_path_accounts": "/accounts",
    "cloudflare_path_token": "/token",
    "cloudflare_path_messages": "/api/mails",
    "proxy": "",
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
    ),
    "cloudmail_url": "",
    "cloudmail_admin_email": "",
    "cloudmail_password": "",
    "yyds_api_key": "",
    "yyds_jwt": "",
    "hotmail_accounts_file": "mail_credentials.txt",
    "hotmail_alias_mode": "random",
    "hotmail_alias_random_length": 8,
    "hotmail_alias_random_max_attempts": 200,
    "hotmail_max_aliases_per_account": 5,
    "hotmail_poll_interval": 5,
    "hotmail_recent_seconds": 900,
    "hotmail_imap_hosts": "outlook.office365.com,imap-mail.outlook.com",
    "hotmail_imap_last_n": 30,
    "hotmail_require_recipient_match": True,
    "mail_timeout": 150,
    "mail_poll_interval": 0.3,
}

config = DEFAULT_CONFIG.copy()
_cf_domain_index = 0
_cloudmail_public_token = None
_cloudmail_public_token_lock = threading.Lock()

_hotmail_accounts_cache = None
_hotmail_accounts_mtime = None
_hotmail_accounts_lock = threading.Lock()
_hotmail_selection_lock = threading.Lock()
_hotmail_reserved_aliases = set()
_hotmail_token_map = {}
_hotmail_refresh_locks = {}
_hotmail_refresh_locks_lock = threading.Lock()

_EMAILS_USED_FILE = os.path.join(_ROOT, "emails_used.txt")
_EMAILS_ERROR_FILE = os.path.join(_ROOT, "emails_error.txt")
_LOGIN_CREDENTIALS_FILE = os.path.join(_ROOT, "login_credentials.txt")
_email_track_lock = threading.Lock()

DUCKMAIL_API_BASE = "https://api.duckmail.sbs"
YYDS_API_BASE = "https://maliapi.215.im/v1"


class MailCancelled(Exception):
    """用户取消等待验证码。"""


def save_login_credentials(email: str, password: str, log_callback=None):
    """单独保存 邮箱----密码，方便人工登录排查（不含 sso）。"""
    email = (email or "").strip()
    password = (password or "").strip()
    if not email or not password:
        return
    line = f"{email}----{password}\n"
    with _email_track_lock:
        existing = []
        if os.path.exists(_LOGIN_CREDENTIALS_FILE):
            try:
                with open(_LOGIN_CREDENTIALS_FILE, "r", encoding="utf-8") as f:
                    existing = f.readlines()
            except Exception:
                existing = []
        kept = []
        email_lower = email.lower()
        for raw in existing:
            part = raw.strip()
            if not part or part.startswith("#"):
                kept.append(raw if raw.endswith("\n") else raw + "\n")
                continue
            head = part.split("----", 1)[0].strip().lower()
            if head == email_lower:
                continue
            kept.append(raw if raw.endswith("\n") else raw + "\n")
        kept.append(line)
        with open(_LOGIN_CREDENTIALS_FILE, "w", encoding="utf-8") as f:
            if not any(x.strip().startswith("#") for x in kept[:3]):
                f.write("# 格式: 邮箱----密码（注册成功后自动追加，便于人工登录截图）\n")
            f.writelines(kept)
    if log_callback:
        log_callback(f"[*] 登录凭据已保存: {email}----{password}")
        log_callback(f"[*] 凭据文件: {_LOGIN_CREDENTIALS_FILE}")


def mark_used(email: str, password: str = ""):
    """记录成功注册的邮箱，防止重复使用。"""
    with _email_track_lock:
        with open(_EMAILS_USED_FILE, "a", encoding="utf-8") as f:
            f.write(f"{email}----{password}----ok\n")
    try:
        save_login_credentials(email, password)
    except Exception:
        pass
    try:
        _hotmail_release_alias(email)
    except Exception:
        pass


def mark_error(email: str, password: str = "", reason: str = ""):
    """记录失败邮箱及原因，避免重试烂邮箱。"""
    with _email_track_lock:
        with open(_EMAILS_ERROR_FILE, "a", encoding="utf-8") as f:
            f.write(f"{email}----{password}----{reason}\n")
    try:
        _hotmail_release_alias(email)
    except Exception:
        pass


def is_email_used(email: str) -> bool:
    """检查邮箱是否已被使用或标记为失败。"""
    email_lower = email.strip().lower()
    for fpath in (_EMAILS_USED_FILE, _EMAILS_ERROR_FILE):
        if not os.path.exists(fpath):
            continue
        try:
            with open(fpath, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        parts = line.split("----")
                        if parts and parts[0].strip().lower() == email_lower:
                            return True
        except Exception:
            pass
    return False
def load_env():
    """从 .env 文件加载环境变量（零依赖）。
    只在 os.environ 中尚未设置该 KEY 时填入（真实环境变量优先）。
    """
    env_path = os.path.join(_ROOT, ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except Exception:
        pass
def load_config():
    load_env()
    global config
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            # Allow "// comment" keys in config.example.json / config.json templates.
            if isinstance(loaded, dict):
                loaded = {
                    k: v
                    for k, v in loaded.items()
                    if not (isinstance(k, str) and (k.startswith("//") or k.startswith("#")))
                }
            config = {**DEFAULT_CONFIG, **loaded}
        except Exception:
            config = DEFAULT_CONFIG.copy()
    return config


def save_config():
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=4, ensure_ascii=False)
    except Exception as e:
        print(f"保存配置失败: {e}")
def get_proxies():
    proxy = config.get("proxy", "")
    if proxy:
        return {"http": proxy, "https": proxy}
    return {}


def get_duckmail_api_key():
    return config.get("duckmail_api_key", "")


def get_cloudflare_api_base():
    return str(config.get("cloudflare_api_base", "") or "").rstrip("/")


def get_cloudflare_api_key():
    return config.get("cloudflare_api_key", "")


def get_cloudflare_auth_mode():
    return str(config.get("cloudflare_auth_mode", "bearer") or "bearer").lower()


def get_cloudflare_path(key, default_path):
    raw = str(config.get(key, default_path) or default_path).strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw


def cloudflare_build_headers(content_type=False):
    headers = {"Content-Type": "application/json"} if content_type else {}
    key = get_cloudflare_api_key()
    mode = get_cloudflare_auth_mode()
    if key:
        if mode == "x-api-key":
            headers["X-API-Key"] = key
        elif mode != "none":
            headers["Authorization"] = f"Bearer {key}"
    return headers


def cloudflare_apply_auth_params(params=None):
    merged = dict(params or {})
    key = get_cloudflare_api_key()
    mode = get_cloudflare_auth_mode()
    if key and mode == "query-key":
        merged["key"] = key
    return merged


def _pick_list_payload(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("results"), list):
            return data.get("results")
        if isinstance(data.get("hydra:member"), list):
            return data.get("hydra:member")
        if isinstance(data.get("data"), list):
            return data.get("data")
        if isinstance(data.get("messages"), list):
            return data.get("messages")
        if isinstance(data.get("data"), dict):
            nested = data.get("data")
            if isinstance(nested.get("messages"), list):
                return nested.get("messages")
    return []


def cloudflare_create_temp_address(api_base):
    """适配 cloudflare_temp_email v1.8.x: POST /api/new_address -> {address,jwt}"""
    global _cf_domain_index
    url = f"{api_base}/api/new_address"
    payload = {}
    try:
        # 在多个域名之间轮换，降低单域偶发不收件导致的失败率
        domains = [x.strip() for x in re.split(r"[,，\s]+", str(config.get("defaultDomains", "") or "")) if x.strip()]
        if domains:
            payload["domain"] = domains[_cf_domain_index % len(domains)]
            _cf_domain_index += 1
    except Exception:
        pass
    resp = http_post(url, json=payload, headers={"Content-Type": "application/json"}, proxies=get_proxies())
    resp.raise_for_status()
    try:
        data = resp.json()
    except Exception:
        raise Exception(f"Cloudflare /api/new_address 返回非JSON: {resp.text[:300]}")
    address = data.get("address")
    jwt = data.get("jwt")
    if not address or not jwt:
        raise Exception(f"Cloudflare /api/new_address 缺少 address/jwt: {data}")
    return address, jwt
def _build_request_kwargs(**kwargs):
    request_kwargs = dict(kwargs)
    proxies = request_kwargs.pop("proxies", None)
    if proxies is None:
        proxies = get_proxies()
    # 注意：proxies={} 也需要显式传入 curl_cffi，才能真正绕过系统代理/环境变量代理
    # 不能用 `if proxies` 判断，因为空字典 bool 为 False，但语义是「强制直连」
    if proxies is not None:
        request_kwargs["proxies"] = proxies
    request_kwargs.setdefault("timeout", 15)
    return request_kwargs


def _proxy_err_is_local(err: str) -> bool:
    """判断异常是否由本地代理不可达导致，用于触发直连回退。"""
    if "Could not connect to server" in err:
        return True
    proxy = str(config.get("proxy", "") or "").strip()
    # 从 config 动态提取 host:port，避免硬编码 7890
    if proxy:
        try:
            from urllib.parse import urlparse
            u = urlparse(proxy if "://" in proxy else f"http://{proxy}")
            host = u.hostname or ""
            port = u.port or 0
            if host and port and (f"{host} port {port}" in err or f"{host}:{port}" in err):
                return True
        except Exception:
            pass
    # 兜底：兼容旧版默认代理端口
    if "127.0.0.1 port 7890" in err:
        return True
    return False


def http_get(url, **kwargs):
    try:
        return requests.get(url, **_build_request_kwargs(**kwargs))
    except Exception as exc:
        err = str(exc)
        # 代理不可用时自动回退为直连，避免整个流程直接失败
        if _proxy_err_is_local(err):
            retry_kwargs = dict(kwargs)
            retry_kwargs["proxies"] = {}
            return requests.get(url, **_build_request_kwargs(**retry_kwargs))
        raise


def http_post(url, **kwargs):
    try:
        return requests.post(url, **_build_request_kwargs(**kwargs))
    except Exception as exc:
        err = str(exc)
        if _proxy_err_is_local(err):
            retry_kwargs = dict(kwargs)
            retry_kwargs["proxies"] = {}
            return requests.post(url, **_build_request_kwargs(**retry_kwargs))
        raise


def preflight_connectivity_check(log_callback=None):
    """启动前自检：确保邮件服务 / 代理 / 浏览器目标可达，避免跑到创建邮箱才失败。

    返回 (ok: bool, issues: list[str])
    """
    def log(m):
        if log_callback:
            log_callback(m)

    issues = []
    provider = get_email_provider()
    proxies = get_proxies()

    # 1) 代理配置与可用性检查（仅在配置了代理时）
    proxy = (config.get("proxy") or "").strip()
    if proxy:
        log(f"[自检] 检测代理连通性: {proxy}")
        try:
            probe = requests.get(
                "https://api.ipify.org?format=json",
                **_build_request_kwargs(timeout=10, proxies=proxies),
            )
            probe.raise_for_status()
            log("[自检] 代理可用 ✓")
        except Exception as pe:
            err = str(pe)
            if _proxy_err_is_local(err):
                issues.append(f"代理不可达({proxy})：请检查代理软件是否开启 / 端口是否正确")
                log(f"[自检] ✗ 代理不可达: {err[:120]}")
            else:
                # 代理本身可达但出口 IP 探测失败，按警告处理，不阻断
                log(f"[自检] ⚠ 代理出口探测失败(不阻断): {err[:120]}")
    else:
        log("[自检] 未配置代理，将尝试直连")

    # 2) 邮件服务连通性（按 provider 探测对应端点）
    if provider == "cloudflare":
        api_base = get_cloudflare_api_base()
        if not api_base:
            issues.append("Cloudflare 模式未填写 cloudflare_api_base")
            log("[自检] ✗ 缺少 cloudflare_api_base")
        else:
            log(f"[自检] 探测 Cloudflare 端点: {api_base}/api/new_address")
            try:
                resp = requests.post(
                    f"{api_base}/api/new_address",
                    json={},
                    headers={"Content-Type": "application/json"},
                    **_build_request_kwargs(timeout=15, proxies=proxies),
                )
                if resp.status_code == 200 and resp.json().get("address"):
                    log(f"[自检] Cloudflare 创建邮箱成功 ✓ 示例: {resp.json().get('address')}")
                else:
                    issues.append(f"Cloudflare 创建邮箱异常: HTTP {resp.status_code} {resp.text[:120]}")
                    log(f"[自检] ✗ Cloudflare 返回异常: {resp.status_code} {resp.text[:120]}")
            except Exception as ce:
                issues.append(f"Cloudflare 端点不可达: {str(ce)[:160]}")
                log(f"[自检] ✗ Cloudflare 端点不可达: {str(ce)[:160]}")
    elif provider == "cloudmail":
        url = get_cloudmail_url()
        if not url:
            issues.append("CloudMail 模式未填写 cloudmail_url")
            log("[自检] ✗ 缺少 cloudmail_url")
        else:
            log(f"[自检] 探测 CloudMail 端点: {url}/api/public/genToken")
            try:
                resp = requests.post(
                    f"{url}/api/public/genToken",
                    json={"email": get_cloudmail_admin_email(), "password": get_cloudmail_password()},
                    headers={"Content-Type": "application/json"},
                    **_build_request_kwargs(timeout=15, proxies=proxies),
                )
                if resp.status_code == 200:
                    log("[自检] CloudMail 端点可达 ✓")
                else:
                    issues.append(f"CloudMail 返回异常: HTTP {resp.status_code} {resp.text[:120]}")
                    log(f"[自检] ✗ CloudMail 返回异常: HTTP {resp.status_code} {resp.text[:120]}")
            except Exception as cle:
                issues.append(f"CloudMail 端点不可达: {str(cle)[:160]}")
                log(f"[自检] ✗ CloudMail 端点不可达: {str(cle)[:160]}")
    elif provider in ("hotmail", "outlook", "outlookmail", "microsoft"):
        path = get_hotmail_accounts_file()
        if not os.path.exists(path):
            issues.append(f"Hotmail/Outlook 账号文件不存在: {path}")
            log(f"[自检] ✗ 账号文件不存在: {path}")
        else:
            log(f"[自检] Hotmail 账号文件存在 ✓: {path}")
    elif provider == "yyds":
        log("[自检] yyds 模式跳过连通性自检")
    else:
        # duckmail 默认模式
        api_key = get_duckmail_api_key()
        log(f"[自检] 探测 DuckMail 域名列表: {DUCKMAIL_API_BASE}/domains")
        try:
            resp = requests.get(
                f"{DUCKMAIL_API_BASE}/domains",
                headers={"X-API-Key": api_key} if api_key else {},
                **_build_request_kwargs(timeout=15, proxies=proxies),
            )
            if resp.status_code == 200:
                log("[自检] DuckMail 端点可达 ✓")
            else:
                issues.append(f"DuckMail 返回异常: HTTP {resp.status_code}")
                log(f"[自检] ✗ DuckMail 返回异常: HTTP {resp.status_code}")
        except Exception as de:
            issues.append(f"DuckMail 端点不可达: {str(de)[:160]}")
            log(f"[自检] ✗ DuckMail 端点不可达: {str(de)[:160]}")

    ok = len(issues) == 0
    if ok:
        log("[自检] 全部通过，可以开始注册 ✓")
    else:
        log("[自检] 发现问题，建议先修复再开始：")
        for it in issues:
            log(f"  - {it}")
    return ok, issues
def raise_if_cancelled(cancel_callback=None):
    if cancel_callback and cancel_callback():
        raise MailCancelled("用户取消")


def sleep_with_cancel(seconds, cancel_callback=None):
    deadline = time.time() + max(seconds, 0)
    while True:
        raise_if_cancelled(cancel_callback)
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))
def get_domains(api_key=None):
    headers = {}
    key = api_key or get_duckmail_api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    resp = http_get(f"{DUCKMAIL_API_BASE}/domains", headers=headers)
    resp.raise_for_status()
    return resp.json().get("hydra:member", [])


def create_account(address, password, api_key=None, expires_in=0):
    headers = {"Content-Type": "application/json"}
    key = api_key or get_duckmail_api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = {"address": address, "password": password, "expiresIn": expires_in}
    resp = http_post(f"{DUCKMAIL_API_BASE}/accounts", json=data, headers=headers)
    resp.raise_for_status()
    return resp.json()


def get_token(address, password):
    data = {"address": address, "password": password}
    resp = http_post(f"{DUCKMAIL_API_BASE}/token", json=data)
    resp.raise_for_status()
    return resp.json().get("token")


def get_messages(token):
    headers = {"Authorization": f"Bearer {token}"}
    resp = http_get(f"{DUCKMAIL_API_BASE}/messages", headers=headers)
    resp.raise_for_status()
    return resp.json().get("hydra:member", [])


def get_message_detail(token, message_id):
    headers = {"Authorization": f"Bearer {token}"}
    resp = http_get(f"{DUCKMAIL_API_BASE}/messages/{message_id}", headers=headers)
    resp.raise_for_status()
    return resp.json()


def cloudflare_get_domains(api_base, api_key=None):
    headers = cloudflare_build_headers(content_type=False)
    if api_key and "Authorization" in headers:
        headers["Authorization"] = f"Bearer {api_key}"
    if api_key and "X-API-Key" in headers:
        headers["X-API-Key"] = api_key
    path = get_cloudflare_path("cloudflare_path_domains", "/domains")
    params = cloudflare_apply_auth_params()
    resp = http_get(f"{api_base}{path}", headers=headers, params=params, proxies=get_proxies())
    resp.raise_for_status()
    return _pick_list_payload(resp.json())


def cloudflare_create_account(api_base, address, password, api_key=None, expires_in=0):
    headers = cloudflare_build_headers(content_type=True)
    if api_key and "Authorization" in headers:
        headers["Authorization"] = f"Bearer {api_key}"
    if api_key and "X-API-Key" in headers:
        headers["X-API-Key"] = api_key
    payload = {"address": address, "password": password, "expiresIn": expires_in}
    path = get_cloudflare_path("cloudflare_path_accounts", "/accounts")
    params = cloudflare_apply_auth_params()
    resp = http_post(f"{api_base}{path}", json=payload, headers=headers, params=params, proxies=get_proxies())
    resp.raise_for_status()
    return resp.json()


def cloudflare_get_token(api_base, address, password, api_key=None):
    headers = cloudflare_build_headers(content_type=True)
    if api_key and "Authorization" in headers:
        headers["Authorization"] = f"Bearer {api_key}"
    if api_key and "X-API-Key" in headers:
        headers["X-API-Key"] = api_key
    path = get_cloudflare_path("cloudflare_path_token", "/token")
    resp = http_post(
        f"{api_base}{path}",
        json={"address": address, "password": password},
        headers=headers,
        params=cloudflare_apply_auth_params(),
        proxies=get_proxies(),
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict):
        if data.get("token"):
            return data.get("token")
        if isinstance(data.get("data"), dict) and data["data"].get("token"):
            return data["data"].get("token")
    return None


def cloudflare_get_messages(api_base, token):
    headers = {"Authorization": f"Bearer {token}"}
    path = get_cloudflare_path("cloudflare_path_messages", "/api/mails")
    params = {"limit": 20, "offset": 0}
    params = cloudflare_apply_auth_params(params)
    resp = http_get(f"{api_base}{path}", headers=headers, params=params, proxies=get_proxies())
    resp.raise_for_status()
    try:
        data = resp.json()
    except Exception:
        raise Exception(f"Cloudflare messages 返回非JSON: {resp.text[:300]}")
    return _pick_list_payload(data)


def cloudflare_get_message_detail(api_base, token, message_id):
    headers = {"Authorization": f"Bearer {token}"}
    candidates = [
        f"{api_base}/api/mail/{message_id}",
        f"{api_base}{get_cloudflare_path('cloudflare_path_messages', '/api/mails')}/{message_id}",
    ]
    last_err = None
    for url in candidates:
        try:
            resp = http_get(
                url,
                headers=headers,
                params=cloudflare_apply_auth_params(),
                proxies=get_proxies(),
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                return data["data"]
            return data
        except Exception as exc:
            last_err = exc
            continue
    raise Exception(f"Cloudflare 获取邮件详情失败: {last_err}")


def get_yyds_api_key():
    return config.get("yyds_api_key", "")


def get_yyds_jwt():
    return config.get("yyds_jwt", "")


def yyds_get_domains(api_key=None, jwt=None):
    key = api_key or get_yyds_api_key()
    token = jwt or get_yyds_jwt()
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif key:
        headers["X-API-Key"] = key
    resp = http_get(f"{YYDS_API_BASE}/domains", headers=headers)
    resp.raise_for_status()
    data = resp.json()
    return data.get("data", []) if data.get("success") else []


def yyds_create_account(address=None, domain=None, api_key=None, jwt=None):
    key = api_key or get_yyds_api_key()
    token = jwt or get_yyds_jwt()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif key:
        headers["X-API-Key"] = key
    payload = {}
    if address:
        payload["address"] = address
    if domain:
        payload["domain"] = domain
    elif key or token:
        payload["autoDomainStrategy"] = "prefer_owned"
    resp = http_post(f"{YYDS_API_BASE}/accounts", json=payload, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    if data.get("success"):
        return data.get("data", {})
    raise Exception(f"YYDS 创建邮箱失败: {data}")


def yyds_get_token(address, api_key=None, jwt=None):
    key = api_key or get_yyds_api_key()
    token = jwt or get_yyds_jwt()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif key:
        headers["X-API-Key"] = key
    resp = http_post(
        f"{YYDS_API_BASE}/token", json={"address": address}, headers=headers
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("success"):
        return data.get("data", {}).get("token")
    raise Exception(f"YYDS 获取token失败: {data}")


def yyds_get_messages(address, token=None, api_key=None, jwt=None):
    key = api_key or get_yyds_api_key()
    temp_token = token or jwt or get_yyds_jwt()
    headers = {}
    if temp_token:
        headers["Authorization"] = f"Bearer {temp_token}"
    elif key:
        headers["X-API-Key"] = key
    resp = http_get(
        f"{YYDS_API_BASE}/messages",
        params={"address": address},
        headers=headers,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("success"):
        return data.get("data", {}).get("messages", [])
    return []


def yyds_get_message_detail(message_id, token=None, api_key=None, jwt=None):
    key = api_key or get_yyds_api_key()
    temp_token = token or jwt or get_yyds_jwt()
    headers = {}
    if temp_token:
        headers["Authorization"] = f"Bearer {temp_token}"
    elif key:
        headers["X-API-Key"] = key
    resp = http_get(f"{YYDS_API_BASE}/messages/{message_id}", headers=headers)
    resp.raise_for_status()
    data = resp.json()
    if data.get("success"):
        return data.get("data", {})
    raise Exception(f"YYDS 获取邮件详情失败: {data}")


def yyds_generate_username(length=10):
    chars = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(chars) for _ in range(length))


def yyds_pick_domain(api_key=None, jwt=None):
    domains = yyds_get_domains(api_key=api_key, jwt=jwt)
    if not domains:
        raise Exception("YYDS 没有返回任何可用域名")
    private = [d for d in domains if d.get("isVerified") and not d.get("isPublic")]
    if private:
        return private[0]["domain"]
    public = [d for d in domains if d.get("isVerified") and d.get("isPublic")]
    if public:
        return public[0]["domain"]
    verified = [d for d in domains if d.get("isVerified")]
    if verified:
        return verified[0]["domain"]
    raise Exception("YYDS 无已验证域名可用")


def yyds_get_email_and_token(api_key=None, jwt=None):
    key = api_key or get_yyds_api_key()
    token = jwt or get_yyds_jwt()
    if not token and not key:
        raise Exception("YYDS API Key 或 JWT 未配置")
    domain = yyds_pick_domain(api_key=key, jwt=token)
    username = yyds_generate_username(10)
    result = yyds_create_account(
        address=username, domain=domain, api_key=key, jwt=token
    )
    address = result.get("address") or f"{username}@{domain}"
    temp_token = result.get("token")
    if not temp_token:
        temp_token = yyds_get_token(address, api_key=key, jwt=token)
    if not temp_token:
        raise Exception("获取 YYDS token 失败")
    print(f"[*] 已创建 YYDS 邮箱: {address}")
    return address, temp_token


def yyds_get_oai_code(
    token,
    address,
    timeout=180,
    poll_interval=3,
    log_callback=None,
    jwt=None,
    cancel_callback=None,
    return_body_if_no_code=True,
):
    deadline = time.time() + timeout
    seen_ids = set()
    last_body = None
    while time.time() < deadline:
        raise_if_cancelled(cancel_callback)
        try:
            messages = yyds_get_messages(address, token=token, jwt=jwt)
        except Exception as exc:
            if log_callback:
                log_callback(f"[Debug] YYDS 拉取邮件列表失败: {exc}")
            sleep_with_cancel(poll_interval, cancel_callback)
            continue
        for msg in messages:
            msg_id = msg.get("id")
            if not msg_id or msg_id in seen_ids:
                continue
            seen_ids.add(msg_id)
            to_addrs = [t.get("address", "").lower() for t in (msg.get("to") or [])]
            if address.lower() not in to_addrs:
                continue
            try:
                detail = yyds_get_message_detail(msg_id, token=token, jwt=jwt)
            except Exception as exc:
                if log_callback:
                    log_callback(f"[Debug] YYDS 获取邮件详情失败: {exc}")
                continue
            parts = []
            text_body = detail.get("text") or ""
            if text_body:
                parts.append(text_body)
            html_list = detail.get("html") or []
            for h in html_list:
                parts.append(re.sub(r"<[^>]+>", " ", h))
            combined = "\n".join(parts)
            subject = detail.get("subject", "")
            if log_callback:
                log_callback(f"[Debug] YYDS 收到邮件: {subject}")
            if combined.strip():
                last_body = combined
            code = extract_verification_code(combined, subject)
            if code:
                if log_callback:
                    log_callback(f"[*] YYDS 从邮件中提取到验证码: {code}")
                return code
            if return_body_if_no_code and combined.strip():
                if log_callback:
                    log_callback("[*] YYDS 未能提取验证码，返回邮件正文")
                return combined
        sleep_with_cancel(poll_interval, cancel_callback)
    return _fallback_body_or_raise(
        last_body, timeout, "YYDS", return_body_if_no_code, log_callback
    )


def generate_username(length=10):
    chars = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(chars) for _ in range(length))


def pick_domain(api_key=None):
    domains = get_domains(api_key=api_key)
    if not domains:
        raise Exception("DuckMail 没有返回任何可用域名")
    private = [d for d in domains if d.get("ownerId")]
    verified_private = [d for d in private if d.get("isVerified")]
    if verified_private:
        return verified_private[0]["domain"]
    public = [d for d in domains if d.get("isVerified")]
    if public:
        return public[0]["domain"]
    raise Exception("DuckMail 无已验证域名可用")


# ──────────────────────── CloudMail (maillab/cloud-mail) ────────────────────────
# API 前缀: /api/（所有接口均挂载在 /api/ 下）
# 认证格式: Authorization: <token>（不带 Bearer 前缀）
# 公开 token 通过 /api/public/genToken 获取（需管理员账号）

def get_cloudmail_url():
    return str(os.environ.get("CLOUDMAIL_URL") or config.get("cloudmail_url", "") or "").rstrip("/")


def get_cloudmail_password():
    return os.environ.get("CLOUDMAIL_PASSWORD") or config.get("cloudmail_password", "")


def get_cloudmail_admin_email():
    return str(os.environ.get("CLOUDMAIL_ADMIN_EMAIL") or config.get("cloudmail_admin_email", "") or "").strip()


def cloudmail_login(url, email, password):
    """POST /api/login -> JWT string"""
    resp = http_post(
        f"{url}/api/login",
        json={"email": email, "password": password},
        headers={"Content-Type": "application/json"},
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code") == 200:
        token_data = data.get("data", {})
        if isinstance(token_data, dict):
            jwt = token_data.get("token")
            if jwt:
                return jwt
    raise Exception(f"CloudMail 登录失败: {str(data)[:200]}")


def cloudmail_register(url, email, password, turnstile_token=""):
    """POST /api/register -> 注册用户+账号"""
    payload = {"email": email, "password": password}
    if turnstile_token:
        payload["token"] = turnstile_token
    resp = http_post(
        f"{url}/api/register",
        json=payload,
        headers={"Content-Type": "application/json"},
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code") != 200:
        raise Exception(f"CloudMail 注册失败: {data.get('message', str(data))}")
    return data


def cloudmail_gen_public_token(url, admin_email, admin_password):
    """POST /api/public/genToken -> 公开 API token (UUID)"""
    resp = http_post(
        f"{url}/api/public/genToken",
        json={"email": admin_email, "password": admin_password},
        headers={"Content-Type": "application/json"},
        proxies=get_proxies(),
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code") == 200:
        token_data = data.get("data", {})
        if isinstance(token_data, dict):
            return token_data.get("token")
    raise Exception(f"CloudMail 获取公开 token 失败: {str(data)[:200]}")


def cloudmail_public_email_list(url, public_token, to_email="", size=20):
    """POST /api/public/emailList -> 公开邮件查询（需公开 token，Authorization: <token>）"""
    payload = {"size": size}
    if to_email:
        payload["toEmail"] = to_email
    resp = http_post(
        f"{url}/api/public/emailList",
        json=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": public_token,
        },
        proxies=get_proxies(),
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict):
        if data.get("code") == 200:
            return data.get("data", [])
        raise Exception(f"CloudMail 邮件查询失败: {data.get('message', str(data))}")
    return []


def _cloudmail_get_shared_token(force_refresh=False):
    """获取或刷新共享的公开 token（线程安全单例）"""
    global _cloudmail_public_token
    with _cloudmail_public_token_lock:
        if _cloudmail_public_token and not force_refresh:
            return _cloudmail_public_token
        url = get_cloudmail_url()
        admin_email = get_cloudmail_admin_email()
        admin_password = get_cloudmail_password()
        if not url or not admin_email or not admin_password:
            raise Exception("CloudMail 配置不完整")
        token = cloudmail_gen_public_token(url, admin_email, admin_password)
        if not token:
            raise Exception("CloudMail 公开 token 为空")
        _cloudmail_public_token = token
        return token


def cloudmail_get_oai_code(
    dev_token,
    email,
    timeout=300,
    poll_interval=None,
    log_callback=None,
    cancel_callback=None,
    resend_callback=None,
    return_body_if_no_code=True,
):
    # 使用配置的 mail_poll_interval，默认 0.3s
    if poll_interval is None:
        poll_interval = max(0.1, float(config.get("mail_poll_interval", 0.3) or 0.3))
    url = get_cloudmail_url()
    if not url:
        raise Exception("CloudMail URL 未配置")
    # 获取共享公开 token（所有线程共用同一个，避免并发覆盖）
    try:
        public_token = _cloudmail_get_shared_token()
    except Exception as exc:
        raise Exception(f"CloudMail 获取公开 token 失败: {exc}")
    if log_callback:
        log_callback("[Debug] CloudMail 公开 token 获取成功")
    deadline = time.time() + timeout
    seen_attempts = {}
    last_body = None
    next_resend_at = time.time() + 60
    while time.time() < deadline:
        raise_if_cancelled(cancel_callback)
        if resend_callback and time.time() >= next_resend_at:
            try:
                resend_callback()
                if log_callback:
                    log_callback("[*] 已触发重新发送验证码")
            except Exception as exc:
                if log_callback:
                    log_callback(f"[Debug] 触发重发验证码失败: {exc}")
            next_resend_at = time.time() + 60
        # 统一使用 poll_interval（0.3s 短轮询，无需前加速）
        current_interval = poll_interval
        # 用完整邮箱地址查询（公开 API 的 toEmail 需要完整地址）
        try:
            messages = cloudmail_public_email_list(url, public_token, to_email=email, size=20)
        except Exception as exc:
            err_msg = str(exc)
            if log_callback:
                log_callback(f"[Debug] CloudMail 邮件查询失败: {err_msg}")
            # token 失效时，刷新共享 token（加锁，多线程只刷新一次）
            if "token" in err_msg.lower() or "401" in err_msg:
                try:
                    public_token = _cloudmail_get_shared_token(force_refresh=True)
                    if log_callback:
                        log_callback("[Debug] CloudMail 公开 token 已刷新")
                except Exception:
                    pass
            sleep_with_cancel(current_interval, cancel_callback)
            continue
        if log_callback:
            log_callback(f"[Debug] CloudMail 本轮邮件数量: {len(messages)}")
        for msg in messages:
            msg_id = msg.get("emailId") or msg.get("id") or msg.get("messageId")
            if not msg_id:
                continue
            attempt = int(seen_attempts.get(msg_id, 0))
            if attempt >= 5:
                continue
            seen_attempts[msg_id] = attempt + 1
            # 提取邮件内容（公开接口返回 content 字段，为完整 HTML）
            parts = []
            for field in ("content", "text", "textContent", "text_content", "body", "snippet", "intro"):
                value = msg.get(field)
                if isinstance(value, str) and value.strip():
                    parts.append(value)
            html_val = msg.get("html") or msg.get("htmlContent") or msg.get("html_content")
            if isinstance(html_val, str):
                parts.append(re.sub(r"<[^>]+>", " ", html_val))
            elif isinstance(html_val, list):
                for h in html_val:
                    if isinstance(h, str):
                        parts.append(re.sub(r"<[^>]+>", " ", h))
            subject = str(msg.get("subject", "") or "")
            combined = "\n".join(parts)
            if log_callback:
                log_callback(f"[Debug] CloudMail 收到邮件: {subject}")
            if combined.strip():
                last_body = combined
            code = extract_verification_code(combined, subject)
            if code:
                if log_callback:
                    log_callback(f"[*] CloudMail 从邮件中提取到验证码: {code}")
                return code
            elif log_callback:
                log_callback(f"[Debug] 邮件已解析但未提取到验证码 id={msg_id} attempt={seen_attempts[msg_id]}")
            if (
                return_body_if_no_code
                and seen_attempts[msg_id] >= 5
                and combined.strip()
            ):
                if log_callback:
                    log_callback("[*] CloudMail 未能提取验证码，返回邮件正文")
                return combined
        sleep_with_cancel(current_interval, cancel_callback)
    return _fallback_body_or_raise(
        last_body, timeout, "CloudMail", return_body_if_no_code, log_callback
    )
# ──────────────────────── Hotmail / Outlook OAuth2 IMAP ────────────────────────
# 导入格式兼容 grok-register：邮箱----密码----ClientID----Token
# 其中 Token 为 Microsoft OAuth2 refresh_token，验证码通过 outlook.office365.com XOAUTH2 IMAP 拉取。

HOTMAIL_TOKEN_ENDPOINTS = [
    # IMAP XOAUTH2 needs an Outlook resource token. Graph Mail.Read tokens can
    # refresh successfully but then fail at IMAP with "authenticated but not connected".
    (
        "https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
        {"scope": "offline_access https://outlook.office.com/IMAP.AccessAsUser.All"},
    ),
    (
        "https://login.live.com/oauth20_token.srf",
        {"scope": "offline_access https://outlook.office.com/IMAP.AccessAsUser.All"},
    ),
    # Fallbacks for existing refresh tokens that were issued with legacy/default scopes.
    ("https://login.live.com/oauth20_token.srf", {}),
    (
        "https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
        {
            "scope": (
                "offline_access https://graph.microsoft.com/Mail.Read "
                "https://graph.microsoft.com/User.Read"
            )
        },
    ),
]


def _config_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "y", "on"):
            return True
        if v in ("0", "false", "no", "n", "off"):
            return False
    return default


def _resolve_project_path(path_value, default_name="mail_credentials.txt"):
    raw = str(path_value or default_name).strip()
    if not raw:
        raw = default_name
    if os.path.isabs(raw):
        return raw
    return os.path.join(_ROOT, raw)


def get_hotmail_accounts_file():
    return _resolve_project_path(config.get("hotmail_accounts_file", "mail_credentials.txt"))


def _hotmail_release_alias(email):
    if not email:
        return
    with _hotmail_selection_lock:
        _hotmail_reserved_aliases.discard(email.strip().lower())


def _hotmail_split_credential_line(line):
    parts = line.rstrip("\n").split("----", 3)
    if len(parts) < 4:
        return None
    email_addr = parts[0].strip()
    password = parts[1].strip()
    client_id = parts[2].strip()
    refresh_token = parts[3].strip()
    if not email_addr or "@" not in email_addr or not client_id or not refresh_token:
        return None
    return {
        "email": email_addr,
        "password": password,
        "client_id": client_id,
        "refresh_token": refresh_token,
    }


def _hotmail_load_accounts(force=False):
    global _hotmail_accounts_cache, _hotmail_accounts_mtime
    path = get_hotmail_accounts_file()
    if not os.path.exists(path):
        raise Exception(f"Hotmail/Outlook 账号文件不存在: {path}")
    mtime = os.path.getmtime(path)
    with _hotmail_accounts_lock:
        if (
            not force
            and _hotmail_accounts_cache is not None
            and _hotmail_accounts_mtime == mtime
        ):
            return _hotmail_accounts_cache
        accounts = []
        seen_emails = set()
        with open(path, "r", encoding="utf-8-sig") as f:
            for line_no, raw in enumerate(f, 1):
                line = raw.strip()
                if not line or line.startswith("#") or line.startswith("//"):
                    continue
                item = _hotmail_split_credential_line(raw)
                if not item:
                    print(f"[Hotmail] 跳过无效账号行 {line_no}: {line[:80]}")
                    continue
                email_key = item["email"].strip().lower()
                if email_key in seen_emails:
                    print(f"[Hotmail] 跳过重复主邮箱行 {line_no}: {item['email']}")
                    continue
                seen_emails.add(email_key)
                item["line_no"] = line_no
                accounts.append(item)
        if not accounts:
            raise Exception(f"Hotmail/Outlook 账号文件无有效记录: {path}")
        _hotmail_accounts_cache = accounts
        _hotmail_accounts_mtime = mtime
        return _hotmail_accounts_cache


def _hotmail_split_email_addr(email_addr):
    raw = str(email_addr or "").strip().lower()
    if "@" not in raw:
        return "", ""
    local, domain = raw.rsplit("@", 1)
    return local, domain


def _hotmail_is_alias_of_main(email_addr, main_email):
    local, domain = _hotmail_split_email_addr(email_addr)
    main_local, main_domain = _hotmail_split_email_addr(main_email)
    if not local or not main_local or domain != main_domain:
        return False
    return local == main_local or local.startswith(main_local + "+")


def _hotmail_iter_tracked_emails():
    """Yield emails already persisted in success/error ledgers."""
    for fpath in (_EMAILS_USED_FILE, _EMAILS_ERROR_FILE):
        if not os.path.exists(fpath):
            continue
        try:
            with open(fpath, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    email_addr = line.split("----", 1)[0].strip()
                    if email_addr:
                        yield email_addr
        except Exception:
            continue


def _hotmail_count_consumed_for_main(main_email):
    """Count used/failed/reserved aliases belonging to one Hotmail main mailbox."""
    consumed = set()
    for email_addr in _hotmail_iter_tracked_emails():
        if _hotmail_is_alias_of_main(email_addr, main_email):
            consumed.add(email_addr.strip().lower())
    for email_addr in _hotmail_reserved_aliases:
        if _hotmail_is_alias_of_main(email_addr, main_email):
            consumed.add(email_addr.strip().lower())
    return len(consumed)


def _hotmail_alias_available(alias_email):
    alias_key = alias_email.strip().lower()
    return alias_key and alias_key not in _hotmail_reserved_aliases and not is_email_used(alias_email)


def _hotmail_random_suffix(main_local):
    try:
        configured_len = int(config.get("hotmail_alias_random_length", 8) or 8)
    except Exception:
        configured_len = 8
    # Outlook local-part max is 64 chars; keep suffix valid even for long usernames.
    max_len = max(1, 64 - len(str(main_local or "")) - 1)
    length = max(1, min(configured_len, max_len))
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _hotmail_make_alias(main_email, alias_index, *, randomize=False):
    if alias_index <= 0:
        return main_email
    local, domain = main_email.split("@", 1)
    if randomize:
        return f"{local}+{_hotmail_random_suffix(local)}@{domain}"
    return f"{local}+{alias_index}@{domain}"


def hotmail_get_email_and_token():
    accounts = _hotmail_load_accounts()
    try:
        max_aliases = int(config.get("hotmail_max_aliases_per_account", 5) or 5)
    except Exception:
        max_aliases = 5
    max_aliases = max(1, max_aliases)
    alias_mode = str(config.get("hotmail_alias_mode", "random") or "random").strip().lower()
    random_mode = alias_mode in ("random", "rand", "随机")
    try:
        random_max_attempts = int(config.get("hotmail_alias_random_max_attempts", 200) or 200)
    except Exception:
        random_max_attempts = 200
    random_max_attempts = max(10, random_max_attempts)

    with _hotmail_selection_lock:
        for acc in accounts:
            main_email = acc["email"].strip()
            if "@" not in main_email:
                continue
            if _hotmail_count_consumed_for_main(main_email) >= max_aliases:
                continue

            candidate = None
            # 原邮箱仍优先尝试一次；之后 random 模式使用随机 plus alias。
            if _hotmail_alias_available(main_email):
                candidate = main_email
            elif random_mode:
                for _ in range(random_max_attempts):
                    if _hotmail_count_consumed_for_main(main_email) >= max_aliases:
                        break
                    alias_email = _hotmail_make_alias(main_email, 1, randomize=True)
                    if _hotmail_alias_available(alias_email):
                        candidate = alias_email
                        break
            else:
                for alias_index in range(1, max_aliases):
                    alias_email = _hotmail_make_alias(main_email, alias_index)
                    if _hotmail_alias_available(alias_email):
                        candidate = alias_email
                        break

            if not candidate:
                continue

            alias_key = candidate.lower()
            _hotmail_reserved_aliases.add(alias_key)
            token_key = "hotmail:" + secrets.token_urlsafe(18)
            _hotmail_token_map[token_key] = {
                "account": acc,
                "email": candidate,
                "created_at": time.time(),
            }
            return candidate, token_key
    raise Exception(
        "Hotmail/Outlook 可用别名已耗尽：请增加 hotmail_max_aliases_per_account、"
        "补充 mail_credentials.txt，或清理 emails_used.txt / emails_error.txt"
    )


def _hotmail_get_refresh_lock(email_addr):
    key = email_addr.strip().lower()
    with _hotmail_refresh_locks_lock:
        lock = _hotmail_refresh_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _hotmail_refresh_locks[key] = lock
        return lock


def _hotmail_update_refresh_token_file(email_addr, new_refresh_token, log_callback=None):
    path = get_hotmail_accounts_file()
    if not new_refresh_token or not os.path.exists(path):
        return
    with _hotmail_accounts_lock:
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                lines = f.readlines()
            changed = False
            out_lines = []
            for raw in lines:
                item = _hotmail_split_credential_line(raw)
                if item and item["email"].lower() == email_addr.lower():
                    newline = (
                        f"{item['email']}----{item['password']}----"
                        f"{item['client_id']}----{new_refresh_token}\n"
                    )
                    out_lines.append(newline)
                    changed = True
                else:
                    out_lines.append(raw)
            if changed:
                with open(path, "w", encoding="utf-8") as f:
                    f.writelines(out_lines)
                global _hotmail_accounts_mtime
                _hotmail_accounts_mtime = os.path.getmtime(path)
                if log_callback:
                    log_callback(f"[*] Hotmail refresh_token 已回写: {email_addr}")
        except Exception as exc:
            if log_callback:
                log_callback(f"[Debug] Hotmail refresh_token 回写失败: {exc}")


def hotmail_refresh_access_token(account, log_callback=None):
    email_addr = account["email"]
    lock = _hotmail_get_refresh_lock(email_addr)
    with lock:
        refresh_token = account.get("refresh_token", "")
        last_error = None
        for url, extra in HOTMAIL_TOKEN_ENDPOINTS:
            try:
                data = {
                    "client_id": account["client_id"],
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                    **extra,
                }
                resp = http_post(url, data=data, timeout=30)
                try:
                    token_data = resp.json()
                except Exception:
                    token_data = {}
                access_token = token_data.get("access_token")
                if access_token:
                    new_refresh = token_data.get("refresh_token") or refresh_token
                    if new_refresh and new_refresh != refresh_token:
                        account["refresh_token"] = new_refresh
                        _hotmail_update_refresh_token_file(
                            email_addr, new_refresh, log_callback=log_callback
                        )
                    if log_callback:
                        log_callback(f"[*] Hotmail OAuth2 access_token 刷新成功: {email_addr}")
                    return access_token
                last_error = token_data.get("error_description") or token_data.get("error") or resp.text[:200]
            except Exception as exc:
                last_error = exc
                continue
        raise Exception(f"Hotmail OAuth2 refresh 失败: {last_error}")


def _hotmail_decode_header(value):
    if not value:
        return ""
    try:
        from email.header import decode_header, make_header

        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _hotmail_message_body(msg):
    import html as html_lib
    import re as re_lib

    def decode_part(part):
        payload = part.get_payload(decode=True)
        if payload is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="ignore")

    if msg.is_multipart():
        text_body = ""
        html_body = ""
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/plain" and not text_body:
                text_body = decode_part(part)
            elif content_type == "text/html" and not html_body:
                html_body = decode_part(part)
        if text_body:
            return text_body
        return re_lib.sub(r"\s+", " ", re_lib.sub(r"<[^>]+>", " ", html_lib.unescape(html_body))).strip()
    return decode_part(msg)


def _hotmail_get_imap_hosts():
    raw = config.get("hotmail_imap_hosts", "outlook.office365.com,imap-mail.outlook.com")
    if isinstance(raw, (list, tuple)):
        hosts = [str(x).strip() for x in raw if str(x).strip()]
    else:
        hosts = [x.strip() for x in re.split(r"[,，\s]+", str(raw or "")) if x.strip()]
    out = []
    for host in hosts or ["outlook.office365.com", "imap-mail.outlook.com"]:
        if host not in out:
            out.append(host)
    return out


def _hotmail_imap_get_code(mailbox_email, target_email, access_token, log_callback=None, host=None):
    """返回 (code, body)。code 为验证码或 None；body 为匹配到的最近一封相关邮件正文。"""
    import email as email_lib
    import imaplib
    from datetime import timezone
    from email.utils import parsedate_to_datetime

    try:
        recent_seconds = int(config.get("hotmail_recent_seconds", 900) or 900)
    except Exception:
        recent_seconds = 900
    try:
        last_n = int(config.get("hotmail_imap_last_n", 30) or 30)
    except Exception:
        last_n = 30
    require_recipient = _config_bool(
        config.get("hotmail_require_recipient_match", True), default=True
    )
    filter_after_ts = int((time.time() - max(60, recent_seconds)) * 1000)
    target_lower = (target_email or "").strip().lower()
    keywords = ["x.ai", "xai", "grok", "verification", "code", "confirm", "验证码", "确认"]

    host = host or "outlook.office365.com"
    if log_callback:
        log_callback(f"[Debug] Hotmail/Outlook IMAP 连接: host={host} user={mailbox_email}")
    imap = imaplib.IMAP4_SSL(host, 993, timeout=45)
    auth_string = f"user={mailbox_email}\x01auth=Bearer {access_token}\x01\x01"
    imap.authenticate("XOAUTH2", lambda _: auth_string.encode())
    last_body = None
    try:
        imap.select("INBOX")
        status, data = imap.search(None, "ALL")
        if status != "OK" or not data or not data[0]:
            return None, None
        msg_ids = data[0].split()[-max(1, last_n):]
        for mid in reversed(msg_ids):
            _, msg_data = imap.fetch(mid, "(RFC822)")
            if not msg_data or not msg_data[0] or not isinstance(msg_data[0][1], bytes):
                continue
            msg = email_lib.message_from_bytes(msg_data[0][1])

            date_str = msg.get("Date")
            if date_str:
                try:
                    dt = parsedate_to_datetime(date_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if int(dt.timestamp() * 1000) < filter_after_ts:
                        continue
                except Exception:
                    pass

            subject = _hotmail_decode_header(msg.get("Subject", ""))
            sender = _hotmail_decode_header(msg.get("From", ""))
            recipient_blob = " ".join(
                _hotmail_decode_header(msg.get(h, ""))
                for h in (
                    "To",
                    "Cc",
                    "Delivered-To",
                    "X-Original-To",
                    "Original-Recipient",
                    "Envelope-To",
                )
            ).lower()
            recipient_matched = not target_lower or target_lower in recipient_blob
            if require_recipient and not recipient_matched:
                continue

            body = _hotmail_message_body(msg)
            combined = f"{subject}\n{sender}\n{recipient_blob}\n{body}"
            combined_lower = combined.lower()
            if not any(kw in combined_lower for kw in keywords):
                continue
            if combined.strip():
                last_body = combined
            code = extract_verification_code(combined, subject)
            if code:
                if log_callback:
                    log_callback(f"[*] Hotmail/Outlook 从邮件中提取到验证码: {code}")
                return code, combined
        return None, last_body
    finally:
        try:
            imap.close()
        except Exception:
            pass
        try:
            imap.logout()
        except Exception:
            pass


def hotmail_get_oai_code(
    dev_token,
    email,
    timeout=180,
    poll_interval=3,
    log_callback=None,
    cancel_callback=None,
    resend_callback=None,
    return_body_if_no_code=True,
):
    token_info = _hotmail_token_map.get(dev_token)
    if not token_info:
        raise Exception("Hotmail/Outlook dev_token 无效或已过期")
    account = token_info["account"]
    mailbox_email = account["email"]
    try:
        configured_interval = float(config.get("hotmail_poll_interval", 5) or 5)
    except Exception:
        configured_interval = 5.0
    current_interval = max(1.0, configured_interval or float(poll_interval or 3))
    deadline = time.time() + timeout
    access_token = None
    last_body = None
    next_resend_at = time.time() + 60

    while time.time() < deadline:
        raise_if_cancelled(cancel_callback)
        if resend_callback and time.time() >= next_resend_at:
            try:
                resend_callback()
                if log_callback:
                    log_callback("[*] 已触发重新发送验证码")
            except Exception as exc:
                if log_callback:
                    log_callback(f"[Debug] 触发重发验证码失败: {exc}")
            next_resend_at = time.time() + 60
        try:
            if not access_token:
                access_token = hotmail_refresh_access_token(account, log_callback=log_callback)
            code = None
            body = None
            host_errors = []
            for imap_host in _hotmail_get_imap_hosts():
                try:
                    code, body = _hotmail_imap_get_code(
                        mailbox_email,
                        email,
                        access_token,
                        log_callback=log_callback,
                        host=imap_host,
                    )
                    # 成功连接但本轮未找到码，不必再换同邮箱另一个 host 重扫。
                    break
                except Exception as host_exc:
                    host_errors.append(f"{imap_host}: {host_exc}")
                    if log_callback:
                        log_callback(f"[Debug] Hotmail/Outlook IMAP host 失败: {imap_host}: {host_exc}")
                    continue
            if code is None and body is None and host_errors and len(host_errors) >= len(_hotmail_get_imap_hosts()):
                raise Exception("; ".join(host_errors))
            if body and str(body).strip():
                last_body = body
            if code:
                return code
            if return_body_if_no_code and body and str(body).strip():
                if log_callback:
                    log_callback("[*] Hotmail/Outlook 未能提取验证码，返回邮件正文")
                return body
            if log_callback:
                log_callback(f"[Debug] Hotmail/Outlook 本轮未找到验证码: {email}")
        except Exception as exc:
            # OAuth/IMAP 临时失败时下一轮重新 refresh access_token。
            access_token = None
            if log_callback:
                log_callback(f"[Debug] Hotmail/Outlook 拉取验证码失败: {exc}")
        sleep_with_cancel(current_interval, cancel_callback)
    return _fallback_body_or_raise(
        last_body,
        timeout,
        f"Hotmail/Outlook ({email})",
        return_body_if_no_code,
        log_callback,
    )


# ──────────────────────── 公共邮箱工具 ────────────────────────

def get_email_provider():
    return str(config.get("email_provider", "duckmail") or "duckmail").strip().lower()


def get_email_and_token(api_key=None):
    provider = get_email_provider()
    if provider in ("hotmail", "outlook", "outlookmail", "microsoft"):
        return hotmail_get_email_and_token()
    if provider == "yyds":
        return yyds_get_email_and_token(api_key=api_key, jwt=get_yyds_jwt())
    if provider == "cloudmail":
        # CloudMail catch-all 模式：直接生成随机邮箱，无需注册
        # Cloudflare Email Routing 会自动将所有该域名的邮件路由到 Worker
        # 支持英文逗号、中文逗号、空格分隔
        raw = str(config.get("defaultDomains", "") or "")
        domains = [x.strip() for x in re.split(r"[,，\s]+", raw) if x.strip()]
        if not domains:
            raise Exception("CloudMail 需要在 defaultDomains 中配置可用域名")
        global _cf_domain_index
        domain = domains[_cf_domain_index % len(domains)]
        _cf_domain_index += 1
        username = generate_username(10)
        address = f"{username}@{domain}"
        # 返回占位 token（实际不用于邮件查询，邮件查询走公开 API）
        return address, "cloudmail_catch_all"
    if provider == "cloudflare":
        api_base = get_cloudflare_api_base()
        if not api_base:
            raise Exception("Cloudflare API Base 未配置")
        try:
            # cloudflare_temp_email 专用模式
            return cloudflare_create_temp_address(api_base)
        except Exception as primary_exc:
            # 兜底回退到 Mail.tm 风格
            key = api_key or get_cloudflare_api_key()
            domains = cloudflare_get_domains(api_base, api_key=key)
            if not domains:
                raise Exception(f"Cloudflare 创建邮箱失败: {primary_exc}")
            verified = [d for d in domains if d.get("isVerified")]
            target = verified[0] if verified else domains[0]
            domain = target.get("domain")
            if not domain:
                raise Exception("Cloudflare 域名数据格式错误，缺少 domain 字段")
            username = generate_username(10)
            address = f"{username}@{domain}"
            password = secrets.token_urlsafe(12)
            cloudflare_create_account(
                api_base, address, password, api_key=key, expires_in=0
            )
            token = cloudflare_get_token(api_base, address, password, api_key=key)
            if not token:
                raise Exception("获取 Cloudflare 邮箱 token 失败")
            return address, token
    key = api_key or get_duckmail_api_key()
    domain = pick_domain(api_key=key)
    username = generate_username(10)
    address = f"{username}@{domain}"
    password = secrets.token_urlsafe(12)
    create_account(address, password, api_key=key, expires_in=0)
    token = get_token(address, password)
    if not token:
        raise Exception("获取 DuckMail token 失败")
    return address, token


def get_oai_code(
    dev_token,
    email,
    timeout=180,
    poll_interval=3,
    log_callback=None,
    cancel_callback=None,
    resend_callback=None,
    return_body_if_no_code=True,
):
    """拉取验证码。

    默认能解析出码则返回验证码字符串；若已收到邮件但解析不出验证码，
    且 return_body_if_no_code=True，则返回该邮件正文全文。
    若超时仍无任何匹配邮件，则抛异常。
    """
    provider = get_email_provider()
    if provider in ("hotmail", "outlook", "outlookmail", "microsoft"):
        return hotmail_get_oai_code(
            dev_token,
            email,
            timeout=timeout,
            poll_interval=poll_interval,
            log_callback=log_callback,
            cancel_callback=cancel_callback,
            resend_callback=resend_callback,
            return_body_if_no_code=return_body_if_no_code,
        )
    if provider == "yyds":
        return yyds_get_oai_code(
            dev_token,
            email,
            timeout=timeout,
            poll_interval=poll_interval,
            log_callback=log_callback,
            jwt=get_yyds_jwt(),
            cancel_callback=cancel_callback,
            return_body_if_no_code=return_body_if_no_code,
        )
    if provider == "cloudmail":
        return cloudmail_get_oai_code(
            dev_token,
            email,
            timeout=timeout,
            poll_interval=poll_interval,
            log_callback=log_callback,
            cancel_callback=cancel_callback,
            resend_callback=resend_callback,
            return_body_if_no_code=return_body_if_no_code,
        )
    if provider == "cloudflare":
        return cloudflare_get_oai_code(
            dev_token,
            email,
            timeout=timeout,
            poll_interval=poll_interval,
            log_callback=log_callback,
            cancel_callback=cancel_callback,
            resend_callback=resend_callback,
            return_body_if_no_code=return_body_if_no_code,
        )
    return duckmail_get_oai_code(
        dev_token,
        email,
        timeout=timeout,
        poll_interval=poll_interval,
        log_callback=log_callback,
        cancel_callback=cancel_callback,
        return_body_if_no_code=return_body_if_no_code,
    )


def extract_verification_code(text, subject=""):
    # 优先从标题提取（xAI 验证码形如 "FPW-306 xAI confirmation code"）
    if subject:
        m = re.search(r"\b([A-Z0-9]{3}-[A-Z0-9]{3})\b", subject, re.IGNORECASE)
        if m:
            return m.group(1)
    # 其次从正文提取
    m = re.search(r"\b([A-Z0-9]{3}-[A-Z0-9]{3})\b", text, re.IGNORECASE)
    if m:
        return m.group(1)
    patterns = [
        r"verification\s+code[:\s]+(\d{4,8})",
        r"your\s+code[:\s]+(\d{4,8})",
        r"confirm(?:ation)?\s+code[:\s]+(\d{4,8})",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def _fallback_body_or_raise(
    last_body,
    timeout,
    provider_label,
    return_body_if_no_code=True,
    log_callback=None,
):
    """提不出验证码时：有正文则返回正文，否则抛错。"""
    if return_body_if_no_code and last_body and str(last_body).strip():
        if log_callback:
            log_callback(f"[*] {provider_label}未能提取验证码，返回邮件正文")
        return str(last_body)
    raise Exception(f"{provider_label} 在 {timeout}s 内未收到验证码邮件")


def duckmail_get_oai_code(
    dev_token,
    email,
    timeout=180,
    poll_interval=3,
    log_callback=None,
    cancel_callback=None,
    return_body_if_no_code=True,
):
    deadline = time.time() + timeout
    seen_ids = set()
    last_body = None
    while time.time() < deadline:
        raise_if_cancelled(cancel_callback)
        try:
            messages = get_messages(dev_token)
        except Exception as exc:
            if log_callback:
                log_callback(f"[Debug] 拉取邮件列表失败: {exc}")
            sleep_with_cancel(poll_interval, cancel_callback)
            continue
        for msg in messages:
            msg_id = msg.get("id") or msg.get("msgid")
            if not msg_id or msg_id in seen_ids:
                continue
            seen_ids.add(msg_id)
            recipients = [t.get("address", "").lower() for t in (msg.get("to") or [])]
            if email.lower() not in recipients:
                continue
            try:
                detail = get_message_detail(dev_token, msg_id)
            except Exception as exc:
                if log_callback:
                    log_callback(f"[Debug] 获取邮件详情失败: {exc}")
                continue
            parts = []
            text_body = detail.get("text") or ""
            if text_body:
                parts.append(text_body)
            html_list = detail.get("html") or []
            for h in html_list:
                parts.append(re.sub(r"<[^>]+>", " ", h))
            combined = "\n".join(parts)
            subject = detail.get("subject", "")
            if log_callback:
                log_callback(f"[Debug] 收到邮件: {subject}")
            if combined.strip():
                last_body = combined
            code = extract_verification_code(combined, subject)
            if code:
                if log_callback:
                    log_callback(f"[*] 从邮件中提取到验证码: {code}")
                return code
            if return_body_if_no_code and combined.strip():
                if log_callback:
                    log_callback("[*] 未能提取验证码，返回邮件正文")
                return combined
        sleep_with_cancel(poll_interval, cancel_callback)
    return _fallback_body_or_raise(
        last_body, timeout, "DuckMail", return_body_if_no_code, log_callback
    )


def cloudflare_get_oai_code(
    dev_token,
    email,
    timeout=180,
    poll_interval=3,
    log_callback=None,
    cancel_callback=None,
    resend_callback=None,
    return_body_if_no_code=True,
):
    api_base = get_cloudflare_api_base()
    if not api_base:
        raise Exception("Cloudflare API Base 未配置")
    deadline = time.time() + timeout
    # 同一封邮件正文可能延迟可读，允许多次重试解析，避免偶发漏码
    seen_attempts = {}
    last_body = None
    next_resend_at = time.time() + 35
    while time.time() < deadline:
        raise_if_cancelled(cancel_callback)
        if resend_callback and time.time() >= next_resend_at:
            try:
                resend_callback()
                if log_callback:
                    log_callback("[*] 已触发重新发送验证码")
            except Exception as exc:
                if log_callback:
                    log_callback(f"[Debug] 触发重发验证码失败: {exc}")
            next_resend_at = time.time() + 35
        try:
            messages = cloudflare_get_messages(api_base, dev_token)
        except Exception as exc:
            if log_callback:
                log_callback(f"[Debug] Cloudflare 拉取邮件列表失败: {exc}")
            sleep_with_cancel(poll_interval, cancel_callback)
            continue
        if log_callback:
            log_callback(f"[Debug] Cloudflare 本轮邮件数量: {len(messages)}")

        for msg in messages:
            msg_id = msg.get("id") or msg.get("msgid")
            if not msg_id:
                continue
            attempt = int(seen_attempts.get(msg_id, 0))
            if attempt >= 5:
                continue
            seen_attempts[msg_id] = attempt + 1
            # worker 返回的 to 可能是字符串（整封邮箱地址）而非列表，
            # 直接遍历字符串会得到单个字符 -> 用 "".join 解密后能看到拼成的是完整邮箱
            raw_to = msg.get("to")
            if isinstance(raw_to, str):
                recipients = [raw_to.strip().lower()]
            elif raw_to is None:
                recipients = []
            else:
                recipients = []
                for t in raw_to:
                    if isinstance(t, dict):
                        recipients.append(str(t.get("address", "")).lower())
                    elif isinstance(t, str):
                        recipients.append(t.strip().lower())
            msg_addr = str(msg.get("address", "")).lower()
            # 优先匹配目标邮箱；若结构不一致也允许继续解析，避免接口字段漂移导致漏码
            address_matched = True
            if recipients:
                address_matched = email.lower() in recipients
            elif msg_addr:
                address_matched = msg_addr == email.lower()
            if not address_matched and log_callback:
                log_callback(f"[Debug] 跳过疑似非目标邮件 id={msg_id} address={msg_addr} to={recipients}")
                continue
            parts = []
            # 先直接从列表项取内容，避免 detail 接口差异导致漏码
            for field in ("text", "raw", "content", "intro", "body", "snippet"):
                value = msg.get(field)
                if isinstance(value, str) and value.strip():
                    parts.append(value)
            html_list = msg.get("html") or []
            if isinstance(html_list, str):
                html_list = [html_list]
            for h in html_list:
                parts.append(re.sub(r"<[^>]+>", " ", h))
            subject = str(msg.get("subject", "") or "")
            combined = "\n".join(parts)
            # 再尝试 detail 接口补全内容
            try:
                detail = cloudflare_get_message_detail(api_base, dev_token, msg_id)
                for field in ("text", "raw", "content", "intro", "body", "snippet"):
                    value = detail.get(field)
                    if isinstance(value, str) and value.strip():
                        combined += "\n" + value
                html_list2 = detail.get("html") or []
                if isinstance(html_list2, str):
                    html_list2 = [html_list2]
                for h in html_list2:
                    combined += "\n" + re.sub(r"<[^>]+>", " ", h)
                if not subject:
                    subject = str(detail.get("subject", "") or "")
            except Exception as exc:
                if log_callback:
                    log_callback(f"[Debug] Cloudflare detail接口失败，改用列表内容解析: {exc}")
            if log_callback:
                log_callback(f"[Debug] Cloudflare 收到邮件: {subject}")
            if combined.strip():
                last_body = combined
            code = extract_verification_code(combined, subject)
            if code:
                if log_callback:
                    log_callback(f"[*] Cloudflare 从邮件中提取到验证码: {code}")
                return code
            elif log_callback:
                log_callback(f"[Debug] 邮件已解析但未提取到验证码 id={msg_id} attempt={seen_attempts[msg_id]}")
            # 同一封邮件重试耗尽后仍无验证码 → 回退正文
            if (
                return_body_if_no_code
                and seen_attempts[msg_id] >= 5
                and combined.strip()
            ):
                if log_callback:
                    log_callback("[*] Cloudflare 未能提取验证码，返回邮件正文")
                return combined
        sleep_with_cancel(poll_interval, cancel_callback)
    return _fallback_body_or_raise(
        last_body, timeout, "Cloudflare", return_body_if_no_code, log_callback
    )


def configure(**kwargs):
    """运行时覆盖配置项，例如 configure(email_provider="cloudmail", cloudmail_url="...")。"""
    global config
    for k, v in kwargs.items():
        if isinstance(k, str) and not k.startswith("//") and not k.startswith("#"):
            config[k] = v
    return config


# 导入时自动加载同目录 config.json / .env
load_config()
