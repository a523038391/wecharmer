"""TMS 三端订单链路的本地 Playwright 同步脚本。

环境变量：TMS_BASE_URL，以及 TMS_CLIENT_USERNAME/PASSWORD、
TMS_PLATFORM_USERNAME/PASSWORD、TMS_SUPPLIER_USERNAME/PASSWORD。密码只允许通过
环境变量传入，脚本不会打印密码。账号密码均缺失时，有界面模式允许在独立页面手工登录；
无头模式必须提供对应角色的完整凭据。

安全检查（默认，不写入数据）：
    python TMS_UI/create_order_dispatch_playwright.py --check
完整执行（高风险，会创建订单、派单并由供应商接单）：
    python TMS_UI/create_order_dispatch_playwright.py --execute
无头完整执行：
    python TMS_UI/create_order_dispatch_playwright.py --execute --headless

只有显式传入 --execute 才会写入业务数据。提交结果无法确定时脚本立即停止，禁止自动
重试；请按输出的客户参考号、订单号或服务单号在 TMS 中人工核对。
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import re
from secrets import randbelow
import tempfile
from typing import Iterator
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
MODAL = ".ant-modal-content"
DETAIL = ".order-detail-modal .ant-modal-content, .ant-modal-content.order-detail-modal, .ant-drawer-content"
ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"


class UncertainSubmissionError(RuntimeError):
    """写操作已触发，但页面未能确定服务端最终结果。"""


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str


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
        by_role = root.get_by_role(role, name=text, exact=True)
        target = first_visible(by_role)
        if target is None:
            target = exact_visible(root, "a, button, label, .ant-dropdown-menu-item, .ant-menu-item", text)
        if target is None:
            raise AssertionError(message)
        target.click(timeout=self.settings.timeout_ms)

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
                target_path,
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
            if heading is not None and normalize(heading.inner_text()).rstrip(":：") == normalize(label):
                return item
        raise AssertionError(f"缺少表单字段「{label}」")

    def fill(self, root: Locator, selector: str, value: str, label: str) -> Locator:
        field = require_visible(root.locator(selector), f"缺少可见输入框「{label}」", self.settings.timeout_ms)
        if not field.is_enabled():
            raise AssertionError(f"「{label}」不可编辑")
        field.fill(value)
        expect(field).to_have_value(value, timeout=self.settings.timeout_ms)
        return field

    def _option(self, choice: str, root: Locator | None = None) -> Locator | None:
        scope: Page | Locator = root or self.page
        by_role = scope.get_by_role("option", name=choice, exact=True)
        target = first_visible(by_role)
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
        field = self.fill(self.form_item(section, label), ".ant-picker input", value, label)
        field.press("Enter")
        field.press("Tab")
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
    def create_order(self, reference: str, business_day: date) -> str:
        self.logger.log("在客户端「我的订单」打开下单表单")
        self.open("/client-portal/order")
        self.click_text(self.page, "button", "下单", "客户端未出现下单入口，请检查账号权限")
        modal = require_visible(self.page.locator(MODAL), "客户端下单弹窗未打开", self.settings.timeout_ms)
        self._fill_order(modal, reference, business_day)
        self._add_attachments(modal, reference)
        return self._submit(modal, reference)

    def _fill_order(self, modal: Locator, reference: str, business_day: date) -> None:
        self.logger.log(f"核对客户「{CUSTOMER}」，填写参考号并选择三项服务")
        customer = self.section(modal, "客户信息")
        customer_item = self.form_item(customer, "客户")
        expect(customer_item.locator(".ant-select-disabled .ant-select-selection-item")).to_contain_text(CUSTOMER)
        self.fill(self.form_item(customer, "客户参考号"), "input", reference, "客户参考号")
        for service in SERVICES:
            checkbox = modal.get_by_role("checkbox", name=service, exact=True)
            require_visible(checkbox, f"无法找到「{service}」复选框", self.settings.timeout_ms).check()
        selected = modal.locator("label.ant-checkbox-wrapper").filter(
            has=modal.locator("input[type='checkbox']:checked")
        )
        if sorted(normalize(text) for text in selected.all_inner_texts()) != sorted(SERVICES):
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

        clearance = self.section(modal, "清关委托信息")
        self.choose(clearance, "目的国家 / 地区", "美国")
        self.choose(clearance, "清关口岸", f"{DISCHARGE_PORT[0]} · {DISCHARGE_PORT[1]}", search=DISCHARGE_PORT[0])
        self.fill(clearance, 'input[aria-label="集装箱号"]', make_container(), "集装箱号")
        radio = require_visible(
            clearance.get_by_role("radio", name=CLEARANCE_SERVICE, exact=True),
            f"缺少清关服务「{CLEARANCE_SERVICE}」",
            self.settings.timeout_ms,
        )
        radio.check()
        expect(radio).to_be_checked()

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
        if CUSTOMER not in row.inner_text():
            raise AssertionError(f"订单客户与「{CUSTOMER}」不一致")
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
    def dispatch(self, reference: str, order_code: str) -> dict[str, str]:
        self.logger.log(f"平台端按订单号 {order_code} 查询并核对客户参考号")
        self.open("/order/order")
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
        order_id = row.get_attribute("data-row-key") or ""
        if not order_id.isdigit():
            raise AssertionError(f"订单 {order_code} 缺少可核验的行标识")

        dialog = self._open_dispatch(row)
        expect(dialog).to_contain_text(order_code)
        expect(dialog).to_contain_text(reference)
        self._prepare_dispatch(dialog)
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
            raise UncertainSubmissionError(
                f"派单结果不确定。请按订单 {order_code} / {reference} 核对，禁止重复确认派单"
            ) from error
        try:
            return self._verify_dispatch(order_id, order_code, reference)
        except AssertionError as error:
            raise UncertainSubmissionError(
                f"派单窗口已关闭但回读校验失败。请按订单 {order_code} / {reference} 核对，禁止重复派单：{error}"
            ) from error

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
        row = dialog.locator("tbody tr[data-row-key]").filter(
            has=dialog.locator(f'input[type="checkbox"][aria-label="{service}"]')
        ).first
        return require_visible(row, f"未找到「{service}」的派单行", self.settings.timeout_ms)

    def _prepare_dispatch(self, dialog: Locator) -> None:
        self.logger.log("勾选订舱/海运、报关和清关三项派单行")
        for service in SERVICES:
            row = self._dispatch_row(dialog, service)
            checkbox = row.locator(f'input[type="checkbox"][aria-label="{service}"]')
            if not checkbox.is_enabled():
                raise AssertionError(f"「{service}」当前不可派单")
            checkbox.check()
            expect(checkbox).to_be_checked()
        self.logger.log("海运选择临时外采，三项服务均选择浙江酷普家居有限公司")
        self._choose_dispatch(dialog, SERVICES[0], "临时外采", capacity=True)
        for service in SERVICES:
            self._choose_dispatch(dialog, service, SUPPLIER)
        expect(dialog.get_by_role("button", name="确认派单", exact=True)).to_be_enabled()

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
        option = self._option(choice, self.page.locator(f"#{popup_id}")) if popup_id else None
        if option is None:
            option = self._option(choice)
        if option is None:
            raise AssertionError(f"「{service}」无法选中「{choice}」")
        option.click()
        expect(control.locator(".ant-select-selection-item")).to_contain_text(choice)
        self.logger.log(f"「{service}」已选中「{choice}」")

    def _verify_dispatch(self, order_id: str, order_code: str, reference: str) -> dict[str, str]:
        self.logger.log(f"核对订单 {order_code} 服务中状态及三张不同服务单")
        row = self.page.locator(".order-list-table tbody tr[data-row-key]").filter(has_text=reference).filter(
            has_text=order_code
        ).first
        expect(row).to_contain_text("服务中", timeout=24_000)
        detail_link = first_visible(row.get_by_text("详情", exact=True))
        if detail_link is None:
            raise AssertionError("派单后订单行缺少详情入口")
        detail_link.click()
        detail = require_visible(self.page.locator(DETAIL), "订单详情未出现", self.settings.timeout_ms)
        expect(detail).to_contain_text(order_code)
        suffix = f"/order/order/{order_id}"
        try:
            self.page.wait_for_function(
                "suffix => performance.getEntriesByType('resource').some(e => new URL(e.name).pathname.endsWith(suffix))",
                suffix,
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
        expected = {code: SUPPLIER for code in SERVICE_CODES}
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
    def accept_all(self, service_orders: dict[str, str]) -> None:
        if set(service_orders) != set(SUPPLIER_STAGES) or len(set(service_orders.values())) != 3:
            raise AssertionError("接单前必须取得三张不同服务单")
        for code, next_stage in SUPPLIER_STAGES.items():
            self._accept_one(code, service_orders[code], next_stage)
        print("[断言通过] 浙江酷普已接收三单：海运待订舱，报关和清关待申报", flush=True)

    def _accept_one(self, code: str, number: str, next_stage: str) -> None:
        self.logger.log(f"供应商查询并接单 {SERVICE_CODES[code]}：{number}")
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
        row = require_visible(self._service_row(number), f"浙江酷普列表未找到服务单 {number}", 15_000)
        row.get_by_text(number, exact=True).click()
        detail = require_visible(self._service_panel(number), f"详情未显示服务单 {number}", 15_000)
        expect(detail).to_contain_text(SUPPLIER)
        if self._has_status(detail, next_stage):
            self.logger.log(f"服务单 {number} 已处于{next_stage}")
            return
        if not self._has_status(detail, "待接单"):
            raise AssertionError(f"服务单 {number} 当前不在待接单状态")
        self.click_text(detail, "button", "接单", f"服务单 {number} 没有接单按钮")
        confirm = self.page.locator(".ant-popover, .ant-modal-confirm").filter(has_text="确认接单")
        popup = require_visible(confirm, f"服务单 {number} 没有出现确认接单提示", self.settings.timeout_ms)
        button = first_visible(popup.get_by_role("button", name=re.compile("确定|确认")))
        if button is None:
            raise AssertionError(f"服务单 {number} 的确认接单按钮不存在")
        button.click()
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

    def _service_row(self, number: str) -> Locator:
        return self.page.locator("tbody tr[data-row-key]").filter(has=self.page.get_by_text(number, exact=True)).first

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


def credentials(prefix: str, role: str, headless: bool) -> Credentials:
    username = os.getenv(f"TMS_{prefix}_USERNAME", "").strip()
    password = os.getenv(f"TMS_{prefix}_PASSWORD", "")
    if bool(username) != bool(password):
        raise RuntimeError(f"{role}的账号和密码环境变量必须成对设置")
    if headless and not username:
        raise RuntimeError(
            f"无头执行必须设置 TMS_{prefix}_USERNAME 和 TMS_{prefix}_PASSWORD；密码不支持命令行参数"
        )
    return Credentials(username, password)


@contextmanager
def execution_lock() -> Iterator[None]:
    """在系统临时目录加跨进程锁，防止本机并发重复写入。"""
    path = Path(tempfile.gettempdir()) / "tms-create-order-dispatch-playwright.lock"
    lock = path.open("a+b")
    acquired = False
    try:
        lock.seek(0)
        if lock.read(1) != b"1":
            lock.seek(0)
            lock.write(b"1")
            lock.flush()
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
            raise RuntimeError("本机已有一条 TMS 创建订单流程正在运行，已阻止并发执行") from None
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
        if context is not None:
            pages = context.pages
            if pages:
                try:
                    pages[-1].screenshot(path=ARTIFACTS_DIR / "screenshot.png", full_page=True)
                except Exception:
                    print(f"{role}失败截图保存失败", flush=True)
            if trace_started:
                try:
                    context.tracing.stop(path=ARTIFACTS_DIR / "trace.zip")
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
        print("安全检查未登录、未提交任何业务数据。完整写入流程必须显式使用 --execute。", flush=True)


def run_execute(browser: Browser, settings: Settings) -> None:
    client_credentials = credentials("CLIENT", "客户端", settings.headless)
    platform_credentials = credentials("PLATFORM", "平台端", settings.headless)
    supplier_credentials = credentials("SUPPLIER", "供应商端", settings.headless)
    logger = StepLogger()
    business_day = datetime.now(BEIJING_TIME).date()
    reference = make_reference(business_day)
    print(f"本次唯一客户参考号：{reference}", flush=True)

    with role_context(browser, settings, "客户端") as page:
        client = ClientOrderFlow(page, settings, logger)
        client.sign_in(
            client_credentials,
            "客户端",
            "/client-portal/my-customer",
            company=CUSTOMER,
            company_selector=".my-customer-card .ant-card-head-title",
        )
        order_code = client.create_order(reference, business_day)

    with role_context(browser, settings, "平台端") as page:
        platform = PlatformDispatchFlow(page, settings, logger)
        platform.sign_in(platform_credentials, "平台端", "/order/order")
        service_orders = platform.dispatch(reference, order_code)

    with role_context(browser, settings, "供应商端") as page:
        supplier = SupplierAcceptFlow(page, settings, logger)
        supplier.sign_in(
            supplier_credentials,
            "供应商端",
            "/supplier-portal/my-supplier",
            company=SUPPLIER,
            company_selector=".my-supplier-card .ant-card-head-title",
        )
        supplier.accept_all(service_orders)

    print(f"流程完成：{order_code} / {reference}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="默认仅检查浏览器；--execute 会真实创建订单、派单并由供应商接单。"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="安全检查（默认）：只访问 base URL，不提交数据")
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
    return args


def main() -> None:
    args = parse_args()
    base_url = (args.base_url or os.getenv("TMS_BASE_URL", "")).strip().rstrip("/")
    if not base_url:
        raise RuntimeError("请通过 TMS_BASE_URL 环境变量或 --base-url 提供 TMS 地址，不设生产地址默认值")
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise RuntimeError("TMS base URL 必须是无内嵌凭据的有效 HTTP(S) 地址")
    settings = Settings(base_url, args.headless, int(args.timeout * 1000), args.slow_mo)

    with sync_playwright() as playwright:
        browser: Browser | None = None
        try:
            browser = playwright.chromium.launch(headless=settings.headless, slow_mo=settings.slow_mo)
            if args.execute:
                print("已显式启用 --execute：将创建订单、派单并接单。", flush=True)
                with execution_lock():
                    run_execute(browser, settings)
            else:
                run_check(browser, settings)
        except UncertainSubmissionError as error:
            print(f"[结果不确定，已停止] {error}", flush=True)
            raise
        finally:
            if browser is not None:
                browser.close()


if __name__ == "__main__":
    main()