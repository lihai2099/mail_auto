#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""命令行演示：创建随机邮箱，可选等待验证码。"""

from __future__ import annotations

import argparse
import sys
import time


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="临时邮箱工具：创建邮箱 / 等待验证码 / 连通性自检"
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="create",
        choices=["create", "wait", "check"],
        help="create=只创建邮箱; wait=创建后轮询验证码; check=连通性自检",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="等待验证码超时秒数（默认 180）",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=None,
        help="轮询间隔秒数（默认读 config）",
    )
    args = parser.parse_args(argv)

    # 保证从任意 cwd 都能 import
    from . import (
        get_email_and_token,
        get_email_provider,
        get_oai_code,
        preflight_connectivity_check,
    )
    from .mail import config

    provider = get_email_provider()
    print(f"[*] provider = {provider}")

    if args.action == "check":
        ok, issues = preflight_connectivity_check(log_callback=print)
        return 0 if ok else 1

    email, token = get_email_and_token()
    print(f"[+] email = {email}")
    print(f"[+] token = {token[:48]}{'...' if len(str(token)) > 48 else ''}")

    if args.action == "create":
        print("[*] 仅创建邮箱。把验证邮件发到上面地址后，可用 wait 模式或在代码里调用 get_oai_code。")
        return 0

    timeout = args.timeout or int(config.get("mail_timeout", 180) or 180)
    poll = args.poll
    if poll is None:
        poll = float(config.get("mail_poll_interval", 1) or 1)
    print(f"[*] 等待验证码：timeout={timeout}s poll={poll}s")
    print("[*] 请尽快向该邮箱发送验证码邮件…")
    started = time.time()
    try:
        code = get_oai_code(
            token,
            email,
            timeout=timeout,
            poll_interval=poll,
            log_callback=print,
        )
    except Exception as exc:
        print(f"[!] 失败: {exc}", file=sys.stderr)
        return 2
    print(f"[+] 验证码: {code}  (耗时 {time.time() - started:.1f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
