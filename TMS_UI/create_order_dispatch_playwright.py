"""TMS 三端订单链路的本地 Playwright 同步脚本。

本地配置文件：同目录 `.env.local`，维护域名、三端用户名和密码，已被 Git 忽略。
系统环境变量可覆盖同名配置。脚本不会打印密码。账号密码均缺失时，有界面模式允许
在独立页面手工登录；无头模式必须提供完整凭据。

安全检查（不写入数据）：
    python TMS_UI/create_order_dispatch_playwright.py --check
完整执行（默认，会创建订单、派单并由供应商接单）：
    python TMS_UI/create_order_dispatch_playwright.py
无头完整执行：
    python TMS_UI/create_order_dispatch_playwright.py --execute --headless
接单后继续完成三项服务：
    python TMS_UI/create_order_dispatch_playwright.py --fulfill

默认会写入业务数据；传入 --check 时只执行安全检查。每次完整运行只处理本次新建订单。
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import os
from pathlib import Path
import re
from secrets import randbelow
import sys
import tempfile
from time import monotonic
from typing import Callable, Iterator
from urllib.parse import urlencode, urljoin, urlsplit
from uuid import uuid4

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    expect,
    sync_playwright,
)

if __name__ == "__main__":
    sys.modules.setdefault("create_order_dispatch_playwright", sys.modules[__name__])

from create_order_playwright import run_create_order


SERVICES = ("订舱/海运", "报关", "清关")
SERVICE_CODES = {"FF": "订舱/海运", "EC": "报关", "IC": "清关"}
SUPPLIER_STAGES = {"FF": "待订舱", "EC": "待申报", "IC": "待申报"}
SUPPLIER = "浙江酷普家居有限公司"
CUSTOMER = "小番薯公司"
CONTAINER_TYPE = "40GP"
CLEARANCE_SERVICE = "清关 + 发 ISF"
ORIGIN_PORT = ("234234", "李朋测试起运港")
DISCHARGE_PORT = ("2343232342323", "李朋测试卸货港")
DELIVERY_PORT = ("2342", "李朋测试交货地")
BEIJING_TIME = timezone(timedelta(hours=8))
ORDER_DATE_FIELDS = ("货好时间", "期望船期", "期望到达交货地日期")
OPEN_OPTIONS = (
    ".ant-select-dropdown:not(.ant-select-dropdown-hidden) "
    ".ant-select-item-option:not(.ant-select-item-option-disabled)"
)
OPTION_ITEMS = ".ant-select-item-option:not(.ant-select-item-option-disabled)"
MODAL = ".ant-modal-content"
DETAIL = ".order-detail-modal .ant-modal-content, .ant-modal-content.order-detail-modal, .ant-drawer-content"
ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"
LOCAL_CONFIG_PATH = Path(__file__).resolve().with_name(".env.local")
LOCAL_CONFIG_KEYS = {
    "TMS_BASE_URL",
    "TMS_CLIENT_USERNAME", "TMS_CLIENT_PASSWORD",
    "TMS_PLATFORM_NAME", "TMS_PLATFORM_USERNAME", "TMS_PLATFORM_PASSWORD",
    "TMS_SUPPLIER_NAME", "TMS_SUPPLIER_USERNAME", "TMS_SUPPLIER_PASSWORD",
}
CLIENT_PROFILE_KEY = re.compile(
    r"^TMS_CLIENT_([1-9][0-9]*)_(CUSTOMER|USERNAME|PASSWORD)$"
)
ROLE_PROFILE_KEY = re.compile(
    r"^TMS_(PLATFORM|SUPPLIER)_([1-9][0-9]*)_(NAME|USERNAME|PASSWORD)$"
)


class UncertainSubmissionError(RuntimeError):
    """写操作已触发，但页面未能确定服务端最终结果。"""


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str


@dataclass(frozen=True)
class ClientAccount:
    profile: int
    customer: str
    credentials: Credentials


@dataclass(frozen=True)
class RoleAccount:
    profile: int
    name: str
    credentials: Credentials


@dataclass(frozen=True)
class Settings:
    base_url: str
    headless: bool
    timeout_ms: int
    slow_mo: int


class StepLogger:
    def __init__(self) -> None:
        self.number = 0

    def log(self, message: str) -> None:
        self.number += 1
        print(f"步骤 {self.number:02d} | {message}", flush=True)


def normalize(text: str | None) -> str:
    return re.sub(r"\s+", "", text or "").replace("／", "/")


def numeric_values_equal(expected_value: str, actual_value: str) -> bool:
    try:
        return Decimal(expected_value.replace(",", "")) == Decimal(actual_value.replace(",", ""))
    except InvalidOperation:
        return False


def first_visible(locator: Locator) -> Locator | None:
    for index in range(locator.count()):
        candidate = locator.nth(index)
        if candidate.is_visible():
            return candidate
    return None


def exact_visible(root: Page | Locator, selector: str, text: str) -> Locator | None:
    candidates = root.locator(selector)
    wanted = normalize(text)
    for index in range(candidates.count()):
        candidate = candidates.nth(index)
        if not candidate.is_visible():
            continue
        values = (
            candidate.inner_text(),
            candidate.get_attribute("aria-label"),
            candidate.get_attribute("title"),
        )
        if wanted in {normalize(value) for value in values}:
            return candidate
    return None


def require_visible(locator: Locator, message: str, timeout_ms: int) -> Locator:
    try:
        locator.first.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightTimeoutError as error:
        raise AssertionError(message) from error
    return locator.first


class TmsFlow:
    def __init__(self, page: Page, settings: Settings, logger: StepLogger) -> None:
        self.page = page
        self.settings = settings
        self.logger = logger

    def open(self, path: str) -> None:
        self.page.goto(
            urljoin(self.settings.base_url + "/", path.lstrip("/")),
            wait_until="domcontentloaded",
            timeout=self.settings.timeout_ms,
        )

    def click_text(self, root: Page | Locator, role: str, text: str, message: str) -> None:
        spaced_text = re.compile(r"^\s*" + r"\s*".join(map(re.escape, text)) + r"\s*$")
        by_role = root.get_by_role(role, name=spaced_text)
        fallback = root.locator(
            "a, button, label, .ant-dropdown-menu-item, .ant-menu-item"
        ).filter(has_text=spaced_text)
        deadline = monotonic() + self.settings.timeout_ms / 1000
        while monotonic() < deadline:
            target = first_visible(by_role)
            if target is None:
                target = first_visible(fallback)
            if target is not None:
                target.click(timeout=self.settings.timeout_ms)
                return
            self.page.wait_for_timeout(100)
        raise AssertionError(message)

    def sign_in(
        self,
        credentials: Credentials,
        role: str,
        target_path: str,
        *,
        company: str | None = None,
        company_selector: str | None = None,
    ) -> None:
        entry = "/login?" + urlencode({"redirect": target_path})
        self.logger.log(f"打开{role}独立登录页面")
        self.open(entry)
        try:
            self.page.wait_for_function(
                "() => document.querySelector(\"input[type='password'], .ant-menu\")",
                timeout=self.settings.timeout_ms,
            )
        except PlaywrightTimeoutError as error:
            raise RuntimeError(f"{role}未出现登录页或角色导航") from error
        password = self.page.locator("input[type='password']")

        if credentials.username:
            if password.first.is_visible():
                tenant = self.page.locator("#form_item_tenantName")
                if tenant.count() and tenant.first.is_visible():
                    control = tenant.first.locator("xpath=ancestor::*[contains(@class,'ant-select')][1]")
                    if "HIGO" not in control.inner_text():
                        control.locator(".ant-select-selector").click()
                        option = self._option("HIGO")
                        if option is None:
                            raise AssertionError("未找到测试租户 HIGO")
                        option.click()
                account = self.page.get_by_label(re.compile("账号|account", re.I))
                field = first_visible(account)
                if field is None:
                    field = first_visible(self.page.locator(
                        "#form_item_account, input[autocomplete='username'], input[placeholder='账号']"
                    ))
                if field is None:
                    raise AssertionError("未找到 TMS 账号输入框")
                field.fill(credentials.username)
                password.first.fill(credentials.password)
                login = first_visible(self.page.get_by_role("button", name=re.compile("^登录(系统)?$")))
                if login is None:
                    login = exact_visible(self.page, "button", "登录") or exact_visible(
                        self.page, "button", "登录系统"
                    )
                if login is None:
                    raise AssertionError("未找到 TMS 登录按钮")
                login.click()
        else:
            if self.settings.headless:
                raise RuntimeError(f"无头执行缺少{role}凭据，无法手工登录")
            self.page.evaluate("title => document.title = title", f"TMS {role}手工登录")
            print(f"请在当前独立页面手工完成{role}登录；脚本最多等待 120 秒。", flush=True)

        wait_ms = 120_000 if not credentials.username else 25_000
        try:
            self.page.wait_for_function(
                "path => location.pathname !== '/login' && !document.querySelector(\"input[type='password']\")",
                arg=target_path,
                timeout=wait_ms,
            )
        except PlaywrightTimeoutError as error:
            raise RuntimeError(f"{role}未完成登录或仍停留在登录页") from error

        if urlsplit(self.page.url).path.rstrip("/") != target_path.rstrip("/"):
            self.open(target_path)
        if urlsplit(self.page.url).path == "/login":
            raise RuntimeError(f"{role}账号无法访问角色归属页 {target_path}")

        if company and company_selector:
            card = require_visible(
                self.page.locator(company_selector).filter(has_text=company),
                f"{role}归属页未显示「{company}」",
                self.settings.timeout_ms,
            )
            if normalize(company) not in normalize(card.inner_text()):
                raise RuntimeError(f"当前{role}账号未绑定「{company}」")
            self.logger.log(f"已核对{role}账号绑定「{company}」")
        else:
            require_visible(self.page.locator(".ant-menu"), f"{role}导航未加载", self.settings.timeout_ms)
            self.logger.log(f"已核对{role}角色页面可访问")

    def section(self, root: Locator, title: str) -> Locator:
        sections = root.locator(".form-section")
        for index in range(sections.count()):
            section = sections.nth(index)
            heading = first_visible(section.locator(".ant-card-head-title"))
            if heading is not None and normalize(heading.inner_text()) == normalize(title):
                return section
        raise AssertionError(f"缺少「{title}」区块")

    def form_item(self, root: Locator, label: str) -> Locator:
        items = root.locator(".ant-form-item")
        for index in range(items.count()):
            item = items.nth(index)
            heading = first_visible(item.locator(".ant-form-item-label label"))
            if heading is None:
                continue
            title = first_visible(heading.locator(".app-title-row > :not(.app-title-caption)"))
            if normalize((title or heading).inner_text()).rstrip(":：") == normalize(label):
                return item
        raise AssertionError(f"缺少表单字段「{label}」")

    def fill(self, root: Locator, selector: str, value: str, label: str) -> Locator:
        field = require_visible(root.locator(selector), f"缺少可见输入框「{label}」", self.settings.timeout_ms)
        if not field.is_enabled():
            raise AssertionError(f"「{label}」不可编辑")
        field.fill(value)
        field_class = field.get_attribute("class") or ""
        is_number = field.get_attribute("role") == "spinbutton" or "ant-input-number-input" in field_class
        if is_number:
            deadline = monotonic() + self.settings.timeout_ms / 1000
            while monotonic() < deadline:
                if numeric_values_equal(value, field.input_value()):
                    break
                self.page.wait_for_timeout(100)
            else:
                raise AssertionError(f"「{label}」数字填写结果与期望值不一致")
        else:
            expect(field).to_have_value(value, timeout=self.settings.timeout_ms)
        return field

    def _option(self, choice: str, root: Locator | None = None) -> Locator | None:
        scope: Page | Locator = root or self.page
        by_role = scope.get_by_role("option", name=choice, exact=True)
        target = first_visible(by_role)
        if target is not None:
            return target
        target = exact_visible(scope, OPTION_ITEMS, choice)
        if target is not None:
            return target
        return exact_visible(scope, OPEN_OPTIONS, choice)

    def choose(self, root: Locator, label: str, choice: str, *, search: str | None = None) -> None:
        item = self.form_item(root, label)
        control = require_visible(
            item.locator(".ant-select:not(.ant-select-loading):not(.ant-select-disabled)"),
            f"「{label}」下拉框未加载或不可选",
            self.settings.timeout_ms,
        )
        control.locator(".ant-select-selector").click()
        search_field = first_visible(control.locator("input[role='combobox']:not([readonly])"))
        if search_field is not None:
            search_field.fill(search or choice)
        option = self._option(choice)
        if option is None:
            raise AssertionError(f"「{label}」找不到可选项「{choice}」")
        option.click()
        expect(control.locator(".ant-select-selection-item")).to_contain_text(choice)

    def set_date(self, section: Locator, label: str, day: date) -> None:
        value = day.isoformat()
        item = self.form_item(section, label)
        field = require_visible(
            item.locator(".ant-picker input"), f"「{label}」没有日期选择框", self.settings.timeout_ms
        )
        field.click()
        dropdowns = self.page.locator(".ant-picker-dropdown")
        deadline = monotonic() + self.settings.timeout_ms / 1000
        dropdown = first_visible(dropdowns)
        while dropdown is None and monotonic() < deadline:
            self.page.wait_for_timeout(100)
            dropdown = first_visible(dropdowns)
        if dropdown is None:
            raise AssertionError(f"「{label}」日期面板未打开")
        cell = require_visible(
            dropdown.locator(
                f'.ant-picker-cell[title="{value}"]:not(.ant-picker-cell-disabled)'
            ),
            f"「{label}」日期面板没有可选日期 {value}",
            self.settings.timeout_ms,
        )
        cell.locator(".ant-picker-cell-inner").click()
        expect(field).to_have_value(value)

    def upload(self, section: Locator, label: str, path: Path) -> None:
        self.logger.log(f"上传「{label}」测试 PDF")
        item = self.form_item(section, label)
        field = item.locator("input[type='file']")
        if not field.count():
            raise AssertionError(f"「{label}」没有文件上传入口")
        field.first.set_input_files(path)
        try:
            expect(item.locator(".ant-upload-list-item-name").filter(has_text=path.name)).to_be_visible(timeout=25_000)
            expect(item.get_by_text("预览", exact=True)).to_be_enabled(timeout=25_000)
        except (PlaywrightTimeoutError, AssertionError) as error:
            messages = item.locator(".app-field-error, .ant-form-item-explain-error")
            details = "；".join(filter(None, messages.all_inner_texts()))
            raise AssertionError(f"「{label}」上传失败：{details or path.name}") from error


class ClientOrderFlow(TmsFlow):
    def __init__(
        self,
        page: Page,
        settings: Settings,
        logger: StepLogger,
        customer: str,
    ) -> None:
        super().__init__(page, settings, logger)
        self.customer = customer

    def create_order(self, reference: str, business_day: date, *, container_no: str | None = None) -> str:
        self.logger.log("在客户端「我的订单」打开下单表单")
        self.open("/client-portal/order")
        self.click_text(self.page, "button", "下单", "客户端未出现下单入口，请检查账号权限")
        modal = require_visible(self.page.locator(MODAL), "客户端下单弹窗未打开", self.settings.timeout_ms)
        self._fill_order(modal, reference, business_day, container_no or make_container())
        self._add_attachments(modal, reference)
        return self._submit(modal, reference)

    def _fill_order(self, modal: Locator, reference: str, business_day: date, container_no: str) -> None:
        self.logger.log(f"核对客户「{self.customer}」，填写参考号并选择三项服务")
        customer = self.section(modal, "客户信息")
        customer_item = self.form_item(customer, "客户")
        expect(customer_item.locator(".ant-select-disabled .ant-select-selection-item")).to_contain_text(
            self.customer
        )
        self.fill(self.form_item(customer, "客户参考号"), "input", reference, "客户参考号")
        for service in SERVICES:
            checkbox = modal.get_by_role("checkbox", name=service, exact=True)
            require_visible(checkbox, f"无法找到「{service}」复选框", self.settings.timeout_ms).check()
        selected = [service for service in SERVICES if modal.get_by_role(
            "checkbox", name=service, exact=True
        ).is_checked()]
        if sorted(selected) != sorted(SERVICES):
            raise AssertionError("订单表单未恰好勾选要求的三项服务")

        self.logger.log("填写海运柜型、港口、日期、货品和贸易三方")
        ocean = self.section(modal, "订舱 / 海运信息")
        self.choose(ocean, "柜型", CONTAINER_TYPE)
        for label, (code, name) in (
            ("起运港 PORT OF LOADING", ORIGIN_PORT),
            ("卸货港 PORT OF DISCHARGE", DISCHARGE_PORT),
            ("交货地 PLACE OF DELIVERY", DELIVERY_PORT),
        ):
            self.choose(ocean, label, f"{code}（{name}）", search=code)
        for label in ORDER_DATE_FIELDS:
            target = business_day + timedelta(days=1) if label == ORDER_DATE_FIELDS[2] else business_day
            self.set_date(ocean, label, target)
        suffix = reference[-10:]
        for label, value in (("船名", f"TP TEST VESSEL {suffix}"), ("航次", f"QA{suffix[-6:]}E")):
            self.fill(self.form_item(ocean, label), "input", value, label)
        for label, value in (
            ("件数", 1 + randbelow(100)),
            ("毛重(kg)", 20 + randbelow(481)),
            ("体积(m³)", 1 + randbelow(12)),
        ):
            self.fill(self.form_item(ocean, label), "input", str(value), label)
        for label, value in (
            ("中文品名", "自动化测试纸箱"),
            ("英文品名", "Test Cartons"),
            ("HS Code", "481910"),
            ("请输入发货人（必填）", f"TP TEST SHIPPER {suffix}"),
            ("请输入收货人（必填）", f"TP TEST CONSIGNEE {suffix}"),
            ("请输入通知人（必填）", f"TP TEST NOTIFY PARTY {suffix}"),
        ):
            self.fill(ocean, f'input[placeholder="{label}"]', value, label)

        self.logger.log("填写报关、清关和集装箱信息")
        export = self.section(modal, "报关委托")
        export_origin = self.form_item(export, "起运港")
        expect(export_origin.locator(".ant-select-selection-item")).to_contain_text(ORIGIN_PORT[0])
        business_order = f"EC-{reference}"
        order_item = self.form_item(export, "跨境电商订单号")
        order_input = self.fill(order_item, "input", business_order, "跨境电商订单号")
        order_input.press("Enter")
        expect(order_item.locator(".ant-select-selection-item")).to_contain_text(business_order)
        self.fill(export, 'input[aria-label="出口口岸"]', f"测试出口口岸-{suffix}", "出口口岸")
        for label, value in (("运输方式", "水路运输"), ("报关类型", "口岸报关")):
            expect(self.form_item(export, label).locator(".ant-select-selection-item")).to_contain_text(value)

        self._fill_clearance(modal, container_no)

        self.logger.log("填写联系人、联系电话、联系邮箱和测试备注")
        for label, value in (
            ("联系人", f"自动化测试联系人{suffix}"),
            ("联系电话", f"20255501{suffix[-2:]}"),
            ("联系邮箱", f"tms.qa.{suffix}@example.invalid"),
        ):
            self.fill(self.form_item(modal, label), "input", value, label)
        self.fill(self.form_item(modal, "备注"), "textarea", f"自动化测试订单，参考号 {reference}。", "备注")
        errors = [text for text in modal.locator(".ant-form-item-explain-error").all_inner_texts() if text.strip()]
        if errors:
            raise AssertionError("订单表单校验失败：" + "；".join(dict.fromkeys(errors)))

    def _fill_clearance(self, modal: Locator, container_no: str) -> None:
        clearance = self.section(modal, "清关委托信息")
        self.choose(clearance, "目的国家 / 地区", "美国")
        bond = self.form_item(clearance, "是否借用牛马物流 Bond").get_by_role("radio", name="是", exact=True)
        bond.check(timeout=self.settings.timeout_ms)
        expect(bond).to_be_checked()
        self.choose(clearance, "清关口岸", f"{DISCHARGE_PORT[0]} · {DISCHARGE_PORT[1]}", search=DISCHARGE_PORT[0])
        self.fill(clearance, 'input[aria-label="集装箱号"]', container_no, "集装箱号")
        radio = require_visible(
            clearance.get_by_role("radio", name=CLEARANCE_SERVICE, exact=True),
            f"缺少清关服务「{CLEARANCE_SERVICE}」",
            self.settings.timeout_ms,
        )
        radio.check()
        expect(radio).to_be_checked()

        goods = self.section(modal, "进口商品资料")
        category_name = "真皮沙发"
        self.fill(goods, 'input[aria-label="商品品名"]', f"自动化测试{category_name}", "商品品名")
        self.choose(goods, "原产国", "中国")
        category = self.form_item(goods, "商品所属品类").locator(".ant-select")
        category.locator(".ant-select-selector").click()
        search = category.get_by_role("combobox")
        search.fill(category_name)
        list_id = search.get_attribute("aria-controls")
        popup = self.page.locator(".ant-select-dropdown:visible").filter(
            has=self.page.locator(f'[role="listbox"][id="{list_id}"]'),
        )
        option = popup.locator(OPTION_ITEMS).filter(
            has_text=re.compile(rf"(?:^|[\s/／>›·-]){category_name}(?:\s*[（(]Y2-E1-S1[）)])?\s*$"),
        )
        expect(option).to_have_count(1, timeout=self.settings.timeout_ms)
        option.click()
        expect(category.locator(".ant-select-selection-item")).to_contain_text(category_name)
        self.logger.log("已填写清关 Bond 为是及进口商品资料")

    def _add_attachments(self, modal: Locator, reference: str) -> None:
        with tempfile.TemporaryDirectory(prefix="tms-order-fixtures-") as directory:
            for section, label, heading in (
                (self.section(modal, "报关委托"), "报关附件", "CUSTOMS DECLARATION"),
                (self.section(modal, "清关委托信息"), "清关附件", "IMPORT CLEARANCE"),
                (modal, "订单附件", "ORDER"),
            ):
                path = Path(directory) / f"{label}-{reference}-测试.pdf"
                write_fixture(path, reference, heading)
                self.upload(section, label, path)

    def _submit(self, modal: Locator, reference: str) -> str:
        self.logger.log(f"客户端仅提交一次创建订单，参考号 {reference}")
        self.click_text(modal, "button", "创建订单", "没有找到创建订单按钮")
        try:
            modal.wait_for(state="hidden", timeout=24_000)
        except PlaywrightTimeoutError as error:
            messages = self.page.locator(
                ".ant-form-item-explain-error, .app-field-error, .ant-message-error, "
                ".ant-message-warning, .ant-notification-notice-error"
            )
            errors = [text for text in messages.all_inner_texts() if text.strip()]
            if errors:
                raise AssertionError("订单提交被拦截：" + "；".join(dict.fromkeys(errors))) from error
            raise UncertainSubmissionError(
                f"订单提交结果不确定。已停止后续写操作，请先按客户参考号 {reference} 核对，禁止重复提交"
            ) from error

        row = self._order_row(reference)
        try:
            row.wait_for(state="visible", timeout=24_000)
        except PlaywrightTimeoutError as error:
            raise UncertainSubmissionError(
                f"创建弹窗已关闭但列表未找到记录，请按客户参考号 {reference} 核对，禁止重复提交"
            ) from error
        titles = row.locator(".order-cell-stack [title]")
        if not titles.count():
            raise AssertionError("客户端订单行未显示系统订单号")
        order_code = titles.first.get_attribute("title") or ""
        if not order_code or order_code == reference:
            raise AssertionError("新记录缺少系统订单号")
        if self.customer not in row.inner_text():
            raise AssertionError(f"订单客户与「{self.customer}」不一致")
        self.click_text(row, "button", "详情", "客户端订单行没有详情入口")
        detail = require_visible(self.page.locator(".customer-order-detail"), "客户端订单详情未出现", self.settings.timeout_ms)
        expect(detail).to_contain_text(reference)
        expect(detail).to_contain_text(order_code)
        labels = [normalize(text) for text in detail.locator(".service-node.selected .node-name").all_inner_texts()]
        if sorted(labels) != sorted(SERVICES):
            raise AssertionError(f"客户端详情的委托服务不符：{labels}")
        expect(detail).to_contain_text(CONTAINER_TYPE)
        print(f"[断言通过] 客户端已创建三服务订单 {order_code} / {reference}", flush=True)
        return order_code

    def _order_row(self, reference: str) -> Locator:
        return self.page.locator(".order-list-table tbody tr[data-row-key]").filter(has_text=reference).first


class PlatformDispatchFlow(TmsFlow):
    def dispatch(self, reference: str, order_code: str, supplier_name: str) -> dict[str, str]:
        self.logger.log(f"平台端按订单号 {order_code} 查询并核对客户参考号")
        self.open("/order/order")
        row = self._query_order(reference, order_code)
        order_id = row.get_attribute("data-row-key") or ""
        if not order_id.isdigit():
            raise AssertionError(f"订单 {order_code} 缺少可核验的行标识")
        if "服务中" in row.inner_text():
            self.logger.log(f"订单 {order_code} 已处于服务中，仅回读派单结果")
            return self._verify_dispatch(order_code, reference, supplier_name)

        dialog = self._open_dispatch(row)
        expect(dialog).to_contain_text(order_code)
        expect(dialog).to_contain_text(reference)
        self._prepare_dispatch(dialog, supplier_name, reference)
        self.logger.log(f"平台仅提交一次确认派单，订单 {order_code} / {reference}")
        self.click_text(dialog, "button", "确认派单", "未找到确认派单按钮")
        try:
            dialog.wait_for(state="hidden", timeout=26_000)
        except PlaywrightTimeoutError as error:
            messages = self.page.locator(
                ".ant-message-error, .ant-message-warning, .ant-notification-notice-error, "
                ".ant-form-item-explain-error"
            )
            errors = [text for text in messages.all_inner_texts() if text.strip()]
            if errors:
                raise AssertionError(f"订单 {order_code} 派单被拦截：" + "；".join(dict.fromkeys(errors))) from error
            raise UncertainSubmissionError(f"订单 {order_code} 派单结果无法确认") from error
        return self._verify_dispatch(order_code, reference, supplier_name)

    def _query_order(self, reference: str, order_code: str) -> Locator:
        search = require_visible(
            self.page.locator(
                'input[placeholder="订单号"], input[aria-label="订单号"], '
                'input[placeholder="Order No."], input[aria-label="Order No."], '
                'input[placeholder="搜索订单号"], input[aria-label="搜索订单号"]'
            ),
            "平台订单号搜索框不可用",
            self.settings.timeout_ms,
        )
        search.fill(order_code)
        query = first_visible(self.page.get_by_role("button", name=re.compile("查询|搜索")))
        if query is None:
            raise AssertionError("平台订单列表没有查询按钮")
        query.click()
        row = self.page.locator(".order-list-table tbody tr[data-row-key]").filter(has_text=reference).filter(
            has_text=order_code
        ).first
        require_visible(row, f"平台未找到订单 {order_code} / {reference}", 24_000)
        return row

    def _open_dispatch(self, row: Locator) -> Locator:
        direct = first_visible(row.get_by_text("拆解派单", exact=True))
        if direct is not None:
            direct.click()
        else:
            self.click_text(row, "button", "更多操作", "订单行缺少更多操作")
            self.click_text(self.page, "menuitem", "拆解派单", "操作菜单没有拆解派单")
        dialogs = self.page.locator(MODAL).filter(has_text="拆解派单")
        return require_visible(dialogs, "未打开拆解派单弹窗", self.settings.timeout_ms)

    def _dispatch_row(self, dialog: Locator, service: str) -> Locator:
        rows = dialog.locator("tbody tr[data-row-key]")
        for index in range(rows.count()):
            row = rows.nth(index)
            if row.get_by_role("checkbox", name=service, exact=True).count():
                return require_visible(row, f"未找到「{service}」的派单行", self.settings.timeout_ms)
        raise AssertionError(f"未找到「{service}」的派单行")

    def _prepare_dispatch(self, dialog: Locator, supplier_name: str, reference: str) -> None:
        self.logger.log("勾选订舱/海运、报关和清关三项派单行")
        for service in SERVICES:
            row = self._dispatch_row(dialog, service)
            checkbox = row.locator(f'input[type="checkbox"][aria-label="{service}"]')
            if not checkbox.is_enabled():
                raise AssertionError(f"「{service}」当前不可派单")
            checkbox.check()
            expect(checkbox).to_be_checked()
        self.logger.log(f"海运选择临时外采，三项服务均选择{supplier_name}")
        self._choose_dispatch(dialog, SERVICES[0], "临时外采", capacity=True)
        for service in SERVICES:
            self._choose_dispatch(dialog, service, supplier_name)
        self._fill_platform_clearance(dialog, reference)
        self._assign_clearance_bond(dialog)
        expect(dialog.get_by_role("button", name="确认派单", exact=True)).to_be_enabled()

    def _assign_clearance_bond(self, dialog: Locator) -> None:
        pending = dialog.get_by_text("待平台指定借用 Bond", exact=True)
        if not pending.is_visible():
            return
        timeout = self.settings.timeout_ms
        dialog.get_by_role("button", name="指定 Bond", exact=True).click(timeout=timeout)
        label = "按 IOR 或 EIN 搜索启用的 Bond"
        control = self.form_item(dialog, label).locator(".ant-select")
        combo = control.get_by_role("combobox")
        control.locator(".ant-select-selector").click(timeout=timeout)
        expect(combo).to_have_attribute("aria-expanded", "true", timeout=timeout)
        popup_id = combo.get_attribute("aria-controls") or combo.get_attribute("aria-owns")
        if not popup_id:
            raise AssertionError("无法定位启用 Bond 的候选列表")
        popup = self.page.locator(".ant-select-dropdown:visible").filter(
            has=self.page.locator(f'[role="listbox"][id="{popup_id}"]'),
        )
        options = popup.locator(OPTION_ITEMS)
        require_visible(options, "派单没有可选的启用 Bond", timeout)
        if options.count() > 1:
            # 多个候选时优先使用该测试链路原先选用的 IOR。
            options = options.and_(self.page.locator('[ior="EVERPEACE COMMERCE LLC"]'))
            if options.count() != 1:
                raise AssertionError("派单未能在多个启用 Bond 中唯一匹配 EVERPEACE COMMERCE LLC")
        options.click(timeout=timeout)
        save = dialog.get_by_role("button", name=re.compile(r"^确\s*认\s*并\s*保\s*存$"))
        expect(save).to_be_enabled(timeout=timeout)
        save.click(timeout=timeout)
        expect(combo).to_be_hidden(timeout=timeout)
        expect(pending).to_be_hidden(timeout=timeout)
        self.logger.log("清关借用 Bond 已指定并保存")

    def _fill_platform_clearance(self, dialog: Locator, reference: str) -> None:
        customer_tab = dialog.get_by_role("tab", name=re.compile("客户委托"))
        platform_tab = dialog.get_by_role("tab", name=re.compile("平台委托"))
        customer_tab.click()
        customer_panel = dialog.get_by_role("tabpanel", name=re.compile("客户委托"))
        customer_box_label = customer_panel.locator("th.ant-descriptions-item-label").filter(
            has_text=re.compile(r"^\s*集装箱号\s*$"),
        )
        customer_box = require_visible(
            customer_box_label.locator("xpath=following-sibling::td[1]"),
            "客户委托未显示集装箱号",
            self.settings.timeout_ms,
        )
        customer_container = customer_box.inner_text().strip().upper()
        if not customer_container:
            raise AssertionError("客户委托缺少集装箱号，无法区分两套清关资料")

        platform_tab.click()
        platform_panel = dialog.get_by_role("tabpanel", name=re.compile("平台委托"))
        platform_container = make_container()
        while platform_container == customer_container:
            platform_container = make_container()
        self.fill(platform_panel, 'input[aria-label="集装箱号"]', platform_container, "平台委托集装箱号")

        with tempfile.TemporaryDirectory(prefix="tms-dispatch-clearance-") as directory:
            path = Path(directory) / f"平台清关附件-{reference}-测试.pdf"
            write_fixture(path, reference, "PLATFORM IMPORT CLEARANCE")
            self.upload(platform_panel, "清关附件", path)
        self.logger.log(f"清关平台委托已填写独立箱号 {platform_container}，并上传平台清关附件")

    def _choose_dispatch(self, dialog: Locator, service: str, choice: str, *, capacity: bool = False) -> None:
        row = self._dispatch_row(dialog, service)
        controls = row.locator(".ant-select:not(.ant-select-disabled)")
        expected = 2 if service == SERVICES[0] and not capacity else 1
        if controls.count() < expected:
            raise AssertionError(f"「{service}」缺少「{choice}」对应的下拉框")
        control = controls.first if capacity else controls.last
        control.locator(".ant-select-selector").click()
        combobox = control.locator("input[role='combobox']")
        expect(combobox).to_have_attribute("aria-expanded", "true")
        if not capacity and combobox.get_attribute("readonly") is None:
            combobox.fill(choice)
        popup_id = combobox.get_attribute("aria-controls") or combobox.get_attribute("aria-owns")
        if popup_id:
            listbox = self.page.locator(f"#{popup_id}")
            popup = listbox.locator(
                "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), "
                "' ant-select-dropdown ')][1]"
            )
        else:
            popup = self.page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden):visible")
        if not popup_id and popup.count() != 1:
            raise AssertionError(f"「{service}」无法唯一确定「{choice}」所属下拉弹层")
        deadline = monotonic() + self.settings.timeout_ms / 1000
        option = self._option(choice, popup)
        while option is None and monotonic() < deadline:
            self.page.wait_for_timeout(100)
            option = self._option(choice, popup)
        if option is None:
            raise AssertionError(f"「{service}」无法选中「{choice}」")
        option.click()
        expect(control.locator(".ant-select-selection-item")).to_contain_text(choice)
        self.logger.log(f"「{service}」已选中「{choice}」")

    def _verify_dispatch(
        self,
        order_code: str,
        reference: str,
        supplier_name: str,
    ) -> dict[str, str]:
        self.logger.log(f"核对订单 {order_code} 服务中状态及三张不同服务单")
        row = self._query_order(reference, order_code)
        expect(row).to_contain_text("服务中", timeout=24_000)
        order_id = row.get_attribute("data-row-key") or ""
        if not order_id.isdigit():
            raise AssertionError(f"订单 {order_code} 缺少可核验的行标识")
        detail_link = first_visible(row.get_by_text("详情", exact=True))
        if detail_link is None:
            detail_link = first_visible(
                row.locator(
                    "td:last-child [title*='详情'], td:last-child [aria-label*='详情'], "
                    "td:last-child button, td:last-child a, td:last-child [role='button'], "
                    "td:last-child .anticon, td:last-child svg"
                )
            )
        if detail_link is None:
            raise AssertionError("派单后本次订单缺少详情入口")
        detail_link.click()
        detail = require_visible(self.page.locator(DETAIL), "订单详情未出现", self.settings.timeout_ms)
        expect(detail).to_contain_text(order_code)
        suffix = f"/order/order/{order_id}"
        try:
            self.page.wait_for_function(
                "suffix => performance.getEntriesByType('resource').some(e => new URL(e.name).pathname.endsWith(suffix))",
                arg=suffix,
                timeout=self.settings.timeout_ms,
            )
        except PlaywrightTimeoutError as error:
            raise AssertionError("没有捕获订单详情实际读取地址") from error
        result = self.page.evaluate(
            """async ({suffix}) => {
                const entry = performance.getEntriesByType('resource').findLast(
                    e => new URL(e.name).pathname.endsWith(suffix));
                const key = JSON.parse(localStorage.getItem('tms_web_token') || 'null');
                if (!entry || !key) return null;
                const response = await fetch(entry.name, {
                    headers: {Authorization: key, Accept: 'application/json', Language: 'zh-CN'}
                });
                const payload = await response.json();
                if (!response.ok || payload.status === false ||
                    (typeof payload.status === 'number' && payload.status !== 200)) return null;
                const order = payload.result ?? payload;
                return {code: order.orderCode, reference: order.referenceNo, status: order.status,
                    orders: (order.serviceOrders || []).map(item => ({
                        code: item.serviceCode, number: item.serviceOrderCode,
                        supplier: item.supplierName, slot: item.slotId,
                        temporary: item.isTempExternal
                    }))};
            }""",
            {"suffix": suffix},
        )
        if not result or result["code"] != order_code or result["reference"] != reference or int(result["status"]) != 2:
            raise AssertionError(f"订单 {order_code} 派单详情与本次订单不一致")
        orders = result["orders"]
        expected = {code: supplier_name for code in SERVICE_CODES}
        if len(orders) != 3 or {item["code"]: item["supplier"] for item in orders} != expected:
            raise AssertionError(f"订单 {order_code} 的三张服务单或供应商配置不一致")
        identifiers = [item["number"] for item in orders]
        if not all(identifiers) or len(set(identifiers)) != 3:
            raise AssertionError(f"订单 {order_code} 未生成三个不同服务单号")
        ocean = next(item for item in orders if item["code"] == "FF")
        if ocean.get("temporary") is not True or int(ocean.get("slot") or 0):
            raise AssertionError(f"订单 {order_code} 的海运服务单不是临时外采")
        print(f"[断言通过] {order_code} 服务中；三张服务单：{'、'.join(identifiers)}", flush=True)
        return {item["code"]: item["number"] for item in orders}


class SupplierAcceptFlow(TmsFlow):
    def accept_all(self, service_orders: dict[str, str], supplier_name: str) -> None:
        if set(service_orders) != set(SUPPLIER_STAGES) or len(set(service_orders.values())) != 3:
            raise AssertionError("接单前必须取得三张不同服务单")
        for code, next_stage in SUPPLIER_STAGES.items():
            self._accept_one(code, service_orders[code], next_stage, supplier_name)
        print(f"[断言通过] {supplier_name}已接收三单：海运待订舱，报关和清关待申报", flush=True)

    def _accept_one(self, code: str, number: str, next_stage: str, supplier_name: str) -> None:
        self.logger.log(f"供应商查询并接单 {SERVICE_CODES[code]}：{number}")
        row = self.find_service_row(code, number, supplier_name)
        row.get_by_text(number, exact=True).click()
        detail = require_visible(self._service_panel(number), f"详情未显示服务单 {number}", 15_000)
        expect(detail).to_contain_text(supplier_name)
        if self._has_status(detail, next_stage):
            self.logger.log(f"服务单 {number} 已处于{next_stage}")
            return
        if not self._has_status(detail, "待接单"):
            raise AssertionError(f"服务单 {number} 当前不在待接单状态")
        self.click_text(detail, "button", "接单", f"服务单 {number} 没有接单按钮")
        confirm = self.page.locator(".ant-popover:visible, .ant-modal-confirm:visible").filter(has_text="确认接单")
        popup = require_visible(confirm, f"服务单 {number} 没有出现确认接单提示", self.settings.timeout_ms)
        self.click_text(popup, "button", "确定", f"服务单 {number} 的确认接单按钮不存在")
        try:
            expect(self._service_panel(number).locator(".detail-service-status")).to_have_text(
                re.compile(f"^\\s*{re.escape(next_stage)}\\s*$"), timeout=24_000
            )
        except (PlaywrightTimeoutError, AssertionError) as error:
            messages = self.page.locator(".ant-message-error, .ant-message-warning, .ant-notification-notice-error")
            errors = [text for text in messages.all_inner_texts() if text.strip()]
            if errors:
                raise AssertionError(f"服务单 {number} 接单被拦截：" + "；".join(dict.fromkeys(errors))) from error
            raise UncertainSubmissionError(
                f"服务单 {number} 接单结果不确定，请人工核对是否进入{next_stage}，禁止重复接单"
            ) from error
        self.logger.log(f"服务单 {number} 接单成功，已进入{next_stage}")

    def find_service_row(self, code: str, number: str, supplier_name: str) -> Locator:
        self.open(f"/supplier-portal/service-order/{code.lower()}")
        search = require_visible(
            self.page.locator(
                'input[aria-label="服务单号"], input[placeholder="服务单号"], input[placeholder="搜索服务单号"]'
            ),
            f"服务单 {number} 搜索框不可用",
            self.settings.timeout_ms,
        )
        row = self._service_row(number)
        if not row.is_visible():
            search.fill(number)
            query = first_visible(self.page.get_by_role("button", name=re.compile("查询|搜索")))
            if query is None:
                raise AssertionError("供应商服务单列表没有查询按钮")
            query.click()
        row = require_visible(self._service_row(number), f"{supplier_name}列表未找到服务单 {number}", 15_000)
        expect(row.get_by_text(number, exact=True).first).to_be_visible()
        expect(row).to_contain_text(supplier_name)
        return row

    def _service_row(self, number: str) -> Locator:
        rows = self.page.locator("tbody tr[data-row-key]")
        for index in range(rows.count()):
            row = rows.nth(index)
            if row.get_by_role("link", name=number, exact=True).count():
                return row
        return rows.filter(has_text=number).first

    def _service_panel(self, number: str) -> Locator:
        return self.page.locator(".ant-modal-content, .ant-drawer-content").filter(
            has=self.page.locator(".detail-identity h2").filter(has_text=number)
        ).first

    @staticmethod
    def _has_status(detail: Locator, status: str) -> bool:
        marker = first_visible(detail.locator(".detail-service-status"))
        return marker is not None and normalize(marker.inner_text()) == normalize(status)


def make_container() -> str:
    """生成带 ISO 6346 校验位的测试箱号。"""
    serial = str(uuid4().int % 1_000_000).zfill(6)
    prefix = "TPQU" + serial
    letters = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (value for value in range(10, 39) if value % 11)))
    total = sum((int(char) if char.isdigit() else letters[char]) * (2**index) for index, char in enumerate(prefix))
    return prefix + str(total % 11 % 10)


def make_reference(business_day: date) -> str:
    return f"PO{business_day:%y%m%d}{randbelow(10**10):010d}"


def write_fixture(path: Path, reference: str, label: str) -> None:
    """只用标准库生成一页测试 PDF。"""
    content = (
        "BT /F1 20 Tf 55 750 Td (TEST ONLY - NOT FOR CUSTOMS FILING) Tj "
        f"/F1 12 Tf 0 -38 Td ({label} ATTACHMENT - TMS TEST ENVIRONMENT) Tj "
        f"0 -22 Td (Test reference: {reference}) Tj ET"
    ).encode("ascii")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream",
    )
    document = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(document))
        document.extend(f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref = len(document)
    document.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets:
        document.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    document.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(document)


def load_local_config() -> dict[str, str]:
    try:
        lines = LOCAL_CONFIG_PATH.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as error:
        raise RuntimeError(f"无法读取本地配置文件：{LOCAL_CONFIG_PATH}") from error
    values: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        allowed = (
            key in LOCAL_CONFIG_KEYS
            or CLIENT_PROFILE_KEY.fullmatch(key) is not None
            or ROLE_PROFILE_KEY.fullmatch(key) is not None
        )
        if not separator or not allowed or key in values:
            raise RuntimeError(f"本地配置文件第 {number} 行字段无效或重复：{key or '空字段'}")
        values[key] = value.strip()
    return values


def configured_value(name: str, local_config: dict[str, str]) -> str:
    return os.environ[name] if name in os.environ else local_config.get(name, "")


def credentials(
    prefix: str,
    role: str,
    headless: bool,
    local_config: dict[str, str],
) -> Credentials:
    username_name = f"TMS_{prefix}_USERNAME"
    password_name = f"TMS_{prefix}_PASSWORD"
    username = configured_value(username_name, local_config).strip()
    password = configured_value(password_name, local_config)
    if bool(username) != bool(password):
        raise RuntimeError(f"{role}的账号和密码必须在 .env.local 或环境变量中成对设置")
    if headless and not username:
        raise RuntimeError(
            f"无头执行必须配置 {username_name} 和 {password_name}；密码不支持命令行参数"
        )
    return Credentials(username, password)


def choose_role_account(
    prefix: str,
    role: str,
    default_name: str,
    profile: int,
    headless: bool,
    local_config: dict[str, str],
) -> RoleAccount:
    if profile < 1:
        raise RuntimeError(f"{role}账号序号必须大于 0")
    key_prefix = f"TMS_{prefix}_{profile}"

    def profile_value(field: str) -> str:
        key = f"{key_prefix}_{field}"
        if profile != 1 or key in os.environ:
            return configured_value(key, local_config)
        legacy_key = f"TMS_{prefix}_{field}"
        if legacy_key in os.environ:
            return os.environ[legacy_key]
        return local_config[key] if key in local_config else local_config.get(legacy_key, "")

    name = profile_value("NAME").strip()
    username = profile_value("USERNAME").strip()
    password = profile_value("PASSWORD")
    if profile == 1 and not name:
        name = default_name
    if not name:
        raise RuntimeError(f"没有配置{role}账号 {profile} 的名称")
    if bool(username) != bool(password):
        raise RuntimeError(f"{role}账号 {profile} 的账号和密码必须成对设置")
    if headless and not username:
        raise RuntimeError(f"无头执行缺少{role}账号 {profile} 的凭据")
    return RoleAccount(profile, name, Credentials(username, password))


def configured_client_accounts(local_config: dict[str, str]) -> list[ClientAccount]:
    groups: dict[int, dict[str, str]] = {}
    for key in set(local_config) | set(os.environ):
        match = CLIENT_PROFILE_KEY.fullmatch(key)
        if match is None:
            continue
        profile = int(match.group(1))
        groups.setdefault(profile, {})[match.group(2)] = configured_value(key, local_config).strip()

    accounts: list[ClientAccount] = []
    for profile, values in sorted(groups.items()):
        customer = values.get("CUSTOMER", "")
        username = values.get("USERNAME", "")
        password = values.get("PASSWORD", "")
        if not customer and not username and not password:
            continue
        if not customer or not username or not password:
            raise RuntimeError(f"客户端账号 {profile} 的客户名称、账号和密码必须同时配置")
        accounts.append(ClientAccount(profile, customer, Credentials(username, password)))

    if not accounts:
        legacy = credentials("CLIENT", "客户端", False, local_config)
        accounts.append(ClientAccount(1, CUSTOMER, legacy))
    return accounts


def choose_client_account(
    local_config: dict[str, str],
    headless: bool,
    requested_profile: int | None = None,
) -> ClientAccount:
    accounts = configured_client_accounts(local_config)
    selected_profile = str(requested_profile) if requested_profile is not None else os.getenv(
        "TMS_CLIENT_PROFILE", ""
    ).strip()
    if requested_profile is not None or headless or selected_profile:
        if selected_profile:
            try:
                profile = int(selected_profile)
            except ValueError as error:
                raise RuntimeError("TMS_CLIENT_PROFILE 必须是客户端账号序号") from error
            selected = next((account for account in accounts if account.profile == profile), None)
            if selected is None:
                raise RuntimeError(f"没有配置客户端账号 {profile}")
        elif len(accounts) == 1:
            selected = accounts[0]
        else:
            raise RuntimeError("无头模式存在多个客户端账号时必须设置 TMS_CLIENT_PROFILE")
        if headless and not selected.credentials.username:
            raise RuntimeError("无头模式不能使用未配置凭据的客户端账号")
        return selected

    print("请选择本次下单客户：", flush=True)
    for position, account in enumerate(accounts, 1):
        mode = "自动登录" if account.credentials.username else "浏览器手工登录"
        print(f"  {position}. {account.customer}（{mode}）", flush=True)
    manual_position = len(accounts) + 1
    print(f"  {manual_position}. 其他客户（浏览器手工登录）", flush=True)
    while True:
        choice = input(f"请输入序号 [1-{manual_position}]：").strip()
        if choice.isdigit() and 1 <= int(choice) <= manual_position:
            break
        print("输入无效，请重新选择。", flush=True)
    if int(choice) <= len(accounts):
        return accounts[int(choice) - 1]
    customer = input("请输入该客户端账号绑定的客户公司全称：").strip()
    if not customer:
        raise RuntimeError("客户公司名称不能为空")
    return ClientAccount(0, customer, Credentials("", ""))


@contextmanager
def execution_lock(reference: str) -> Iterator[None]:
    """按客户参考号加本机跨进程锁。"""
    key = sha256(reference.strip().upper().encode("utf-8")).hexdigest()
    path = Path(tempfile.gettempdir()) / f"tms-order-{key}.lock"
    lock = path.open("a+b")
    acquired = False
    try:
        # Windows 可以锁定空文件中的字节区域，无需在加锁前读写锁文件。
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            raise RuntimeError(f"本机已有流程正在处理订单 {reference}，已阻止同一订单并发执行") from None
        yield
    finally:
        try:
            if acquired and os.name == "nt":
                lock.seek(0)
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            elif acquired:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()


@contextmanager
def role_context(browser: Browser, settings: Settings, role: str) -> Iterator[Page]:
    context: BrowserContext | None = None
    trace_started = False
    try:
        context = browser.new_context(viewport={"width": 1540, "height": 1040})
        context.set_default_timeout(settings.timeout_ms)
        context.tracing.start(screenshots=True, snapshots=True, sources=True)
        trace_started = True
        yield context.new_page()
        context.tracing.stop()
        trace_started = False
    except Exception:
        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        safe_role = re.sub(r"[^A-Za-z0-9_-]+", "-", role).strip("-") or "role"
        if context is not None:
            pages = context.pages
            if pages:
                try:
                    pages[0].screenshot(
                        path=ARTIFACTS_DIR / f"screenshot-{safe_role}-{timestamp}.png", full_page=True
                    )
                except Exception:
                    print(f"{role}失败截图保存失败", flush=True)
            if trace_started:
                try:
                    context.tracing.stop(path=ARTIFACTS_DIR / f"trace-{safe_role}-{timestamp}.zip")
                    trace_started = False
                except Exception:
                    print(f"{role} trace.zip 保存失败", flush=True)
        print(f"失败证据目录：{ARTIFACTS_DIR}", flush=True)
        raise
    finally:
        if context is not None:
            if trace_started:
                try:
                    context.tracing.stop()
                except Exception:
                    pass
            context.close()


def run_check(browser: Browser, settings: Settings) -> None:
    with role_context(browser, settings, "安全检查") as page:
        page.goto(settings.base_url, wait_until="domcontentloaded", timeout=settings.timeout_ms)
        print(f"[检查通过] 浏览器可用，已访问 {urlsplit(settings.base_url).scheme}://{urlsplit(settings.base_url).netloc}", flush=True)
        print("安全检查未登录、未提交任何业务数据。", flush=True)


EXCEPTION_PATH = "/order/exceptionorder"
EXCEPTION_PLATFORM_PAGE = "/order/exception-orders"
EXCEPTION_CLIENT_PAGE = "/client-portal/exception-orders"


def choose_first_empty(flow: TmsFlow, form: Locator, label: str) -> None:
    expect(form).to_be_visible(timeout=flow.settings.timeout_ms)
    control = flow.form_item(form, label).locator(".ant-select")
    selected = control.locator(".ant-select-selection-item")
    if any(value.strip() for value in selected.all_inner_texts()):
        return
    combo = control.get_by_role("combobox")
    expect(combo).to_be_enabled(timeout=flow.settings.timeout_ms)
    control.locator(".ant-select-selector").click()
    popup_id = combo.get_attribute("aria-controls")
    popup = flow.page.locator(".ant-select-dropdown:visible").filter(
        has=flow.page.locator(f'[role="listbox"][id="{popup_id}"]'),
    )
    popup.locator(OPTION_ITEMS).first.click(timeout=flow.settings.timeout_ms)
    expect(selected).to_have_text(re.compile(r"\S"), timeout=flow.settings.timeout_ms)


def save_exception(
    flow: TmsFlow, form: Locator, path: str, method: str, button: str,
    label: str, status: str, previous: dict | None = None,
) -> dict:
    try:
        with flow.page.expect_response(
            lambda r: r.request.method == method and urlsplit(r.url).path.endswith(path)
            and (previous is None or str((r.request.post_data_json or {}).get("id")) == str(previous["id"])),
            timeout=flow.settings.timeout_ms,
        ) as saved:
            flow.click_text(form, "button", button, f"{label}缺少提交按钮")
    except (AssertionError, PlaywrightTimeoutError) as error:
        raise UncertainSubmissionError(f"{label}结果待核对，请勿重复提交") from error
    from supplier_reconciliation_playwright import result_of

    record = result_of(saved.value, label)
    if record.get("status") != status or (previous is not None and (
        str(record.get("id")) != str(previous["id"])
        or int(record.get("version") or 0) <= int(previous["version"])
    )):
        raise UncertainSubmissionError(f"{label}的异常单或状态无法核对")
    expect(form).to_be_hidden(timeout=flow.settings.timeout_ms)
    return record


def exception_row(flow: TmsFlow, path: str, record: dict) -> Locator:
    flow.open(path)
    code = record["exceptionNo"]
    search = flow.page.get_by_role("textbox", name="异常单号", exact=True)
    search.fill(code)
    search_button = flow.page.locator("button.table-query-submit-btn:visible:not(.ant-btn-loading)")
    search_button.click(timeout=flow.settings.timeout_ms)
    row = flow.page.locator(f'tbody tr[data-row-key="{record["id"]}"]').filter(
        has=flow.page.get_by_text(code, exact=True),
    )
    expect(row).to_have_count(1, timeout=flow.settings.timeout_ms)
    return row


def process_exception(flow: TmsFlow, record: dict, status: str, status_name: str, fields: dict[str, str]) -> dict:
    code = record["exceptionNo"]
    row = exception_row(flow, EXCEPTION_PLATFORM_PAGE, record)
    row.get_by_role("button", name="处理", exact=True).click()
    form = flow.page.get_by_role("dialog", name="处理订单异常", exact=True)
    expect(form.get_by_text(re.compile(re.escape(code))).first).to_be_visible(timeout=flow.settings.timeout_ms)
    choose_first_empty(flow, form, "跟进人")
    status_label = "处理后状态"
    if first_visible(form.get_by_text(status_label, exact=True)) is None:
        status_label = "处理状态"
    selection = flow.form_item(form, status_label).locator(".ant-select-selection-item")
    selected = first_visible(selection)
    if selected is None or normalize(selected.inner_text()) != normalize(status_name):
        flow.choose(form, status_label, status_name)
    for field, value in fields.items():
        flow.fill(flow.form_item(form, field), "textarea", value, field)
    return save_exception(
        flow, form, f'{EXCEPTION_PATH}/{record["id"]}/process', "PUT",
        "保存处理记录", f"{code} {status_name}", status, record,
    )


def run_exception_flow(
    supplier: SupplierAcceptFlow, platform: TmsFlow, client: TmsFlow,
    service_code: str, service_number: str, supplier_name: str, order_code: str,
) -> None:
    from order_fulfillment_playwright import open_row_action, upload_test_pdf

    row = supplier.find_service_row(service_code, service_number, supplier_name)
    service_id = row.get_attribute("data-row-key")
    if not service_id or not service_id.isdigit():
        raise AssertionError(f"{service_number} 无法核对服务单 ID")
    form = open_row_action(supplier, row, "上报异常", dialog_name="上报异常事件")
    service = supplier.form_item(form, "关联服务单").locator(".ant-select-selection-item")
    expect(service).to_contain_text(service_number, timeout=supplier.settings.timeout_ms)
    choose_first_empty(supplier, form, "异常类型")
    stage = "未提柜" if service_code == "FF" else "服务执行中"
    supplier.choose(form, "当前服务阶段", stage)
    description = f"自动化测试：{SERVICE_CODES[service_code]}服务单 {service_number} 接单后协同处理"
    for label, value in (
        ("异常描述", description),
        ("建议处理方案", "请平台核实异常并协调客户确认后续安排。"),
        ("预计费用影响", "暂未产生额外费用，后续以实际核对为准。"),
    ):
        supplier.fill(supplier.form_item(form, label), "textarea", value, label)
    affected_bills = supplier.form_item(form, "受影响提单").locator(".ant-select")
    if not affected_bills.get_by_role("combobox").is_disabled():
        choose_first_empty(supplier, form, "受影响提单")
        # 点击表单内的其他字段收起下拉框，避免 Escape 关闭整个弹窗。
        supplier.form_item(form, "异常描述").locator("textarea").click(timeout=supplier.settings.timeout_ms)
    upload_test_pdf(supplier, supplier.form_item(form, "附件"), "异常附件", service_number, "EXCEPTION")
    created = save_exception(supplier, form, EXCEPTION_PATH, "POST", "提交给平台", f"{service_number} 上报异常", "pending")
    context = created.get("context") or {}
    if (str(context.get("serviceOrderId")) != service_id or context.get("serviceNo") != service_number
        or context.get("orderNo") != order_code or context.get("serviceCode") != service_code
        or created.get("source") != "supplier"
        or not created.get("exceptionNo") or not str(created.get("id", "")).isdigit()):
        raise UncertainSubmissionError(f"{service_number} 上报回执无法关联到本次订单")

    code = created["exceptionNo"]
    supplier.logger.log(f"{service_number} 已上报异常 {code}")
    accepted = process_exception(platform, created, "processing", "处理中", {"处理方案": "已受理，准备请客户核对。"})
    waiting = process_exception(platform, accepted, "awaiting_confirmation", "待客户确认", {
        "处理方案": "请客户核对本次测试异常并反馈给平台。",
        "对客异常说明": description,
    })
    platform.logger.log(f"{code} 已转客户端")
    row = exception_row(client, EXCEPTION_CLIENT_PAGE, waiting)
    row.get_by_role("button", name="详情", exact=True).click()
    detail = client.page.get_by_role("dialog", name="异常事件详情", exact=True)
    client.click_text(detail, "button", "反馈意见", f"{code} 缺少客户反馈入口")
    form = client.page.get_by_role("dialog", name="反馈处理意见", exact=True)
    client.fill(form, "textarea", f"{code} 已核对，请平台关闭本次测试异常。", "反馈意见")
    returned = save_exception(
        client, form, f'{EXCEPTION_PATH}/{waiting["id"]}/feedback', "POST",
        "提交反馈", f"{code} 客户反馈", "processing", waiting,
    )
    client.logger.log(f"{code} 已转回平台")
    process_exception(platform, returned, "resolved", "已解决", {"处理结果": "客户已反馈，平台确认结案。"})
    platform.logger.log(f"{code} 已由平台关闭")


def run_execute(
    browser: Browser,
    settings: Settings,
    local_config: dict[str, str],
    client_profile: int,
    platform_profile: int,
    supplier_profile: int,
    *,
    fulfill: bool = False,
    reconcile: Callable[[TmsFlow, SupplierAcceptFlow, dict[str, str], str, dict[str, date]], None] | None = None,
) -> None:
    platform_account = choose_role_account(
        "PLATFORM", "平台端", "平台管理员", platform_profile, settings.headless, local_config
    )
    supplier_account = choose_role_account(
        "SUPPLIER", "供应商端", SUPPLIER, supplier_profile, settings.headless, local_config
    )
    print(f"本次平台端：{platform_account.name}（账号配置 {platform_account.profile}）", flush=True)
    print(f"本次供应商：{supplier_account.name}（账号配置 {supplier_account.profile}）", flush=True)
    logger = StepLogger()
    container_no = make_container() if fulfill else None
    with role_context(browser, settings, "客户端") as client_page, ExitStack() as retained:
        order_code, reference = run_create_order(
            browser, settings, local_config, logger, client_profile=client_profile,
            client_page=client_page, container_no=container_no, order_scope=retained,
        )
        platform_page = retained.enter_context(role_context(browser, settings, "平台端"))
        platform = PlatformDispatchFlow(platform_page, settings, logger)
        platform.sign_in(platform_account.credentials, "平台端", "/order/order")
        service_orders = platform.dispatch(reference, order_code, supplier_account.name)

        if fulfill and reconcile is not None:
            from supplier_reconciliation_playwright import collect_bills, open_pending_sources

            platform.logger.log(f"{order_code} 接单前归集已符合条件的供应商对账数据")
            open_pending_sources(platform)
            collect_bills(platform)

        with role_context(browser, settings, "供应商端") as page:
            supplier = SupplierAcceptFlow(page, settings, logger)
            supplier.sign_in(
                supplier_account.credentials,
                "供应商端",
                "/supplier-portal/my-supplier",
                company=supplier_account.name,
                company_selector=".my-supplier-card .ant-card-head-title",
            )
            supplier.accept_all(service_orders, supplier_account.name)
            from order_fulfillment_playwright import release_space

            ocean_number = service_orders["FF"]
            ocean_row = supplier.find_service_row("FF", ocean_number, supplier_account.name)
            release_space(supplier, ocean_row, ocean_number, reference)
            client = TmsFlow(client_page, settings, logger)
            for service_code in SERVICE_CODES:
                run_exception_flow(
                    supplier, platform, client, service_code, service_orders[service_code],
                    supplier_account.name, order_code,
                )
            if container_no is not None:
                from order_fulfillment_playwright import run_fulfillment
                from supplier_reconciliation_playwright import maintain_business_dates

                run_fulfillment(
                    supplier, client_page, order_code, reference, service_orders, supplier_account.name, container_no,
                    space_released=True,
                )
                supplier_id, service_dates = maintain_business_dates(
                    platform, order_code, service_orders, supplier_account.name,
                )
                if reconcile is not None:
                    reconcile(platform, supplier, service_orders, supplier_id, service_dates)

    print(f"流程完成：{order_code} / {reference}", flush=True)


def parse_args(*, default_fulfill: bool = False, reconcile: bool = False) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "默认完成放舱后三类服务异常流转、三端履约、供应商对账、平台审批、调增调减和后置费用；--check 仅检查浏览器。"
            if reconcile
            else "默认完成下单、派单、接单、海运放舱、三类服务异常流转、后续履约及实际业务日期维护；--check 仅检查浏览器。"
            if default_fulfill
            else "默认创建订单、派单、供应商接单、海运放舱并完成三类服务的异常流转；--check 仅检查浏览器。"
        )
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="安全检查：只访问 base URL，不提交数据")
    mode.add_argument(
        "--fulfill", action="store_true",
        help="完成三项服务履约、供应商对账提交及平台审批" if reconcile else "下单、派单、接单后完成海运、报关和清关并填写实际业务日期",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="高风险：真实创建三服务订单、派单，并由供应商接收三张服务单",
    )
    parser.add_argument("--headless", action="store_true", help="使用无头浏览器；此模式要求三个角色都提供环境变量凭据")
    parser.add_argument("--base-url", help="TMS base URL；也可使用 TMS_BASE_URL 环境变量")
    parser.add_argument("--timeout", type=float, default=15.0, help="普通页面等待秒数，默认 15")
    parser.add_argument("--slow-mo", type=int, default=0, help="每个 Playwright 操作额外延迟毫秒数，默认 0")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0")
    if args.slow_mo < 0:
        parser.error("--slow-mo 不能小于 0")
    if not (args.check or args.fulfill or args.execute):
        args.fulfill = default_fulfill
        args.execute = not default_fulfill
    return args


def main(
    client_profile: int, platform_profile: int, supplier_profile: int, *, default_fulfill: bool = False,
    reconcile: Callable[[TmsFlow, SupplierAcceptFlow, dict[str, str], str, dict[str, date]], None] | None = None,
) -> None:
    args = parse_args(default_fulfill=default_fulfill, reconcile=reconcile is not None)
    local_config = load_local_config()
    base_url = (args.base_url or configured_value("TMS_BASE_URL", local_config)).strip().rstrip("/")
    if not base_url:
        raise RuntimeError("请在 TMS_UI/.env.local 配置 TMS_BASE_URL，或通过环境变量、--base-url 提供地址")
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise RuntimeError("TMS base URL 必须是无内嵌凭据的有效 HTTP(S) 地址")
    settings = Settings(base_url, args.headless, int(args.timeout * 1000), args.slow_mo)

    with sync_playwright() as playwright:
        browser: Browser | None = None
        try:
            browser = playwright.chromium.launch(headless=settings.headless, slow_mo=settings.slow_mo)
            if args.execute or args.fulfill:
                print("将创建订单、派单并接单。" + ("接单后继续履约。" if args.fulfill else ""), flush=True)
                run_execute(
                    browser,
                    settings,
                    local_config,
                    client_profile,
                    platform_profile,
                    supplier_profile,
                    fulfill=args.fulfill,
                    reconcile=reconcile,
                )
            else:
                run_check(browser, settings)
        except UncertainSubmissionError as error:
            print(f"[结果不确定，已停止] {error}", flush=True)
            raise
        finally:
            if browser is not None:
                browser.close()


if __name__ == "__main__":
    # 【完整三端流程】客户端创建订单 → 平台端派单 → 供应商接单 → 海运确认放舱 → 三类服务分别上报异常 → 客户反馈 → 平台结案。
    # 在 PyCharm 的脚本参数中加入 --fulfill，接单后继续完成三项服务并填写实际业务日期。
    # 客户端：1 = 小番薯公司，2 = 小番薯子公司
    # 平台端：1 = 李朋，2 = 管理员
    # 供应商：1 = 浙江酷普家居有限公司，2 = 浙江梦晨家纺有限公司
    main(
        client_profile=1,
        platform_profile=1,
        supplier_profile=3,
    )
