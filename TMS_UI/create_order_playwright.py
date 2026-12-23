"""TMS 客户端仅创建三服务订单的本地 Playwright 脚本。

直接运行会真实创建订单，但不会执行平台派单和供应商接单。
配置与完整流程共用同目录 `.env.local`。
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, nullcontext
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from playwright.sync_api import Browser, Page, sync_playwright

if TYPE_CHECKING:
    from create_order_dispatch_playwright import Settings, StepLogger


def run_create_order(
    browser: Browser,
    settings: Settings,
    local_config: dict[str, str],
    logger: StepLogger | None = None,
    client_profile: int | None = None,
    *,
    client_page: Page | None = None,
    container_no: str | None = None,
    order_scope: ExitStack | None = None,
) -> tuple[str, str]:
    from create_order_dispatch_playwright import (
        BEIJING_TIME,
        ClientOrderFlow,
        StepLogger,
        choose_client_account,
        execution_lock,
        make_reference,
        role_context,
    )

    account = choose_client_account(local_config, settings.headless, client_profile)
    active_logger = logger or StepLogger()
    business_day = datetime.now(BEIJING_TIME).date()
    reference = make_reference(business_day)
    print(f"本次下单客户：{account.customer}", flush=True)
    print(f"本次唯一客户参考号：{reference}", flush=True)
    context = role_context(browser, settings, "客户端") if client_page is None else nullcontext(client_page)
    with ExitStack() as creation_scope:
        # 完整链路把锁保留到派单、履约或对账结束。
        lock_scope = creation_scope if order_scope is None else order_scope
        lock_scope.enter_context(execution_lock(reference))
        with context as page:
            client = ClientOrderFlow(page, settings, active_logger, account.customer)
            client.sign_in(account.credentials, "客户端", "/client-portal/order")
            order_code = client.create_order(reference, business_day, container_no=container_no)
    return order_code, reference


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="真实创建一个三服务订单，不执行派单和接单。")
    parser.add_argument("--headless", action="store_true", help="使用无头浏览器；必须配置客户端凭据")
    parser.add_argument("--base-url", help="TMS base URL；也可在 .env.local 配置 TMS_BASE_URL")
    parser.add_argument("--timeout", type=float, default=15.0, help="普通页面等待秒数，默认 15")
    parser.add_argument("--slow-mo", type=int, default=0, help="每个 Playwright 操作额外延迟毫秒数")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0")
    if args.slow_mo < 0:
        parser.error("--slow-mo 不能小于 0")
    return args


def main(client_profile: int) -> None:
    from create_order_dispatch_playwright import (
        Settings,
        UncertainSubmissionError,
        configured_value,
        load_local_config,
    )

    args = parse_args()
    local_config = load_local_config()
    base_url = (args.base_url or configured_value("TMS_BASE_URL", local_config)).strip().rstrip("/")
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise RuntimeError("请在 .env.local 配置无内嵌凭据的有效 TMS HTTP(S) 地址")
    settings = Settings(base_url, args.headless, int(args.timeout * 1000), args.slow_mo)

    with sync_playwright() as playwright:
        browser: Browser | None = None
        try:
            browser = playwright.chromium.launch(headless=settings.headless, slow_mo=settings.slow_mo)
            print("仅创建订单：不会执行平台派单和供应商接单。", flush=True)
            order_code, reference = run_create_order(
                browser, settings, local_config, client_profile=client_profile
            )
            print(f"订单创建完成：{order_code} / {reference}", flush=True)
        except UncertainSubmissionError as error:
            print(f"[结果不确定，已停止] {error}", flush=True)
            raise
        finally:
            if browser is not None:
                browser.close()


if __name__ == "__main__":
    # 【仅创建订单】客户端下单后结束，不执行平台派单和供应商接单。
    # 客户端账号：1 = 小番薯公司，2 = 小番薯子公司
    main(client_profile=1)
