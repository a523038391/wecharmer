"""接单后完成本次订单的订舱海运、报关和清关。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
import re
import sys
import tempfile
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError, expect

if __name__ == "__main__":
    sys.modules.setdefault("order_fulfillment_playwright", sys.modules[__name__])

from create_order_dispatch_playwright import (
    BEIJING_TIME,
    CONTAINER_TYPE,
    DELIVERY_PORT,
    DISCHARGE_PORT,
    OPTION_ITEMS,
    ORIGIN_PORT,
    SERVICE_CODES,
    SupplierAcceptFlow,
    TmsFlow,
    UncertainSubmissionError,
    first_visible,
    main as run_order_flow,
    make_container,
    require_visible,
    write_fixture,
)


COMPLETED = r"服务完成|已完成"
AWAITING_SUPPLEMENT = r"待补齐截单资料"
AWAITING_BILL = r"已补料\s*/\s*待出提单"
DECLARED = r"已申报\s*/\s*待出结果"
TEXT_INPUT = "input:not([type='search']):not([type='file']), textarea"
SO_RELEASE_PDF = Path("D:/guge/eddcff48-4f0b-4bd1-af9c-c49991f5dbd2 (2).pdf")


def open_row_action(
    flow: TmsFlow, row: Locator, action: str, *, dialog_name: str | re.Pattern[str] | None = None,
) -> Locator:
    direct = row.get_by_role("button", name=action, exact=True)
    if direct.is_visible():
        direct.click()
    else:
        row.get_by_role("button", name="更多操作", exact=True).click()
        menu = flow.page.locator(".table-action-dropdown:visible:not(.ant-dropdown-hidden):not(.ant-slide-up-leave)")
        menu.get_by_role("menuitem", name=action, exact=True).click()
    dialog = flow.page.get_by_role("dialog", name=dialog_name or action, exact=True)
    return require_visible(dialog, f"未打开「{action}」表单", flow.settings.timeout_ms)


def expect_status(row: Locator, status: str) -> None:
    cell = row.get_by_role("cell").filter(has_text=re.compile(rf"^\s*(?:{status})\s*$"))
    expect(cell.first).to_be_visible(timeout=24_000)


def submit_form(
    flow: TmsFlow, form: Locator, button: str, action: str, number: str,
    *, row: Locator | None = None, next_status: str = "",
) -> None:
    target = form.get_by_role("button", name=re.compile(r"^\s*" + r"\s*".join(button) + r"\s*$"))
    expect(target).to_be_enabled(timeout=25_000)
    flow.logger.log(f"{number}：{action}")
    target.click()
    try:
        form.wait_for(state="hidden", timeout=24_000)
        if row is not None:
            expect_status(row, next_status)
    except (PlaywrightTimeoutError, AssertionError) as error:
        messages = [
            message.strip()
            for message in flow.page.locator(
                ".ant-message-error:visible, .ant-notification-notice-error:visible, "
                ".app-field-error:visible, .ant-form-item-explain-error:visible"
            ).all_inner_texts()
            if message.strip()
        ]
        if messages:
            raise AssertionError(f"{number} {action}失败：{'；'.join(dict.fromkeys(messages))}") from error
        raise UncertainSubmissionError(f"{number} {action}结果待核对，请勿重复提交") from error


def fill_empty(flow: TmsFlow, root: Locator, selector: str, value: str, label: str) -> None:
    field = require_visible(root.locator(selector), f"缺少「{label}」输入框", flow.settings.timeout_ms)
    if field.is_editable() and not field.input_value().strip():
        flow.fill(root, selector, value, label)


def choose_empty(flow: TmsFlow, form: Locator, label: str, choice: str | None = None) -> None:
    item = flow.form_item(form, label)
    control = first_visible(item.locator(".ant-select:not(.ant-select-disabled)"))
    if control is None or control.locator(".ant-select-selection-item").count():
        return
    if choice is not None:
        flow.choose(form, label, choice)
        return
    control.locator(".ant-select-selector").click()
    listbox_id = control.get_by_role("combobox").get_attribute("aria-controls")
    dropdown = flow.page.locator(".ant-select-dropdown:visible").filter(
        has=flow.page.locator(f'[role="listbox"][id="{listbox_id}"]'),
    )
    option = require_visible(dropdown.locator(OPTION_ITEMS), f"「{label}」没有可选项", flow.settings.timeout_ms)
    option.click()
    expect(control.locator(".ant-select-selection-item")).not_to_be_empty()


def select_date(flow: TmsFlow, form: Locator, label: str, day: date, *, with_time: bool = False) -> None:
    value = day.isoformat()
    field = flow.form_item(form, label).locator(".ant-picker input")
    if not field.is_enabled() or field.input_value().strip():
        return
    field.click()
    popups = flow.page.locator(".ant-picker-dropdown:visible:not(.ant-picker-dropdown-hidden):not([class*='-leave'])")
    cell = require_visible(
        popups.locator(f'.ant-picker-cell[title="{value}"]:not(.ant-picker-cell-disabled) .ant-picker-cell-inner:visible'),
        f"「{label}」日历中没有可选日期 {value}", flow.settings.timeout_ms,
    )
    cell.click(timeout=flow.settings.timeout_ms)
    if with_time:
        popups.locator(".ant-picker-ok button").click(timeout=flow.settings.timeout_ms)
    expect(field).to_have_value(re.compile(rf"^{value}" + (r"\s+\d{2}:\d{2}" if with_time else "$")))
    expect(popups).to_have_count(0)


def upload_test_pdf(
    flow: TmsFlow, item: Locator, label: str, reference: str, filename: str, *, append: bool = False,
) -> None:
    field = item.locator("input[type='file']")
    expect(field).to_have_count(1)
    file_name = f"{filename}-{reference}-TEST.pdf"
    if append:
        existing_file = item.get_by_text(file_name, exact=True)
        enabled_input = item.locator("input[type='file']:enabled")
        # 申报单弹窗加载期间会先禁用文件输入框。
        enabled_input.or_(existing_file).first.wait_for(state="attached", timeout=flow.settings.timeout_ms)
        if existing_file.count():
            return
    else:
        download = item.get_by_role("link", name=re.compile(r"^下载"))
        if not field.is_enabled() or item.locator(".ant-upload-list-item").count() or download.count():
            return
    with tempfile.TemporaryDirectory(prefix="tms-fulfillment-") as folder:
        path = Path(folder) / file_name
        write_fixture(path, reference, filename)
        flow.logger.log(f"上传「{label}」测试 PDF")
        upload_pdf(item, field, path)


def upload_pdf(item: Locator, field: Locator, path: Path) -> None:
    field.set_input_files(path)
    uploaded = item.locator(".ant-upload-list-item-done").filter(has_text=path.name)
    custom_download = item.get_by_role("link", name=f"下载 {path.name}", exact=True)
    expect(uploaded.or_(custom_download).first).to_be_visible(timeout=25_000)


def release_space(
    supplier: SupplierAcceptFlow, row: Locator, number: str, reference: str,
) -> None:
    if not SO_RELEASE_PDF.is_file():
        raise FileNotFoundError(f"SO放舱单附件不存在：{SO_RELEASE_PDF}")
    expect_status(row, "待订舱")
    form = open_row_action(supplier, row, "确认放舱")
    expect(form.get_by_role("button", name="确认提交")).to_be_enabled()
    suffix = reference[-10:]
    for label, value in (
        ("提单号", f"TMSQ{suffix}"),
        ("业务编号", f"QA-BIZ-{suffix}"),
        ("订舱编号", f"QA-SO-{suffix}"),
        ("船名", f"TP TEST VESSEL {suffix}"),
        ("航次", f"QA{suffix[-6:]}E"),
        ("中转港代码", "CNSHA"),
        ("进港码头", "QA TEST TERMINAL"),
        ("港口费用结算代码", f"QA-{suffix}"),
        ("刷箱链接", "https://example.com/tms-test"),
        ("放舱备注", f"自动化测试放舱 {reference}"),
    ):
        fill_empty(supplier, supplier.form_item(form, label), TEXT_INPUT, value, label)
    for label in (
        "起运港免堆期", "起运港免箱期",
        "卸货港免堆期", "卸货港免箱期",
        "交货地免堆期", "交货地免箱期",
    ):
        fill_empty(supplier, supplier.form_item(form, label), "input.ant-input-number-input", "7", label)
        choose_empty(supplier, form, label, "自然日")
    carrier = supplier.form_item(form, "船公司").locator(".ant-select-selection-item")
    if "马士基" not in [value.strip() for value in carrier.all_inner_texts()]:
        supplier.choose(form, "船公司", "马士基")
    expect(carrier).to_have_text("马士基")
    for label, choice in (
        ("起运港 PORT OF LOADING", ORIGIN_PORT[1]),
        ("卸货港 PORT OF DISCHARGE", DISCHARGE_PORT[1]),
        ("交货地 PLACE OF DELIVERY", DELIVERY_PORT[1]),
        ("柜型", CONTAINER_TYPE),
    ):
        choose_empty(supplier, form, label, choice)
    today = datetime.now(BEIJING_TIME).date()
    for label in ("截单时间", "截港时间", "截关时间"):
        select_date(supplier, form, label, today, with_time=True)
    select_date(supplier, form, "ETD 时间", today)
    if form.get_by_text("ETA（预计到港日）", exact=True).is_visible():
        select_date(supplier, form, "ETA（预计到港日）", today)
    so_attachment = supplier.form_item(form, "SO放舱单")
    so_input = so_attachment.locator("input[type='file']")
    expect(so_input).to_be_enabled()
    supplier.logger.log(f"上传「SO放舱单」{SO_RELEASE_PDF.name}")
    upload_pdf(so_attachment, so_input, SO_RELEASE_PDF)
    upload_test_pdf(supplier, supplier.form_item(form, "放舱附件"), "放舱附件", reference, "SPACE-RELEASE")
    submit_form(supplier, form, "确认提交", "确认放舱", number, row=row, next_status=AWAITING_SUPPLEMENT)


def submit_supplement(
    client: TmsFlow, order_code: str, reference: str, container_no: str,
) -> None:
    client.open("/client-portal/order")
    client.page.get_by_role("textbox", name="订单号", exact=True).fill(order_code)
    client.click_text(client.page, "button", "查询", "客户端订单列表没有查询按钮")
    row = client.page.locator(".order-list-table tbody tr[data-row-key]").filter(has_text=reference)
    row = require_visible(row, f"客户端未找到订单 {order_code} / {reference}", client.settings.timeout_ms)
    expect(row).to_contain_text(order_code)
    form = open_row_action(client, row, "提交截单资料")
    prepare_supplement_bill_type(client, form, order_code)
    for label, value in (
        ("发货人", f"TP TEST SHIPPER {reference[-10:]}"),
        ("通知人", f"TP TEST NOTIFY PARTY {reference[-10:]}"),
        ("AN接收邮箱", f"tms.an.{reference[-10:]}@example.invalid"),
        ("运输条款", "CY/CY"),
    ):
        fill_empty(client, client.form_item(form, label), TEXT_INPUT, value, label)
    fill_supplement_consignee(client, form, reference)
    for cargo in form.locator(".supplement-cargo-row:visible").all():
        for label, value in (("中文品名", "自动化测试纸箱"), ("英文品名", "Test Cartons"), ("HS Code", "481910")):
            fill_empty(client, cargo, f'input[aria-label="{label}"]', value, label)
    fill_empty(client, form, ".supplement-shipping-marks textarea", f"TEST MARKS {reference}", "唛头")
    boxes = form.locator(".supplement-container-card:visible")
    expect(boxes.first).to_be_visible()
    for index, box in enumerate(boxes.all()):
        number = make_container() if index else container_no
        fill_container(client, box, number, f"{reference[-10:]}-{index + 1}")
    upload_test_pdf(client, client.form_item(form, "舱单附件"), "舱单附件", reference, "MANIFEST")
    other = form.locator(".ant-form-item").filter(
        has=client.page.locator("input[type='file']"),
        has_not=client.page.locator(".ant-form-item-label"),
    )
    upload_test_pdf(client, other, "其他附件", reference, "SUPPLEMENT")
    submit_form(client, form, "确认提交", "提交截单资料", order_code)


def fill_supplement_consignee(client: TmsFlow, form: Locator, reference: str) -> None:
    suffix = reference[-10:]
    name = f"TP TEST CONSIGNEE {suffix}"
    name_label = first_visible(form.locator(".ant-form-item-label label").filter(
        has_text=re.compile(r"^收货人名称(?:[（(]抬头[）)])?$"),
    ))
    if name_label is not None:
        for label, selector, value in (
            (name_label.inner_text().strip(), "input[type='text']", name),
            ("EIN", "input[type='text']", "00-0000000"),
            ("完整地址", "textarea", "100 Test Logistics Way, Los Angeles, CA 90001, USA"),
            ("电话", "input:not([type='checkbox'])", f"+1 202-555-01{suffix[-2:]}"),
            ("具体联系人", "input[type='text']", f"TP TEST CONTACT {suffix}"),
            ("邮箱", "input:not([type='checkbox'])", f"tms.consignee.{suffix}@example.invalid"),
        ):
            fill_empty(client, client.form_item(form, label), selector, value, label)
    else:
        bond_consignee = form.locator(".ant-descriptions").filter(
            has=client.page.get_by_role("checkbox", name="EIN 不显示在提单里", exact=True),
        )
        if not bond_consignee.is_visible():
            fill_empty(client, client.form_item(form, "收货人"), TEXT_INPUT, name, "收货人")
            return

    for label in ("EIN", "电话"):
        checkbox = form.get_by_role("checkbox", name=f"{label} 不显示在提单里", exact=True)
        checkbox.check(timeout=client.settings.timeout_ms)
        expect(checkbox).to_be_checked()


def prepare_supplement_bill_type(client: TmsFlow, form: Locator, order_code: str) -> None:
    item = client.form_item(form, "提单类型")
    ready = item.locator(".ant-select:visible:not(.ant-select-disabled):not(.ant-select-loading)")
    retry = item.get_by_role("button", name="重新获取", exact=True)
    timeout = client.settings.timeout_ms
    try:
        ready.or_(retry).first.wait_for(state="visible", timeout=timeout)
        if retry.is_visible():
            client.logger.log(f"{order_code} 提单类型加载失败，重新获取一次")
            retry.click(timeout=timeout)
        ready.wait_for(state="visible", timeout=timeout)
    except PlaywrightTimeoutError as error:
        hint = " ".join(item.locator(".ant-form-item-extra:visible").all_inner_texts()).strip()
        raise AssertionError(f"{order_code} 无法加载可选提单类型：{hint or '请核对客户提单类型配置'}") from error
    choose_empty(client, form, "提单类型", "电放提单")


def fill_container(client: TmsFlow, box: Locator, container_no: str, seal_suffix: str) -> None:
    for label, value in (
        ("箱号", container_no),
        ("封号", f"TEST{seal_suffix}"),
        ("件数 CTNS", "10"),
        ("毛重 KGS", "100"),
        ("体积 CBM", "1"),
    ):
        fill_empty(client, box, f'input[aria-label="{label}"]', value, label)


def finish_customs(
    supplier: SupplierAcceptFlow, code: str, number: str, supplier_name: str, reference: str,
) -> None:
    row = supplier.find_service_row(code, number, supplier_name)
    expect_status(row, "待申报")
    form = open_row_action(supplier, row, "确认申报")
    is_clearance = code == "IC"
    label = "申报编号 / 清关单号" if is_clearance else "海关编号"
    fill_empty(supplier, supplier.form_item(form, label), TEXT_INPUT, f"{code}{reference[-10:]}", label)
    if is_clearance:
        select_date(supplier, form, "申报时间", datetime.now(BEIJING_TIME).date(), with_time=True)
    fill_empty(supplier, supplier.form_item(form, "备注"), "textarea", f"自动化测试申报 {reference}", "备注")
    upload_test_pdf(supplier, supplier.form_item(form, "上传附件"), "上传附件", reference, f"{code}-DECLARATION")
    submit_form(supplier, form, "确认提交", f"{SERVICE_CODES[code]}确认申报", number, row=row, next_status=DECLARED)
    form = open_row_action(supplier, row, "确认放行")
    fill_empty(supplier, supplier.form_item(form, "备注"), "textarea", f"自动化测试放行 {reference}", "备注")
    upload_test_pdf(supplier, supplier.form_item(form, "上传附件"), "上传附件", reference, f"{code}-RELEASE")
    submit_form(supplier, form, "确认提交", f"{SERVICE_CODES[code]}确认放行", number, row=row, next_status=COMPLETED)


def upload_bill_draft(supplier: SupplierAcceptFlow, row: Locator, number: str, reference: str) -> None:
    action = "上传提单草稿"
    service_id = row.get_attribute("data-row-key")
    if not service_id or not service_id.isdigit():
        raise AssertionError(f"{number} 无法唯一定位海运服务单 ID")
    form = open_row_action(supplier, row, action)
    note = supplier.form_item(form, "备注")
    field = note.locator("textarea")
    expect(field).to_be_editable(timeout=supplier.settings.timeout_ms)
    upload_test_pdf(supplier, supplier.form_item(form, "提单草稿附件"), "提单草稿附件", reference, "BILL-DRAFT")
    fill_empty(supplier, note, "textarea", f"自动化测试提单草稿 {number} / {reference}", "提单草稿备注")
    remark = field.input_value()
    try:
        with supplier.page.expect_response(
            lambda response: response.request.method == "PUT"
            and urlsplit(response.url).path.endswith(f"/order/serviceorder/{service_id}/bill-draft"),
            timeout=max(35_000, supplier.settings.timeout_ms),
        ) as saved:
            submit_form(supplier, form, "保存", action, number, row=row, next_status=AWAITING_BILL)
        response = saved.value
        request = response.request.post_data_json
        result = response.json()
        if not response.ok or result.get("status") not in (200, True):
            raise AssertionError(f"{number} 提单草稿保存失败：{result.get('errorMessage') or response.status}")
        attachments = request.get("attachments")
        if attachments is None:
            attachments = [request.get("attachment")]
        if (
            str(request.get("id")) != service_id or request.get("remark") != remark
            or not isinstance(attachments, list)
            or not any(isinstance(attachment, dict) and attachment.get("fileUrl") for attachment in attachments)
        ):
            raise UncertainSubmissionError(f"{number} 的提单草稿保存回执无法核对")
    except (PlaywrightTimeoutError, ValueError) as error:
        raise UncertainSubmissionError(f"{number} 提单草稿保存结果待核对，请勿重复提交") from error
    detail = supplier.page.get_by_role("dialog", name="对单 / 出提单详情")
    if detail.is_visible():
        detail.get_by_role("button", name="Close", exact=True).click()
        expect(detail).to_be_hidden(timeout=supplier.settings.timeout_ms)
    supplier.logger.log(f"{number} 提单草稿已保存")


def upload_bill_declaration(supplier: SupplierAcceptFlow, row: Locator, number: str, reference: str) -> None:
    action = "上传申报单"
    title = re.compile(r"^(?:上传|编辑)申报单$")
    form = open_row_action(supplier, row, action, dialog_name=title)
    attachment_label = "申报单附件"
    filename = f"BILL-DECLARATION-{reference}-TEST.pdf"
    attachment_item = supplier.form_item(form, attachment_label)
    upload_test_pdf(supplier, attachment_item, attachment_label, reference, "BILL-DECLARATION", append=True)
    expect(attachment_item.get_by_text(filename, exact=True).first).to_be_visible()
    note = supplier.form_item(form, "备注")
    fill_empty(supplier, note, "textarea", f"自动化测试申报单 {number} / {reference}", "申报单备注")
    remark = note.locator("textarea").input_value()
    submit_form(supplier, form, "保存", action, number, row=row, next_status=AWAITING_BILL)
    try:
        detail = supplier.page.get_by_role("dialog", name="对单 / 出提单详情")
        timeout = supplier.settings.timeout_ms
        expect(detail.get_by_text(number, exact=True)).to_be_visible(timeout=timeout)
        expect(detail.get_by_role("link", name=f"下载 {filename}", exact=True)).to_be_visible(timeout=timeout)
        expect(detail.get_by_text(remark, exact=True)).to_be_visible(timeout=timeout)
        detail.get_by_role("button", name="Close", exact=True).click()
        expect(detail).to_be_hidden(timeout=timeout)
    except (AssertionError, PlaywrightTimeoutError) as error:
        raise UncertainSubmissionError(f"{number} 申报单保存后无法在对单详情核对附件和备注") from error
    supplier.logger.log(f"{number} 申报单附件和备注已保存并核对")


def upload_isf_information(supplier: SupplierAcceptFlow, row: Locator, number: str, reference: str) -> None:
    action = "上传ISF信息"
    title = re.compile(r"^(?:上传|编辑)\s*ISF\s*信息$")
    attachment_label = "ISF信息附件"
    filename = f"ISF-{reference}-TEST.pdf"
    timeout = supplier.settings.timeout_ms
    form = open_row_action(supplier, row, action, dialog_name=title)
    attachment = supplier.form_item(form, attachment_label)
    note = supplier.form_item(form, "备注")
    note_input = note.locator("textarea")
    download = attachment.get_by_role("link", name=f"下载 {filename}", exact=True)
    if download.is_visible() and note_input.input_value().strip():
        supplier.click_text(form, "button", "取消", "ISF 信息弹窗缺少取消按钮")
        expect(form).to_be_hidden(timeout=timeout)
        supplier.logger.log(f"{number} ISF 信息已存在，附件和备注已核对")
        return

    upload_test_pdf(supplier, attachment, attachment_label, reference, "ISF", append=True)
    expect(attachment.get_by_text(filename, exact=True).first).to_be_visible(timeout=timeout)
    fill_empty(supplier, note, "textarea", f"自动化测试 ISF 信息 {number} / {reference}", "ISF 信息备注")
    remark = note_input.input_value()
    submit_form(supplier, form, "保存", action, number, row=row, next_status=AWAITING_BILL)
    try:
        detail = supplier.page.get_by_role("dialog", name="对单 / 出提单详情")
        if detail.is_visible():
            detail.get_by_role("button", name="Close", exact=True).click()
            expect(detail).to_be_hidden(timeout=timeout)
        saved = open_row_action(supplier, row, action, dialog_name=title)
        saved_attachment = supplier.form_item(saved, attachment_label)
        expect(saved_attachment.get_by_role("link", name=f"下载 {filename}", exact=True)).to_be_visible(timeout=timeout)
        expect(supplier.form_item(saved, "备注").locator("textarea")).to_have_value(remark, timeout=timeout)
        supplier.click_text(saved, "button", "取消", "ISF 信息弹窗缺少取消按钮")
        expect(saved).to_be_hidden(timeout=timeout)
    except (AssertionError, PlaywrightTimeoutError) as error:
        raise UncertainSubmissionError(f"{number} ISF 信息保存后无法核对附件和备注") from error
    supplier.logger.log(f"{number} ISF 信息附件和备注已保存并核对")


def run_fulfillment(
    supplier: SupplierAcceptFlow, client_page: Page, order_code: str, reference: str,
    service_orders: dict[str, str], supplier_name: str, container_no: str,
    *, space_released: bool = False,
) -> None:
    ocean_number = service_orders["FF"]
    if not space_released:
        row = supplier.find_service_row("FF", ocean_number, supplier_name)
        release_space(supplier, row, ocean_number, reference)
    client = TmsFlow(client_page, supplier.settings, supplier.logger)
    submit_supplement(client, order_code, reference, container_no)
    try:
        row = supplier.find_service_row("FF", ocean_number, supplier_name)
        expect_status(row, AWAITING_BILL)
    except AssertionError as error:
        raise UncertainSubmissionError(f"{ocean_number} 未确认截单资料已提交，请按订单号 {order_code} 核对") from error
    upload_bill_draft(supplier, row, ocean_number, reference)
    upload_bill_declaration(supplier, row, ocean_number, reference)
    upload_isf_information(supplier, row, ocean_number, reference)
    form = open_row_action(supplier, row, "确认出提单")
    expect(form.get_by_role("button", name=re.compile(r"^确\s*定$"))).to_be_enabled()
    fill_empty(supplier, supplier.form_item(form, "备注"), TEXT_INPUT, f"自动化测试出提单 {reference}", "备注")
    upload_test_pdf(supplier, supplier.form_item(form, "提单附件"), "提单附件", reference, "BILL-OF-LADING")
    submit_form(supplier, form, "确定", "确认出提单", ocean_number, row=row, next_status=COMPLETED)
    for code in ("EC", "IC"):
        finish_customs(supplier, code, service_orders[code], supplier_name, reference)
    supplier.logger.log(f"{order_code} 的海运、报关、清关均已完成")


def main(client_profile: int, platform_profile: int, supplier_profile: int) -> None:
    run_order_flow(
        client_profile=client_profile,
        platform_profile=platform_profile,
        supplier_profile=supplier_profile,
        default_fulfill=True,
    )


if __name__ == "__main__":
    # 【三端履约】下单 → 派单 → 接单 → 海运确认放舱 → 三类服务异常流转及结案 → 三项服务完成 → 平台填写实际业务日期。
    # 客户端：1 = 小番薯公司，2 = 小番薯子公司
    # 平台端：1 = 李朋，2 = 管理员
    # 供应商：1 = 浙江酷普家居有限公司，2 = 浙江梦晨家纺有限公司
    run_count = 1 if "--check" in sys.argv[1:] else 1
    failed_runs: list[int] = []
    for run_number in range(1, run_count + 1):
        if run_count > 1:
            print(f"\n========== 第 {run_number}/{run_count} 次 ==========", flush=True)
        try:
            main(
                client_profile=1,
                platform_profile=2,
                supplier_profile=1,
            )
        except Exception as error:
            if run_count == 1:
                raise
            failed_runs.append(run_number)
            print(f"第 {run_number} 次失败（{type(error).__name__}）：{error}", flush=True)
            traceback.print_exc()

    if run_count > 1:
        print(f"\n批量执行结束：成功 {run_count - len(failed_runs)} 次，失败 {len(failed_runs)} 次。", flush=True)
    if failed_runs:
        print(f"失败轮次：{', '.join(map(str, failed_runs))}", flush=True)
        raise SystemExit(1)
