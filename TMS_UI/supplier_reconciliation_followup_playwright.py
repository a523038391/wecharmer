"""在审批通过的本次账单发起平台调整及供应商后置费用。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from functools import partial
from random import choice, randint
import re
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Response, TimeoutError as PlaywrightTimeoutError, expect

from create_order_dispatch_playwright import (
    BEIJING_TIME,
    TmsFlow,
    UncertainSubmissionError,
    main as run_order_flow,
    require_visible,
)
from supplier_reconciliation_playwright import (
    BILL_PATH,
    RECONCILIATION_PAGE,
    SOURCES_PATH,
    SUPPLIER_BILLS_PAGE,
    assert_bill_scope,
    choose_fee_type,
    fill_expense_line,
    reconcile_order,
    result_of,
)


FUNDS_PATH = "/finance/supplierfunds"
EXPENSE_PATH = "/order/supplierexpense"


def completed_tab(flow: TmsFlow, url: str) -> None:
    flow.open(url)
    flow.page.get_by_role("tab", name=re.compile(r"^已完成\s*[（(]")).click()


def find_completed_bill(
    flow: TmsFlow, submitted: dict, supplier_id: str, allowed: set[str], capability: str | None = None,
    *, after_version: int | None = None,
) -> tuple[dict, Locator]:
    code = submitted["code"]
    field = flow.page.get_by_role("textbox", name="对账单号", exact=True)
    field.fill(code)

    def matches(response: Response) -> bool:
        url = urlsplit(response.url)
        query = parse_qs(url.query)
        return (
            response.request.method == "GET"
            and url.path.endswith(f"{BILL_PATH}/page")
            and query.get("state") == ["confirmed"]
            and any(query.get(key) == [code] for key in ("reconcileCode", "keyword"))
        )

    deadline = monotonic() + max(25, flow.settings.timeout_ms / 1000)
    query_error = None
    while (remaining := deadline - monotonic()) > 0:
        try:
            with flow.page.expect_response(matches, timeout=min(flow.settings.timeout_ms, remaining * 1000)) as listing:
                field.press("Enter")
        except PlaywrightTimeoutError as error:
            query_error = error
            continue
        query_error = None
        result = result_of(listing.value, f"查询已完成对账单 {code}")
        matches_by_code = [item for item in (result.get("items") or []) if item.get("code") == code]
        if matches_by_code:
            current, = matches_by_code
            if str(current.get("id")) != str(submitted["id"]) or current.get("state") != "confirmed":
                raise AssertionError(f"{code} 的已完成账单与本次提交回执不一致")
            assert_bill_scope(current, supplier_id, allowed)
            can_operate = capability is None or current.get(capability) is True
            version_updated = after_version is None or int(current["version"]) > after_version
            if can_operate and version_updated:
                row = flow.page.locator(f'tbody tr[data-row-key="{current["id"]}"]').filter(
                    has=flow.page.get_by_text(code, exact=True),
                )
                return current, require_visible(row, f"页面未显示 {code}", flow.settings.timeout_ms)
        flow.page.wait_for_timeout(500)
    if query_error is not None:
        raise AssertionError(f"已完成列表未返回对账单 {code} 的查询结果") from query_error
    if after_version is not None:
        raise AssertionError(f"{code} 的原对账单尚未生成调整后的版本（调整前版本 {after_version}）")
    raise AssertionError(f"{code} 尚未在已完成列表开放{ '调增调减' if capability == 'canStartAdjustment' else '后置费用申报'}")


def open_bill_action(flow: TmsFlow, row: Locator, name: str) -> None:
    direct = row.get_by_role("button", name=name, exact=True)
    if direct.is_visible():
        direct.click()
        return
    row.get_by_role("button", name="更多操作", exact=True).click()
    menu = flow.page.locator(".table-action-dropdown:visible:not(.ant-dropdown-hidden):not([class*='-leave'])")
    menu.get_by_role("menuitem", name=name, exact=True).click()


def adjustment_fee(fund: dict, number: str, direction: str) -> tuple[dict, str]:
    choices = [
        item for item in (fund.get("feeItems") or [])
        if item.get("serviceOrderCode") == number
        and item.get("expenseId") and item.get("feeName") and not item.get("excludedFromAdjustment")
    ]
    candidates = []
    for item in choices:
        if sum(other["feeName"] == item["feeName"] for other in choices) != 1:
            continue
        limit = item.get("remainingAdjustableAmount")
        if limit in (None, ""):
            limit = item.get("amount") or "0"
        cents = min(5, int(Decimal(str(limit)) * 100)) if direction == "decrease" else 5
        if cents > 0:
            candidates.append((item, cents))
    if not candidates:
        raise AssertionError(f"{number} 没有可定位且满足{ '调减上限' if direction == 'decrease' else '调增条件'}的原费用")
    fee, cents = choice(candidates)
    return fee, format(Decimal(randint(1, cents)) / 100, ".2f")


def submit_adjustment(
    flow: TmsFlow, bill: dict, row: Locator, numbers: set[str], direction: str,
) -> dict:
    code = bill["code"]
    bill_id = str(bill.get("billId") or "")
    if not bill_id.isdigit() or bill_id == "0":
        raise AssertionError(f"{code} 尚无可调整的应付账单")
    with flow.page.expect_response(
        lambda r: r.request.method == "GET" and urlsplit(r.url).path.endswith(f"{FUNDS_PATH}/bills/{bill_id}"),
        timeout=flow.settings.timeout_ms,
    ) as loaded:
        open_bill_action(flow, row, "发起调增调减")
    fund = result_of(loaded.value, f"读取 {code} 的原应付账单")
    if str(fund.get("id")) != bill_id or fund.get("reconciliationCode") != code:
        raise AssertionError(f"{code} 的原应付账单身份无法核对")
    if fund.get("state") == "offset_settled":
        raise AssertionError(f"{code} 的应付账单已全额抵扣结清，无法校验未付款时的原单金额调整")
    if fund.get("currencyCode") != bill.get("currencyCode") or Decimal(str(fund["amount"])) != Decimal(str(bill["amount"])):
        raise AssertionError(f"{code} 的调整前对账金额与应付账单金额不一致")
    form = flow.page.get_by_role("dialog", name=re.compile(r"^发起供应商调增[/／]调减$"))
    original = flow.form_item(form, "原对账单").locator(".ant-select-selection-item")
    expect(original).to_have_text(code, timeout=flow.settings.timeout_ms)
    direction_name = "调增" if direction == "increase" else "调减"
    form.get_by_role("radio", name=re.compile(rf"^{direction_name}\s*[（(]")).check()
    selected_deltas: dict[str, Decimal] = {}
    for index, number in enumerate(sorted(numbers), 1):
        if index > 1:
            form.get_by_role("button", name="添加明细", exact=True).click()
        line = form.locator(".adjustment-form-line").nth(index - 1)
        fee, delta = adjustment_fee(fund, number, direction)
        choose_fee_type(flow, flow.form_item(line, f"服务单 {index}").locator(".ant-select"), number)
        choose_fee_type(flow, flow.form_item(line, "原费用项目").locator(".ant-select"), fee["feeName"], amount_suffix=True)
        flow.fill(flow.form_item(line, "调整金额"), "input", delta, "调整金额")
        selected_deltas[str(fee["expenseId"])] = Decimal(delta)
    flow.fill(flow.form_item(form, "调整原因"), "textarea", f"自动化测试{direction_name} {code}", "调整原因")
    try:
        with flow.page.expect_response(
            lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(f"{FUNDS_PATH}/adjustments/submit"),
            timeout=max(35_000, flow.settings.timeout_ms),
        ) as submitted, flow.page.expect_response(
            lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(f"{FUNDS_PATH}/adjustments"),
            timeout=flow.settings.timeout_ms,
        ) as saved:
            flow.click_text(form, "button", "提交调整", "调整表单缺少提交入口")
        draft = result_of(saved.value, f"{code} 保存{direction_name}")
        sent = saved.value.request.post_data_json
        result = result_of(submitted.value, f"{code} 提交{direction_name}")
        sent_lines = sent.get("lines") or []
        if (
            str(sent.get("billId")) != bill_id or sent.get("direction") != direction
            or len(sent_lines) != len(selected_deltas)
            or {str(x["expenseId"]): Decimal(str(x["delta"])) for x in sent_lines} != selected_deltas
            or result.get("currencyCode") != bill["currencyCode"]
            or Decimal(str(result["delta"])) != sum(selected_deltas.values())
            or not result.get("code") or str(result.get("id")) != str(draft.get("id"))
            or str(result.get("billId")) != bill_id or result.get("direction") != direction
            or result.get("state") not in {"submitted", "effective"}
        ):
            raise UncertainSubmissionError(f"{code} 的{direction_name}回执无法核对")
        expect(form).to_be_hidden(timeout=flow.settings.timeout_ms)
    except (AssertionError, PlaywrightTimeoutError, ValueError) as error:
        raise UncertainSubmissionError(f"{code} 的{direction_name}提交结果待核对，请勿重复发起") from error
    flow.logger.log(f"{code} {direction_name}已发起：{result['code']}")
    return result


def verify_adjusted_amount(
    flow: TmsFlow, original: dict, adjustment: dict, supplier_id: str, allowed: set[str],
) -> None:
    code = original["code"]
    adjustment_code = adjustment["code"]
    currency = original["currencyCode"]
    before = Decimal(str(original["amount"]))
    delta = Decimal(str(adjustment["delta"]))
    expected = before + delta if adjustment["direction"] == "increase" else before - delta

    completed_tab(flow, RECONCILIATION_PAGE)
    try:
        current, row = find_completed_bill(flow, original, supplier_id, allowed, after_version=int(original["version"]))
    except AssertionError as error:
        raise AssertionError(f"调整单 {adjustment_code} 未能确认自动生效：{error}") from error
    with flow.page.expect_response(
        lambda r: r.request.method == "GET" and urlsplit(r.url).path.endswith(f"{BILL_PATH}/{original['id']}"),
        timeout=flow.settings.timeout_ms,
    ) as loaded:
        open_bill_action(flow, row, "查看详情")
    detail = result_of(loaded.value, f"读取原对账单 {code} 调整后详情")
    if (
        str(detail.get("id")) != str(original["id"]) or detail.get("code") != code
        or str(detail.get("billId")) != str(original["billId"])
        or int(detail["version"]) != int(current["version"])
        or detail.get("currencyCode") != currency or current.get("currencyCode") != currency
    ):
        raise AssertionError(f"{code} 的调整后原单身份、版本或币种无法核对")
    if assert_bill_scope(detail, supplier_id, allowed) != assert_bill_scope(original, supplier_id, allowed):
        raise AssertionError(f"{code} 的原单服务范围在调整后发生变化")
    applied = [
        item for item in (detail.get("feeAdjustments") or [])
        if str(item.get("id")) == str(adjustment["id"]) and item.get("code") == adjustment_code
    ]
    if (
        len(applied) != 1 or applied[0].get("currencyCode") != currency
        or applied[0].get("direction") != adjustment["direction"]
        or sum(Decimal(str(line["delta"])) for line in (applied[0].get("lines") or [])) != delta
    ):
        raise AssertionError(f"{code} 的原单详情未显示正确的当期调整 {adjustment_code}，调整金额 {currency} {delta}")

    sign = "+" if adjustment["direction"] == "increase" else "-"
    calculation = f"{currency} {before} {sign} {delta} = {expected}"
    actual = Decimal(str(detail["amount"]))
    listed = Decimal(str(current["amount"]))
    if actual != expected or listed != expected:
        raise AssertionError(
            f"{code} 金额不符（调整单 {adjustment_code}）：预期 {calculation}，原单详情 {actual}，列表 {listed}"
        )
    dialog = flow.page.get_by_role("dialog", name="供应商对账详情", exact=True).filter(
        has=flow.page.locator(".reconciliation-overview-code").filter(has_text=re.compile(rf"^{re.escape(code)}$")),
    )
    flow.click_text(dialog, "button", "关闭", "原对账单金额已核对，详情缺少关闭按钮")
    expect(dialog).to_be_hidden(timeout=flow.settings.timeout_ms)
    flow.logger.log(f"{code} 原单金额核对通过（调整单 {adjustment_code}）：{calculation}")


def declare_post_fee(flow: TmsFlow, bill: dict, row: Locator, number: str, service_id: str) -> dict:
    code = bill["code"]
    form = flow.page.get_by_role("dialog", name=re.compile(r"^(发起后置费用申报|申报后置新费)$"))
    try:
        with flow.page.expect_response(
            lambda r: r.request.method == "GET"
            and urlsplit(r.url).path.endswith(f"{EXPENSE_PATH}/serviceorder/{service_id}/fee-context"),
            timeout=flow.settings.timeout_ms,
        ) as loaded:
            open_bill_action(flow, row, "发起后置费用")
            expect(form.get_by_text("关联服务单", exact=True)).to_be_visible(timeout=flow.settings.timeout_ms)
            service = flow.form_item(form, "关联服务单").locator(".ant-select")
            selected = service.locator(".ant-select-selection-item")
            if not selected.filter(has_text=number).count():
                choose_fee_type(flow, service, number)
            expect(selected).to_have_text(number)
    except PlaywrightTimeoutError as error:
        raise AssertionError(f"{number} 的后置费用目录未就绪，请核对 {code} 的可申报窗口") from error
    original = flow.form_item(form, "首次结算原对账单").locator(".ant-select")
    selected_bill = original.locator(".ant-select-selection-item")
    if not selected_bill.filter(has_text=code).count():
        choose_fee_type(flow, original, code)
    expect(selected_bill).to_have_text(code, timeout=flow.settings.timeout_ms)
    catalog = result_of(loaded.value, f"读取 {number} 后置费用目录")
    first_fee_types = {str(item.get("feeTypeId")) for item in (catalog.get("firstExpenseTypes") or [])}
    choices = sorted({
        item["name"] for item in (catalog.get("items") or [])
        if item.get("name") and str(item.get("id")) not in first_fee_types
    })
    if not choices:
        raise AssertionError(f"{number} 无首次结算尚未使用的后置费用类型")
    line = form.locator(".declaration-line")
    expect(line).to_have_count(1)
    fill_expense_line(flow, line, choice(choices), datetime.now(BEIJING_TIME).date(), f"QA-POST-{number}")
    try:
        with flow.page.expect_response(
            lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(f"{EXPENSE_PATH}/submit"),
            timeout=max(35_000, flow.settings.timeout_ms),
        ) as submitted:
            with flow.page.expect_response(
                lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(f"{EXPENSE_PATH}/save"),
                timeout=flow.settings.timeout_ms,
            ) as saved:
                flow.click_text(form, "button", "提交后置费用申报", "后置费用表单缺少提交入口")
            saved_response = saved.value
            draft = result_of(saved_response, f"{number} 保存后置费用")
            sent = saved_response.request.post_data_json
        result = result_of(submitted.value, f"{number} 提交后置费用")
        if (
            str(sent.get("serviceOrderId")) != service_id
            or str(sent.get("originalReconciliationId")) != str(bill["id"])
            or not result.get("code") or str(result.get("id")) != str(draft.get("id"))
            or result.get("state") != "submitted"
            or str(result.get("serviceOrderId")) != service_id or result.get("serviceOrderCode") != number
            or str(result.get("originalReconciliationId")) != str(bill["id"])
            or str(result.get("supplierId")) != str(bill["supplierId"])
            or post_expense_amounts(result) != post_expense_amounts(draft)
        ):
            raise UncertainSubmissionError(f"{number} 后置费用申报回执无法核对")
        expect(form).to_be_hidden(timeout=flow.settings.timeout_ms)
    except (AssertionError, PlaywrightTimeoutError, ValueError) as error:
        raise UncertainSubmissionError(f"{number} 后置费用申报结果待核对，请勿重复提交") from error
    flow.logger.log(f"{number} 后置费用已申报：{result['code']}")
    return result


def post_expense_amounts(expense: dict) -> dict[str, tuple[str, Decimal]]:
    items = expense.get("items") or []
    amounts = {str(item["id"]): (item["currencyCode"], Decimal(str(item["amount"]))) for item in items}
    if not amounts or len(amounts) != len(items) or any(
        not key.isdigit() or key == "0" or not currency or not amount.is_finite() or amount <= 0
        for key, (currency, amount) in amounts.items()
    ):
        raise AssertionError(f"{expense['code']} 无法核对逐项申报金额及币种")
    return amounts


def submit_post_expense_approval(flow: TmsFlow, expense: dict) -> None:
    code = expense["code"]
    expected = post_expense_amounts(expense)
    search = flow.page.get_by_role("textbox", name="申报单号 / 服务单号 / 关联对账单号 / 费用 / 凭证", exact=True)
    search.fill(code)
    search.press("Enter")
    row = flow.page.locator("tbody tr[data-row-key]").filter(has=flow.page.get_by_text(code, exact=True))
    expect(row).to_have_count(1, timeout=flow.settings.timeout_ms)
    fields = ("id", "code", "supplierId", "serviceOrderId", "serviceOrderCode", "originalReconciliationId")
    with flow.page.expect_response(
        lambda r: r.request.method == "GET" and urlsplit(r.url).path.endswith(f"{EXPENSE_PATH}/{expense['id']}"),
        timeout=flow.settings.timeout_ms,
    ) as loaded:
        row.get_by_role("button", name="送审", exact=True).click()
    current = result_of(loaded.value, f"读取 {code} 送审详情")
    if (
        any(str(current.get(key)) != str(expense.get(key)) for key in fields)
        or current.get("state") != "submitted" or post_expense_amounts(current) != expected
    ):
        raise AssertionError(f"{code} 的平台待送审详情与供应商回执不一致")
    form = flow.page.get_by_role("dialog", name="审核后置申报费用", exact=True)
    expect(form.get_by_text(code, exact=True)).to_be_visible(timeout=flow.settings.timeout_ms)
    reviews = form.locator(".expense-review form")
    expect(reviews).to_have_count(len(expected), timeout=flow.settings.timeout_ms)
    for index, item in enumerate(current["items"]):
        review = reviews.nth(index)
        _, amount = expected[str(item["id"])]
        amount_field = flow.form_item(review, "供应商核定应付金额")
        flow.fill(amount_field, "input.ant-input-number-input", format(amount, ".2f"), "供应商核定应付金额")
        payer = flow.form_item(review, "费用承担方")
        payer.get_by_role("radio", name="平台承担", exact=True).check()
    note = f"自动化测试核对通过，按申报金额送审 {code}"
    flow.fill(flow.form_item(form, "内部核对 / 退回说明"), "textarea", note, "送审说明")
    try:
        with flow.page.expect_response(
            lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(f"{EXPENSE_PATH}/submitapproval"),
            timeout=max(35_000, flow.settings.timeout_ms),
        ) as saved:
            form.get_by_role("button", name="确认并提交 OA", exact=True).click()
        receipt = result_of(saved.value, f"{code} 平台送审")
        sent = saved.value.request.post_data_json
        lines = sent.get("reviews") or []
        if (
            str(sent.get("id")) != str(expense["id"]) or str(sent.get("version")) != str(current["version"])
            or sent.get("reason") != note or len(lines) != len(expected)
            or {str(line["expenseId"]): (line["costBearer"], Decimal(str(line["approvedAmount"]))) for line in lines}
            != {key: ("platform", amount) for key, (_, amount) in expected.items()}
            or any(str(receipt.get(key)) != str(expense.get(key)) for key in fields)
            or (
                receipt.get("state") != "effective" and not (
                    receipt.get("state") == "submitted" and str(receipt.get("approvalStatus")) in {"2", "3"}
                )
            )
        ):
            raise UncertainSubmissionError(f"{code} 后置费用送审回执无法核对")
    except (AssertionError, PlaywrightTimeoutError, ValueError) as error:
        raise UncertainSubmissionError(f"{code} 后置费用送审结果待核对，请勿重复送审") from error
    detail = flow.page.get_by_role("dialog").filter(has=flow.page.get_by_role("heading", name=code, exact=True))
    flow.click_text(detail, "button", "关闭", "后置费用详情缺少关闭按钮")
    expect(detail).to_be_hidden(timeout=flow.settings.timeout_ms)
    flow.logger.log(f"{code} 后置费用已送审")


def verify_post_expense_source(flow: TmsFlow, expense: dict) -> None:
    code = expense["code"]
    number = expense["serviceOrderCode"]
    expected = post_expense_amounts(expense)
    field = flow.page.get_by_role("textbox", name="服务单号", exact=True)
    field.fill(number)

    def matches(response: Response) -> bool:
        url = urlsplit(response.url)
        return (
            response.request.method == "GET" and url.path.endswith(SOURCES_PATH)
            and parse_qs(url.query).get("serviceOrderCode") == [number]
        )

    deadline = monotonic() + max(35, flow.settings.timeout_ms / 1000)
    while (remaining := deadline - monotonic()) > 0:
        try:
            with flow.page.expect_response(matches, timeout=min(flow.settings.timeout_ms, remaining * 1000)) as listing:
                field.press("Enter")
        except PlaywrightTimeoutError:
            continue
        sources = result_of(listing.value, f"查询 {code} 后置费用待入账")
        actual = {}
        for group in sources.get("items") or []:
            for item in group.get("fees") or [group]:
                expense_id = str(item.get("expenseId"))
                if expense_id not in expected:
                    continue
                if (
                    item.get("sourceType") != "post" or item.get("serviceOrderCode") != number
                    or str(item.get("serviceOrderId")) != str(expense["serviceOrderId"])
                    or str(item.get("supplierId")) != str(expense["supplierId"])
                    or str(item.get("originalReconciliationId")) != str(expense["originalReconciliationId"])
                    or expense_id in actual
                ):
                    raise AssertionError(f"{code} 的待入账费用 {expense_id} 归属不一致或重复")
                currency, amount = item.get("currencyCode"), Decimal(str(item["amount"]))
                declared_currency, declared_amount = expected[expense_id]
                if (currency, amount) != (declared_currency, declared_amount):
                    raise AssertionError(
                        f"{code} 待入账费用 {expense_id} 金额不符：申报 {declared_currency} {declared_amount:.2f}，"
                        f"待入账 {currency} {amount:.2f}"
                    )
                actual[expense_id] = (currency, amount)
        if actual == expected:
            row = flow.page.locator("tbody tr[data-row-key]").filter(
                has=flow.page.get_by_text(number, exact=True),
            ).filter(has=flow.page.get_by_text("后置费用", exact=True))
            require_visible(row, f"待入账页面未显示 {number} 的后置费用行", flow.settings.timeout_ms)
            amounts = "、".join(f"{currency} {amount:.2f}" for currency, amount in expected.values())
            flow.logger.log(f"{code} 已自动生效，{number} 待入账金额核对通过：{amounts}")
            return
        flow.page.wait_for_timeout(500)
    raise AssertionError(f"{code} 送审后未查到 {number} 全部后置费用待入账明细")


def run_followups(
    platform: TmsFlow, supplier: TmsFlow, bills: list[dict], supplier_id: str, service_orders: dict[str, str],
) -> None:
    targets = set(service_orders.values())
    bills_by_service = {}
    for bill in bills:
        for number in assert_bill_scope(bill, supplier_id, targets):
            if number in bills_by_service:
                raise AssertionError(f"{number} 归属多个已审批原账单")
            bills_by_service[number] = bill
    for number in service_orders.values():
        if number not in bills_by_service:
            platform.logger.log(f"{number} 原账单尚未完成审批，暂不能发起调整或后置费用")

    for bill in bills:
        numbers = assert_bill_scope(bill, supplier_id, targets)
        for direction in ("increase", "decrease"):
            completed_tab(platform, RECONCILIATION_PAGE)
            current, row = find_completed_bill(platform, bill, supplier_id, targets, "canStartAdjustment")
            if assert_bill_scope(current, supplier_id, targets) != numbers:
                raise AssertionError(f"{bill['code']} 的服务单范围在审批后发生变化")
            adjustment = submit_adjustment(platform, current, row, numbers, direction)
            verify_adjusted_amount(platform, current, adjustment, supplier_id, targets)

    post_expenses = []
    completed_tab(supplier, SUPPLIER_BILLS_PAGE)
    for number in service_orders.values():
        if number not in bills_by_service:
            continue
        bill = bills_by_service[number]
        current, row = find_completed_bill(supplier, bill, supplier_id, targets, "canDeclarePostExpense")
        ids = {
            str(item["serviceOrderId"]) for item in (current.get("items") or [])
            if item.get("serviceOrderCode") == number and item.get("serviceOrderId")
        }
        if len(ids) != 1:
            raise AssertionError(f"{number} 无法唯一定位首次结算服务单")
        post_expenses.append(declare_post_fee(supplier, current, row, number, next(iter(ids))))

    platform.page.get_by_role("tab", name=re.compile(r"^后置费用申报\s*[（(]")).click()
    for expense in post_expenses:
        submit_post_expense_approval(platform, expense)
    platform.page.get_by_role("tab", name=re.compile(r"^(待入账|待对账)\s*[（(]")).click()
    for expense in post_expenses:
        verify_post_expense_source(platform, expense)


def main(client_profile: int, platform_profile: int, supplier_profile: int) -> None:
    run_order_flow(
        client_profile=client_profile,
        platform_profile=platform_profile,
        supplier_profile=supplier_profile,
        default_fulfill=True,
        reconcile=partial(reconcile_order, followup=run_followups),
    )


if __name__ == "__main__":
    # 【对账后续】下单 → 派单 → 接单前归集 → 接单 → 海运放舱 → 三类服务异常流转 → 履约 → 供应商对账 → 原单审批 → 调增调减自动生效 → 原单金额核对 → 后置费用申报 → 平台送审 → 自动审批 → 待入账金额核对。
    # 客户端：1 = 小番薯公司，2 = 小番薯子公司
    # 平台端：1 = 李朋，2 = 管理员
    # 供应商：1 = 浙江酷普家居有限公司，2 = 浙江梦晨家纺有限公司，3 = 浙江小家电有限公司
    main(
        client_profile=1,
        platform_profile=2,
        supplier_profile=1,
    )
