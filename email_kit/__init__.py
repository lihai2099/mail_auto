#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""临时邮箱工具包：生成随机邮箱 + 拉取验证码。

用法::

    from email_kit import get_email_and_token, get_oai_code

    email, token = get_email_and_token()
    # ... 向该邮箱发送验证码邮件后 ...
    code = get_oai_code(token, email, timeout=180, log_callback=print)
"""

from .mail import (
    MailCancelled,
    configure,
    extract_verification_code,
    get_email_and_token,
    get_email_provider,
    get_oai_code,
    is_email_used,
    load_config,
    mark_error,
    mark_used,
    preflight_connectivity_check,
    save_config,
)

__all__ = [
    "MailCancelled",
    "configure",
    "extract_verification_code",
    "get_email_and_token",
    "get_email_provider",
    "get_oai_code",
    "is_email_used",
    "load_config",
    "mark_error",
    "mark_used",
    "preflight_connectivity_check",
    "save_config",
]

__version__ = "1.0.0"
