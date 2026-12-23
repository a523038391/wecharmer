"""完成三服务订单履约后，在平台端维护供应商对账的实际业务日期。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from random import randint, sample
import re
import tempfile
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Response, TimeoutError as PlaywrightTimeoutError, expect

from create_order_dispatch_playwright import (
    BEIJING_TIME,
    OPEN_OPTIONS,
    SERVICE_CODES,
    TmsFlow,
    UncertainSubmissionError,
    main as run_order_flow,
    require_visible,
    write_fixture,
)


RECONCILIATION_PAGE = "/finance/reconciliation"
SUPPLIER_BILLS_PAGE = "/supplier-portal/billing/reconciliations"
PLATFORM_APPROVALS_PAGE = "/workplace/approvals"
BILL_PATH = "/finance/supplierreconciliation"
SOURCES_PATH = f"{BILL_PATH}/sources"
DATES_PATH = "/order/supplierexpense/businessdates"
ENTRY_NODE_LABELS = {
    "actualSailingDate": "实际开船日",
    "actualArrivalDate": "实际到港（卸货港）",
    "actualDischargeDate": "实际到港（卸货港）",
    "actualDeliveryDate": "实际交货（交货地）",
}
CYCLE_NAMES = {"cash": "票结", "weekly": "周结", "monthly": "月结"}


def business_date(cycle: str, today: date, *, week_offset: int | str | None = None) -> date:
    if cycle == "cash":
        return today
    if cycle == "weekly":
        days_back = 7 if str(week_offset) in {"0", "本周"} else 14
        return today - timedelta(days=today.weekday() + days_back)
    if cycle == "monthly":
        return (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    raise ValueError(f"无法识别供应商结算方式：{cycle or '空'}")


def result_of(response: Response, action: str) -> dict:
    data = response.json()
    status = data.get("status")
    if not response.ok or status is False or type(status) is int and status != 200:
        detail = data.get("errorMessage") or data.get("message") or response.status
        raise RuntimeError(f"{action}失败：{detail}")
    result = data.get("result")
    if not isinstance(result, dict):
        raise ValueError(f"{action}响应缺少结果对象")
    return result


def find_pending_source(flow: TmsFlow, service_number: str) -> tuple[dict, Locator]:
    search = flow.page.get_by_role("textbox", name="服务单号", exact=True)
    expect(search).to_be_visible(timeout=flow.settings.timeout_ms)
    search.fill(service_number)
    deadline = monotonic() + max(flow.settings.timeout_ms / 1000, 20)

    def matches(response: Response) -> bool:
        url = urlsplit(response.url)
        return (
            response.request.method == "GET"
            and url.path.endswith(SOURCES_PATH)
            and parse_qs(url.query).get("serviceOrderCode") == [service_number]
        )

    permission_error = None
    while (remaining := deadline - monotonic()) > 0:
        try:
            with flow.page.expect_response(matches, timeout=min(flow.settings.timeout_ms, remaining * 1000)) as pending:
                search.press("Enter")
        except PlaywrightTimeoutError:
            if permission_error is not None:
                raise permission_error
            raise
        response = pending.value
        if response.status == 520 and response.json().get("errorMessage") == "读取业务端权限失败":
            permission_error = RuntimeError(f"查询待入账服务单 {service_number} 失败：读取业务端权限失败（HTTP 520）")
            flow.page.wait_for_timeout(1000)
            continue
        permission_error = None
        result = result_of(response, f"查询待入账服务单 {service_number}")
        matches_for_order = [
            item for item in result.get("items", [])
            if item.get("serviceOrderCode") == service_number
            and item.get("sourceType") == "first"
            and str(item.get("originalReconciliationId") or 0) == "0"
        ]
        if matches_for_order:
            if len(matches_for_order) != 1:
                raise AssertionError(f"{service_number} 存在多条首次结算记录")
            row = flow.page.locator("tbody tr[data-row-key]").filter(
                has=flow.page.get_by_text(service_number, exact=True),
            ).filter(has=flow.page.get_by_text("首次结算", exact=True))
            expect(row).to_have_count(1, timeout=flow.settings.timeout_ms)
            return matches_for_order[0], row
        flow.page.wait_for_timeout(500)
    if permission_error is not None:
        raise permission_error
    raise AssertionError(f"{service_number} 未生成可维护日期的待入账记录")


def choose_day(flow: TmsFlow, field: Locator, day: date) -> None:
    field.click()
    panel = require_visible(
        flow.page.locator(".ant-picker-dropdown:visible:not(.ant-picker-dropdown-hidden):not([class*='-leave'])"),
        "实际业务日期日历未打开", flow.settings.timeout_ms,
    )
    first_day = panel.locator(".ant-picker-cell-in-view[title]").first
    displayed = date.fromisoformat(first_day.get_attribute("title") or "")
    month_delta = (day.year - displayed.year) * 12 + day.month - displayed.month
    direction = "prev" if month_delta < 0 else "next"
    years, months = divmod(abs(month_delta), 12)
    for _ in range(years):
        panel.locator(f".ant-picker-header-super-{direction}-btn").click()
    for _ in range(months):
        panel.locator(f".ant-picker-header-{direction}-btn").click()
    target = day.isoformat()
    panel.locator(
        f'.ant-picker-cell-in-view[title="{target}"]:not(.ant-picker-cell-disabled) .ant-picker-cell-inner'
    ).click(timeout=flow.settings.timeout_ms)
    expect(field).to_have_value(target)
    expect(panel).to_be_hidden()


def save_actual_date(
    flow: TmsFlow, row: Locator, source: dict, node: str, day: date, order_code: str,
) -> None:
    number = source["serviceOrderCode"]
    service_id = int(source["serviceOrderId"])
    row.get_by_role("button", name="查看费用及归集", exact=True).click()
    fees = flow.page.get_by_role("dialog", name="服务实际费用", exact=True)
    expect(fees.get_by_text(number, exact=True).first).to_be_visible(timeout=flow.settings.timeout_ms)
    with flow.page.expect_response(
        lambda r: r.request.method == "GET"
        and urlsplit(r.url).path.endswith(f"/order/supplierexpense/serviceorder/{service_id}/dates"),
        timeout=flow.settings.timeout_ms,
    ) as loaded:
        fees.get_by_role("button", name="实际业务日期", exact=True).click()
    existing = result_of(loaded.value, f"读取 {number} 的实际业务日期")
    if int(existing.get("serviceOrderId") or 0) != service_id:
        raise AssertionError(f"{number} 日期表单的服务单身份不一致")
    form = flow.page.get_by_role("dialog").filter(
        has=flow.page.locator(".ant-form-item-label").get_by_text("日期修正原因", exact=True),
    )
    field = flow.form_item(form, ENTRY_NODE_LABELS[node]).locator(".ant-picker input")
    expect(field).to_be_enabled(timeout=flow.settings.timeout_ms)
    target = day.isoformat()
    if field.input_value() == target:
        flow.logger.log(f"{number} 的{ENTRY_NODE_LABELS[node]}已是 {target}")
        flow.click_text(form, "button", "取消", "日期表单缺少取消按钮")
        expect(form).to_be_hidden(timeout=flow.settings.timeout_ms)
        if fees.is_visible():
            flow.click_text(fees, "button", "关闭", "费用明细缺少关闭按钮")
            expect(fees).to_be_hidden(timeout=flow.settings.timeout_ms)
        return

    choose_day(flow, field, day)
    reason = f"自动化测试 {order_code}，{CYCLE_NAMES[source['cycle']]}，实际业务日期 {target}"
    flow.fill(flow.form_item(form, "日期修正原因"), "textarea", reason, "日期修正原因")
    flow.logger.log(f"{number} {CYCLE_NAMES[source['cycle']]}，保存{ENTRY_NODE_LABELS[node]} {target}")
    try:
        with flow.page.expect_response(
            lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(DATES_PATH),
            timeout=flow.settings.timeout_ms,
        ) as saved:
            flow.click_text(form, "button", "确定", "日期表单缺少确定按钮")
        result = result_of(saved.value, f"保存 {number} 的实际业务日期")
        sent = saved.value.request.post_data_json
        sent_dates = {item.get("node"): item.get("date") for item in sent.get("items", [])}
        wire_node = node
        # 部署版日期表单将卸货港与交货地序列化为 discharge 和 arrival。
        if "actualDischargeDate" in sent_dates:
            wire_node = {"actualArrivalDate": "actualDischargeDate", "actualDeliveryDate": "actualArrivalDate"}.get(node, node)
        dates = {item.get("node"): (item.get("date") or "")[:10] for item in result.get("items", [])}
        if (
            int(sent.get("serviceOrderId") or 0) != service_id
            or int(result.get("serviceOrderId") or 0) != service_id
            or sent_dates.get(wire_node) != target
            or dates.get(wire_node) != target
        ):
            raise UncertainSubmissionError(f"{number} 日期保存结果待核对，预期 {target}")
        expect(form).to_be_hidden(timeout=flow.settings.timeout_ms)
        expect(fees).to_be_hidden(timeout=flow.settings.timeout_ms)
    except (PlaywrightTimeoutError, ValueError, AssertionError) as error:
        raise UncertainSubmissionError(f"{number} 日期保存结果待核对，预期 {target}，请勿重复提交") from error


def bill_write(flow: TmsFlow, action: str, surface: Locator, button: str, description: str) -> dict:
    try:
        with flow.page.expect_response(
            lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(f"{BILL_PATH}/{action}"),
            timeout=max(flow.settings.timeout_ms, 45_000),
        ) as sent:
            flow.click_text(surface, "button", button, f"找不到「{button}」")
        return result_of(sent.value, description)
    except (PlaywrightTimeoutError, ValueError) as error:
        raise UncertainSubmissionError(f"{description}结果待核对，请勿重复操作") from error


def bill_popup(flow: TmsFlow, text: str) -> Locator:
    return require_visible(
        flow.page.locator(".ant-popover:visible, .ant-modal-confirm:visible").filter(has_text=text),
        f"缺少确认提示「{text}」", flow.settings.timeout_ms,
    )


def collect_bills(flow: TmsFlow) -> None:
    flow.click_text(flow.page, "button", "生成对账单", "平台端缺少生成对账单入口")
    popup = bill_popup(flow, "筛选仅用于查询")
    result = bill_write(flow, "collect", popup, "确定", "生成供应商对账单")
    flow.logger.log(f"平台生成对账单返回 {result.get('totalCount') or 0} 张")


def bill_services(bill: dict) -> set[str]:
    rows = (bill.get("pendingServices") or []) + (bill.get("items") or [])
    numbers = {row.get("serviceOrderCode") for row in rows}
    if not numbers or any(not isinstance(number, str) or not number for number in numbers):
        raise AssertionError(f"账单 {bill.get('code')} 缺少可核对的服务单范围")
    return numbers


def assert_bill_scope(bill: dict, supplier_id: str, allowed: set[str]) -> set[str]:
    numbers = bill_services(bill)
    if str(bill.get("supplierId")) != supplier_id or numbers - allowed:
        raise AssertionError(f"账单 {bill.get('code')} 超出本次订单范围，涉及服务单 {', '.join(sorted(numbers))}")
    return numbers


def search_supplier_bills(flow: TmsFlow, keyword: str) -> list[dict]:
    search = flow.page.get_by_role("textbox", name="对账单号 / 服务单号", exact=True)
    search.fill(keyword)
    with flow.page.expect_response(
        lambda r: r.request.method == "GET"
        and urlsplit(r.url).path.endswith(f"{BILL_PATH}/page")
        and parse_qs(urlsplit(r.url).query).get("keyword") == [keyword],
        timeout=flow.settings.timeout_ms,
    ) as listing:
        search.press("Enter")
    result = result_of(listing.value, f"查找对账单 {keyword}")
    return result.get("items") or []


def open_supplier_bill(flow: TmsFlow, bill: dict) -> tuple[dict, Locator]:
    code = bill["code"]
    search_supplier_bills(flow, code)
    row = flow.page.locator("tbody tr[data-row-key]").filter(has=flow.page.get_by_text(code, exact=True))
    expect(row).to_have_count(1, timeout=flow.settings.timeout_ms)
    with flow.page.expect_response(
        lambda r: r.request.method == "GET" and urlsplit(r.url).path.endswith(f"{BILL_PATH}/{bill['id']}"),
        timeout=flow.settings.timeout_ms,
    ) as detail:
        row.get_by_role("button", name="账单核对", exact=True).click()
    return result_of(detail.value, f"读取对账单 {code}"), flow.page.get_by_role("dialog", name="供应商对账详情")


def choose_fee_type(flow: TmsFlow, field: Locator, name: str, *, amount_suffix: bool = False) -> None:
    field.locator(".ant-select-selector").click(timeout=flow.settings.timeout_ms)
    search = field.get_by_role("combobox")
    expect(search).to_have_attribute("aria-expanded", "true")
    if search.get_attribute("readonly") is None:
        search.fill(name)
    popup_id = search.get_attribute("aria-controls") or search.get_attribute("aria-owns")
    if popup_id:
        popup = flow.page.locator(f"#{popup_id}").locator(
            "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' ant-select-dropdown ')][1]"
        )
    else:
        popup = flow.page.locator(".ant-select-dropdown:visible:not(.ant-select-dropdown-hidden)")
    label = re.compile(rf"^{re.escape(name)}\s*·") if amount_suffix else name
    option = popup.locator(".ant-select-item-option:not(.ant-select-item-option-disabled)").filter(
        has=flow.page.get_by_text(label, exact=True),
    )
    require_visible(option, f"费用类型「{name}」当前不可选", flow.settings.timeout_ms).click()
    expect(field.locator(".ant-select-selection-item")).to_have_text(label)


def fill_expense_line(
    flow: TmsFlow, line: Locator, fee_name: str, occurrence: date, reference: str,
) -> None:
    choose_fee_type(flow, flow.form_item(line, "费用类型").locator(".ant-select"), fee_name)
    field = flow.form_item(line, "实际发生日期").locator(".ant-picker input")
    if field.input_value() != occurrence.isoformat():
        choose_day(flow, field, occurrence)
    for label, value in (
        ("实际单价", str(randint(10, 99))), ("数量", str(randint(1, 3))),
        ("凭证 / 依据编号", reference), ("费用发生说明", f"自动化测试费用 {reference}"),
    ):
        flow.fill(flow.form_item(line, label), "textarea" if label == "费用发生说明" else "input", value, label)
    with tempfile.TemporaryDirectory(prefix="tms-fees-") as directory:
        proof = Path(directory) / f"{reference}.pdf"
        write_fixture(proof, reference, "RECONCILIATION FEE")
        line.locator("input[type='file']").set_input_files(proof)
        expect(line.get_by_text(proof.name, exact=True)).to_be_visible(timeout=25_000)


def add_service_fees(
    flow: TmsFlow, detail: Locator, number: str, service_id: int, occurrence: date,
) -> tuple[set[str], dict]:
    with flow.page.expect_response(
        lambda r: r.request.method == "GET"
        and urlsplit(r.url).path.endswith(f"/order/supplierexpense/serviceorder/{service_id}/fee-context"),
        timeout=flow.settings.timeout_ms,
    ) as loaded:
        detail.get_by_role("button", name="添加费用", exact=True).click()
        form = flow.page.get_by_role("dialog", name=re.compile(r"^(账单内)?添加费用$"))
        expect(form.get_by_text("关联服务单", exact=True)).to_be_visible(timeout=flow.settings.timeout_ms)
        service = flow.form_item(form, "关联服务单").locator(".ant-select")
        current = service.locator(".ant-select-selection-item")
        if service.get_by_role("combobox").is_enabled() and not current.filter(has_text=number).count():
            service.locator(".ant-select-selector").click()
            option = flow.page.locator(OPEN_OPTIONS).filter(has_text=number)
            expect(option).to_have_count(1, timeout=flow.settings.timeout_ms)
            option.click()
        expect(current).to_contain_text(number)
    catalog = result_of(loaded.value, f"读取 {number} 的费用目录")
    used = {str(item.get("feeTypeId")) for item in (catalog.get("firstExpenseTypes") or [])}
    choices = sorted({
        item["name"] for item in (catalog.get("items") or [])
        if item.get("name") and str(item.get("id")) not in used
    })
    if len(choices) < 3:
        raise AssertionError(f"{number} 可用费用类型仅 {len(choices)} 项，无法添加 3 种费用")
    selected_names = sample(choices, 3)
    lines = form.locator(".declaration-line")
    expect(lines).to_have_count(1)
    for count in (2, 3):
        flow.click_text(form, "button", "添加费用", f"{number} 的费用表单缺少添加费用按钮")
        expect(lines).to_have_count(count, timeout=flow.settings.timeout_ms)
    for index, (line, name) in enumerate(zip(lines.all(), selected_names, strict=True), start=1):
        fill_expense_line(flow, line, name, occurrence, f"QA-{number}-{index}")
    updated = bill_write(flow, "appendexpenses", form, "保存", f"{number} 保存并归集 3 项费用")
    expect(form).to_be_hidden(timeout=flow.settings.timeout_ms)
    return set(selected_names), updated


def require_submission_window(bill: dict, today: date) -> None:
    if bill.get("cycle") == "cash":
        return
    code = bill["code"]
    start = bill.get("submissionStart")
    end = bill.get("businessDeadline")
    if not start or not end:
        raise AssertionError(f"{code} 尚无可用的提交窗口")
    day = today.isoformat()
    if start <= day <= end:
        return
    submitted_at = str(bill.get("firstSubmittedAt") or "")[:10]
    if day > end and re.fullmatch(r"\d{4}-\d{2}-\d{2}", submitted_at) and submitted_at <= end:
        return
    reason = "窗口尚未开放" if day < start else "窗口已截止"
    raise AssertionError(f"{code} 无法提交对账（{reason}）：北京时间 {day}，可提交日期 {start} 至 {end}")


def retry_bill_approval(platform: TmsFlow, bill: dict, supplier_id: str, numbers: set[str]) -> dict:
    code = bill["code"]
    platform.open(RECONCILIATION_PAGE)
    search = platform.page.get_by_role("textbox", name="对账单号", exact=True)
    search.fill(code)

    def matches(response: Response) -> bool:
        url = urlsplit(response.url)
        query = parse_qs(url.query)
        return (
            response.request.method == "GET" and url.path.endswith(f"{BILL_PATH}/page")
            and any(query.get(key) == [code] for key in ("reconcileCode", "keyword"))
        )

    with platform.page.expect_response(matches, timeout=platform.settings.timeout_ms) as listing:
        search.press("Enter")
    data = result_of(listing.value, f"回查 {code} 的送审轮次")
    candidates = [item for item in (data.get("items") or []) if item.get("code") == code]
    if len(candidates) != 1:
        raise UncertainSubmissionError(f"{code} 未能唯一确认原单的送审轮次")
    current = candidates[0]
    round_id = current.get("approvalRequestId")
    if (
        str(current["id"]) != str(bill["id"]) or str(current["version"]) != str(bill["version"])
        or current.get("state") not in {"supplier_submitted", "platform_processing"}
        or not round_id or str(current.get("approvalStatus")) != "2"
        or assert_bill_scope(current, supplier_id, numbers) != numbers
    ):
        raise UncertainSubmissionError(f"{code} 的送审轮次或账单范围无法核对")
    if current.get("workflowId"):
        platform.logger.log(f"{code} 已回查到本轮审批实例")
        return current

    row = platform.page.locator(f'tbody tr[data-row-key="{current["id"]}"]').filter(
        has=platform.page.get_by_text(code, exact=True),
    )
    expect(row).to_have_count(1, timeout=platform.settings.timeout_ms)
    retried = bill_write(platform, "submitapproval", row, "重试本轮送审", f"{code} 重试本轮送审")
    if (
        retried.get("approvalRequestId") != round_id or not retried.get("workflowId")
        or retried.get("code") != code or str(retried.get("id")) != str(current["id"])
        or str(retried.get("version")) != str(current["version"])
        or assert_bill_scope(retried, supplier_id, numbers) != numbers
    ):
        raise UncertainSubmissionError(f"{code} 重试后未确认同一轮审批实例")
    return retried


def submit_supplier_bills(
    platform: TmsFlow, supplier: TmsFlow, supplier_id: str, service_dates: dict[str, date],
) -> list[dict]:
    supplier.open(SUPPLIER_BILLS_PAGE)
    supplier.page.get_by_role("tab", name=re.compile(r"^待提交\s*[（(]")).click()
    allowed = set(service_dates)
    bills: dict[str, dict] = {}
    planned_members: dict[str, set[str]] = {}
    for number in service_dates:
        candidates = [
            bill for bill in search_supplier_bills(supplier, number)
            if number in bill_services(bill) and bill.get("state") == "draft"
        ]
        if len(candidates) != 1:
            raise AssertionError(f"{number} 未找到唯一待提交对账单，请核对可归集日期和账期")
        bill = candidates[0]
        bill_id = str(bill["id"])
        numbers = assert_bill_scope(bill, supplier_id, allowed)
        if planned_members.setdefault(bill_id, numbers) != numbers:
            raise AssertionError(f"{bill['code']} 查询期间服务单范围发生变化")
        bills[bill_id] = bill
    if sum(map(len, planned_members.values())) != len(allowed):
        raise AssertionError("本次服务单未能唯一归入所查询的待提交账单")
    for bill in bills.values():
        require_submission_window(bill, datetime.now(BEIJING_TIME).date())

    submitted_bills = []
    for bill in bills.values():
        current, detail = open_supplier_bill(supplier, bill)
        numbers = assert_bill_scope(current, supplier_id, allowed)
        bill_id = str(current["id"])
        if current.get("state") != "draft" or numbers != planned_members.get(bill_id):
            raise AssertionError(f"{bill['code']} 的待提交状态或账单范围已变化")
        for number in sorted(numbers):
            rows = (current.get("pendingServices") or []) + (current.get("items") or [])
            service_ids = {int(row["serviceOrderId"]) for row in rows if row.get("serviceOrderCode") == number}
            if len(service_ids) != 1:
                raise AssertionError(f"{number} 无法唯一定位账单内的服务单")
            names, current = add_service_fees(supplier, detail, number, next(iter(service_ids)), service_dates[number])
            items = [item for item in (current.get("items") or []) if item.get("serviceOrderCode") == number]
            if str(current["id"]) != bill_id or not names.issubset({item.get("feeName") for item in items}):
                raise UncertainSubmissionError(f"{number} 费用归集结果待核对")
            assert_bill_scope(current, supplier_id, numbers)
            supplier.logger.log(f"{number} 已维护：{'、'.join(sorted(names))}")
        for number in sorted(numbers):
            service_rows = detail.locator("tbody tr").filter(has=supplier.page.get_by_text(number, exact=True))
            service_rows.get_by_role("button", name="核对此服务单", exact=True).first.click()
            panel = detail.locator(".reconciliation-service-check")
            expect(panel.get_by_text(number, exact=True)).to_be_visible()
            current = bill_write(supplier, "check", panel, "确认此服务单", f"{number} 核对费用")
            items = [item for item in (current.get("items") or []) if item.get("serviceOrderCode") == number]
            if str(current["id"]) != bill_id or not items or any(not item.get("checked") for item in items):
                raise UncertainSubmissionError(f"{number} 费用核对结果待确认")
            assert_bill_scope(current, supplier_id, numbers)
        if assert_bill_scope(current, supplier_id, allowed) != numbers:
            raise AssertionError(f"{bill['code']} 提交前服务单范围已变化")
        require_submission_window(current, datetime.now(BEIJING_TIME).date())
        submit = detail.get_by_role("button", name="提交对账", exact=True)
        expect(submit, f"{bill['code']} 暂不可提交，请核对费用及提交窗口").to_be_enabled(
            timeout=supplier.settings.timeout_ms,
        )
        submit.click()
        popup = bill_popup(supplier, "确认提交当前完整范围")
        description = f"{bill['code']} 提交对账"
        try:
            submitted = bill_write(supplier, "submit", popup, "确定", description)
        except RuntimeError as error:
            if str(error) not in {
                f"{description}失败：本轮送审受理状态暂无法确认，请重试本轮送审",
                f"{description}失败：审批服务已受理，当前单据关联尚未完成，请重试本轮送审",
            }:
                raise
            submitted = retry_bill_approval(platform, current, supplier_id, numbers)
        if (
            str(submitted["id"]) != bill_id
            or submitted.get("code") != bill["code"]
            or submitted.get("state") not in {"supplier_submitted", "platform_processing"}
        ):
            raise UncertainSubmissionError(f"{bill['code']} 未确认进入待平台确认，请勿重复提交")
        submitted_bills.append(submitted)
        if detail.is_visible():
            supplier.click_text(detail, "button", "关闭", "账单已提交，详情关闭失败")
            expect(detail).to_be_hidden(timeout=supplier.settings.timeout_ms)
        supplier.logger.log(f"{bill['code']} 已提交对账，待平台确认")
    return submitted_bills


def find_approval(flow: TmsFlow, bill: dict, *, processed: bool = False) -> tuple[dict, Locator]:
    code = bill["code"]
    stream_type = "2" if processed else "1"
    tab_name = "我已处理" if processed else "待我审批"
    tab = flow.page.get_by_role("tab", name=re.compile(rf"^{tab_name}\s*[（(]"))
    if tab.get_attribute("aria-selected") != "true":
        tab.click()
    textbox = flow.page.get_by_role("textbox", name="单据编号", exact=True)
    panel = flow.page.locator(".ant-tabs-tabpane-active").filter(has=textbox)
    field = panel.get_by_role("textbox", name="单据编号", exact=True)
    field.fill(code)

    def match(response: Response) -> bool:
        url = urlsplit(response.url)
        query = parse_qs(url.query)
        return (
            response.request.method == "GET" and url.path.endswith("/workflow/streams")
            and query.get("bizcode") == [code] and query.get("streamType") == [stream_type]
        )

    search_button = panel.locator("button.table-query-submit-btn:visible:not(.ant-btn-loading)")
    deadline = monotonic() + max(25, flow.settings.timeout_ms / 1000)
    query_error = None
    while (remaining := deadline - monotonic()) > 0:
        timeout = min(flow.settings.timeout_ms, remaining * 1000)
        try:
            with flow.page.expect_response(match, timeout=timeout) as listing:
                search_button.click(timeout=timeout)
        except PlaywrightTimeoutError as error:
            query_error = error
            continue
        query_error = None
        result = result_of(listing.value, f"{tab_name}查询 {code}")
        tasks = [
            item for item in (result.get("items") or [])
            if item.get("bizcode") == code and item.get("biztype") == "supplier_reconciliation"
        ]
        if len(tasks) > 1:
            raise AssertionError(f"{code} 在「{tab_name}」中有多个相同流程")
        if tasks:
            task = tasks[0]
            task_id = str(task.get("id") or "")
            expected_id = str(bill.get("workflowId") or 0)
            if not task_id.isdigit() or expected_id != "0" and task_id != expected_id:
                raise AssertionError(f"{code} 的审批流程 ID 与提交回执不一致")
            row = panel.locator(f'tbody tr[data-row-key="{task_id}"]').filter(
                has=flow.page.get_by_text(code, exact=True),
            ).filter(has=flow.page.get_by_text("供应商对账单", exact=True))
            expect(row).to_have_count(1, timeout=flow.settings.timeout_ms)
            return task, row
        flow.page.wait_for_timeout(500)
    if query_error is not None:
        raise AssertionError(f"「{tab_name}」查询 {code} 未收到对应响应") from query_error
    raise AssertionError(f"{code} 未出现在当前平台账号的「{tab_name}」")


def approve_supplier_bills(flow: TmsFlow, bills: list[dict]) -> list[dict]:
    flow.open(PLATFORM_APPROVALS_PAGE)
    approved = []
    for bill in bills:
        code = bill["code"]
        task, row = find_approval(flow, bill)
        workflow_id = str(task.get("id") or "")
        node_id = str(task.get("currentNodeId") or "")
        if not workflow_id.isdigit() or not node_id.isdigit() or str(task.get("workFlowResult")) != "2":
            raise AssertionError(f"{code} 的流程或待审批节点无法核对")
        row.get_by_role("button", name="审批", exact=True).click()
        form = flow.page.get_by_role("dialog", name=re.compile(rf"^审批\s*[-－]\s*{re.escape(code)}$"))
        form.get_by_role("radio", name="通过", exact=True).check()
        flow.fill(flow.form_item(form, "备注"), "textarea", f"自动化测试审批通过 {code}", "审批备注")
        try:
            with flow.page.expect_response(
                lambda r: r.request.method == "PUT" and urlsplit(r.url).path.endswith("/workflow/audit"),
                timeout=flow.settings.timeout_ms,
            ) as saved:
                flow.click_text(form, "button", "确定", "审批表单缺少确定按钮")
            response = saved.value
            request = response.request.post_data_json
            status = response.json()
            if not response.ok or status.get("status") not in (200, True):
                raise RuntimeError(f"{code} 审批被拒绝：{status.get('errorMessage') or response.status}")
            if (
                str(request.get("id")) != workflow_id
                or str(request.get("expectedNodeId")) != node_id
                or str(request.get("actionType")) != "3"
            ):
                raise UncertainSubmissionError(f"{code} 审批回执的流程、节点或动作无法核对")
            expect(form).to_be_hidden(timeout=flow.settings.timeout_ms)
            processed, _ = find_approval(
                flow, {**bill, "workflowId": workflow_id}, processed=True,
            )
        except (AssertionError, PlaywrightTimeoutError, ValueError) as error:
            raise UncertainSubmissionError(f"{code} 审批结果待核对，请勿重复审批") from error
        match str(processed.get("workFlowResult")):
            case "3":
                approved.append(bill)
                flow.logger.log(f"{code} 审批通过")
            case "2":
                flow.logger.log(f"{code} 当前节点已通过，仍在后续审批中")
            case _:
                raise AssertionError(f"{code} 审批回读返回意外状态 {processed.get('workFlowResult')}")
    return approved


def open_pending_sources(flow: TmsFlow) -> None:
    flow.open(RECONCILIATION_PAGE)
    flow.page.get_by_role("tab", name=re.compile(r"^(待入账|待对账)\s*[（(]")).click()


def maintain_business_dates(
    flow: TmsFlow, order_code: str, service_orders: dict[str, str], supplier_name: str,
) -> tuple[str, dict[str, date]]:
    open_pending_sources(flow)
    today = datetime.now(BEIJING_TIME).date()
    flow.logger.log(f"{order_code} 查询 {supplier_name} 的三张首次结算服务单")
    plan = []
    for code in SERVICE_CODES:
        source, _ = find_pending_source(flow, service_orders[code])
        cycle = source["cycle"]
        if cycle not in CYCLE_NAMES:
            cycle = next((key for key, label in CYCLE_NAMES.items() if label == cycle), cycle)
            source = {**source, "cycle": cycle}
        node = source.get("entryNode")
        day = business_date(cycle, today, week_offset=source.get("weekOffset"))
        if node not in ENTRY_NODE_LABELS and not (node == "actualCompletionDate" and source.get("businessDate")):
            raise AssertionError(f"{service_orders[code]} 的入账节点不支持手工维护：{node or '空'}")
        plan.append((source, node, day))
    supplier_ids = {str(source.get("supplierId") or "") for source, _, _ in plan}
    if "" in supplier_ids or len(supplier_ids) != 1:
        raise AssertionError(f"{order_code} 的待入账记录未归属同一供应商")

    for source, node, day in plan:
        number = source["serviceOrderCode"]
        if node == "actualCompletionDate":
            flow.logger.log(f"{number} 采用系统实际完服日 {source['businessDate'][:10]}")
            continue
        current, row = find_pending_source(flow, number)
        same_identity = all(
            str(current.get(key)) == str(source.get(key)) for key in ("serviceOrderId", "supplierId", "entryNode")
        )
        if not same_identity or current.get("cycle") not in (source["cycle"], CYCLE_NAMES[source["cycle"]]):
            raise AssertionError(f"{number} 的待入账记录已变化，已停止日期维护")
        if business_date(source["cycle"], today, week_offset=current.get("weekOffset")) != day:
            raise AssertionError(f"{number} 的账期偏移已变化，已停止日期维护")
        save_actual_date(flow, row, source, node, day, order_code)
    flow.logger.log(f"{order_code} 的供应商对账业务日期已核对")
    return next(iter(supplier_ids)), {source["serviceOrderCode"]: day for source, _, day in plan}


def reconcile_order(
    flow: TmsFlow, supplier: TmsFlow, service_orders: dict[str, str], supplier_id: str,
    service_dates: dict[str, date],
    *, followup: Callable[[TmsFlow, TmsFlow, list[dict], str, dict[str, str]], None] | None = None,
) -> None:
    collect_bills(flow)
    submitted = submit_supplier_bills(flow, supplier, supplier_id, service_dates)
    approved = approve_supplier_bills(flow, submitted)
    if approved:
        if followup is None:
            from supplier_reconciliation_followup_playwright import run_followups

            followup = run_followups
        followup(flow, supplier, approved, supplier_id, service_orders)


def main(client_profile: int, platform_profile: int, supplier_profile: int) -> None:
    run_order_flow(
        client_profile=client_profile,
        platform_profile=platform_profile,
        supplier_profile=supplier_profile,
        default_fulfill=True,
        reconcile=reconcile_order,
    )


if __name__ == "__main__":
    # 【供应商对账】下单 → 派单 → 接单前归集 → 接单 → 海运放舱 → 三类服务异常流转 → 履约 → 填写实际业务日期 → 生成对账单 → 维护费用 → 核对提交 → 平台审批。
    # 客户端：1 = 小番薯公司，2 = 小番薯子公司
    # 平台端：1 = 李朋，2 = 管理员
    # 供应商：1 = 浙江酷普家居有限公司，2 = 浙江梦晨家纺有限公司
    main(
        client_profile=1,
        platform_profile=2,
        supplier_profile=3,
    )
