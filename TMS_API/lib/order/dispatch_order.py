import requests

from TMS_API.conf.order_data import TEST_BOND_NAME, random_test_remark
from TMS_API.interface.account.account_api import Account_Api
from TMS_API.interface.order.order_api import Order_Api
from TMS_API.interface.order.service_order_api import ServiceOrder_Api
from TMS_API.lib.account.login import Login
from TMS_API.lib.order.create_order import Order
from TMS_API.lib.order.order_attachment import upload_test_pdf


class OrderDispatchError(RuntimeError):
    """订单查询或拆解派单失败。"""


def read_order_result(response, action, *, expect_result=True):
    if response.status_code != 200:
        message = f"{action}返回 HTTP {response.status_code}"
        try:
            error_body = response.json()
        except ValueError:
            error_body = None

        if isinstance(error_body, dict):
            code = error_body.get("code")
            detail = error_body.get("errorMessage") or error_body.get("validErrors") or error_body.get("message")
            if code:
                message += f"（{code}）"
            if detail:
                message += f"：{detail}"

        request_id = (
            response.headers.get("X-Request-ID")
            or response.headers.get("X-Correlation-ID")
            or response.headers.get("Traceparent")
        )
        if request_id:
            message += f" [请求标识 {request_id}]"
        raise OrderDispatchError(message)
    try:
        body = response.json()
    except ValueError:
        raise OrderDispatchError(f"{action}未返回有效 JSON") from None

    if not isinstance(body, dict):
        raise OrderDispatchError(f"{action}未返回业务响应")
    if body.get("code") != "Success":
        detail = body.get("errorMessage") or body.get("validErrors") or "服务端未返回失败原因"
        raise OrderDispatchError(f"{action}失败（{body.get('code')}）：{detail}")
    result = body.get("result")
    if expect_result and not isinstance(result, dict):
        raise OrderDispatchError(f"{action}未返回业务结果")
    return result


def find_named_id(rows, name_field, name, label):
    """从启用档案的模糊搜索结果中取唯一的同名档案。"""
    matches = [row for row in rows if (row.get(name_field) or "").strip().casefold() == name.casefold()]
    if not matches:
        raise ValueError(f"没有找到启用的{label}「{name}」")
    if len(matches) > 1:
        raise ValueError(f"{label}「{name}」重名，请明确指定 ID")
    if not matches[0].get("id"):
        raise RuntimeError(f"{label}「{name}」缺少档案 ID")
    return matches[0]["id"]


class OrderDispatch:
    @staticmethod
    def assignments_for_supplier(platform_headers, supplier_headers, serviceNames):
        """按启用服务的中文名和当前接单账号组装测试派单项。"""
        if isinstance(serviceNames, str):
            raise ValueError("请传入服务名称列表")
        names = [name.strip() for name in serviceNames]
        if not names or not all(names) or len({name.casefold() for name in names}) != len(names):
            raise ValueError("请传入一项或多项不重复的服务名称")

        supplier = read_order_result(Account_Api.get_current_user(supplier_headers), "查询当前接单供应商")
        supplier_id = supplier.get("supplierId")
        if supplier.get("userType") != 4 or not supplier_id:
            raise ValueError("接单账号未绑定供应商，请使用供应商账号登录")

        assignments = []
        for name in names:
            rows = []
            page_index = 1
            while True:
                page = read_order_result(Order_Api.get_service_page(platform_headers, name, page_index), f"查询服务 {name}")
                items = page.get("items") or []
                rows.extend(items)
                if not items or len(rows) >= page.get("totalCount", len(rows)):
                    break
                page_index += 1
            service_id = find_named_id(rows, "nameCn", name, "服务")
            assignment = {"serviceId": service_id, "supplierId": supplier_id}
            if service_id == 1:
                assignment.update(capacitySource="external", isTempExternal=True)
            assignments.append(assignment)
        return assignments

    @staticmethod
    def get_bond_id(headers, bond_name):
        bonds = read_order_result(Order_Api.get_bond_options(headers, bond_name), "查询 Bond 档案")
        return find_named_id(bonds.get("items") or [], "ior", bond_name, "Bond 档案")

    @staticmethod
    def get_order_id(headers, orderCode):
        """分页接口是模糊查询，按完整 TMS 订单号精确匹配。"""
        page_index = 1
        while True:
            page_resp = Order_Api.get_order_page(headers, orderCode, page_index)
            page_result = read_order_result(page_resp, "查询订单列表")
            for item in page_result.get("items") or []:
                if (item.get("orderCode") or "").casefold() == orderCode.casefold() and item.get("id"):
                    return item["id"]
            if not page_result.get("hasNextPages"):
                raise OrderDispatchError(f"找不到订单 {orderCode}，请核对单号及平台账号的数据范围")
            page_index += 1

    @staticmethod
    def get_clearance_draft_token(headers, orderId, *, test_reference=None, bondId=None):
        """读取可派清关草稿，按需为新建测试订单准备平台委托。"""
        clearance_resp = Order_Api.get_clearance_material(headers, orderId)
        clearance = read_order_result(clearance_resp, "查询清关委托")
        entrust = clearance.get("entrust") or {}
        if not (clearance.get("entrustAttachments") or entrust.get("files")):
            raise OrderDispatchError("客户清关委托缺少附件，请补齐后派单")
        if clearance.get("reviewRequired") or clearance.get("oceanBillChanged"):
            raise OrderDispatchError("平台清关草稿需要重新复核，请确认后派单")

        draft = clearance.get("draft")
        draft_token = clearance.get("draftToken")
        if draft and (draft.get("materials") or {}).get("files") and draft_token:
            return draft_token
        if test_reference is None or draft or draft_token:
            raise OrderDispatchError("平台清关委托缺少已复核的独立附件，请先保存资料再派单")

        fields = ("destinationCountryId", "destinationRegionId", "clearancePortId", "containerNo", "serviceOption")
        materials = {key: entrust[key] for key in fields if entrust.get(key) is not None}
        if not clearance.get("oceanBillRequired"):
            if not entrust.get("billNo"):
                raise OrderDispatchError("清关委托缺少提单号，请补齐后派单")
            materials["billNo"] = entrust["billNo"]
        if not clearance.get("entrustFingerprint"):
            raise OrderDispatchError("清关委托未返回复核标识，请重新读取订单资料")
        materials["files"] = [upload_test_pdf(headers, test_reference, "platform-clearance", private=True)]
        clearance_payload = {
            "materials": materials,
            "entrustFingerprint": clearance["entrustFingerprint"],
            "confirmReview": True,
        }
        if bondId is not None:
            clearance_payload["bondId"] = bondId
        save_resp = Order_Api.save_clearance_material(headers, orderId, clearance_payload)
        saved = read_order_result(save_resp, "保存平台清关委托")
        if not saved.get("draftToken") or saved.get("reviewRequired"):
            raise OrderDispatchError("平台清关委托未返回可用草稿版本")
        return saved["draftToken"]

    def dispatch_order_link(
        self, headers, assignments, *, orderId=None, orderCode=None,
        clearanceDraftToken=None, prepareTestClearance=False, bondId=None,
    ):
        """按已有主订单派单，适用于客户下单和第三方接口推送的订单。"""
        if (orderId is None) == (orderCode is None):
            raise ValueError("请传订单 ID 或完整 TMS 订单号，两者选一")
        if orderId is not None and (not str(orderId).isascii() or not str(orderId).isdigit() or int(orderId) == 0):
            raise ValueError("订单 ID 必须为正整数")
        if orderCode is not None and not orderCode.strip():
            raise ValueError("订单号不能为空")
        if not assignments:
            raise ValueError("至少指定一项待派服务和供应商")

        try:
            if orderId is None:
                orderId = self.get_order_id(headers, orderCode.strip())
            orderId = int(orderId)
            order_resp = Order_Api.get_order(headers, orderId)
            order_result = read_order_result(order_resp, "查询订单详情")
        except requests.RequestException as exc:
            raise OrderDispatchError(f"查询订单失败（{type(exc).__name__}）") from None

        if str(order_result.get("id")) != str(orderId):
            raise OrderDispatchError("订单详情与指定订单 ID 不一致")
        services = order_result.get("services") or []
        services_by_id = {str(service["serviceId"]): service for service in services}
        dispatch_assignments = []
        assigned_ids = set()
        has_clearance = False
        for assignment in assignments:
            dispatch_item = dict(assignment)
            service_code = dispatch_item.pop("serviceCode", None)
            service_id = dispatch_item.get("serviceId")
            if service_id is None and service_code is not None:
                matches = [
                    service for service in services
                    if (service.get("serviceCode") or "").casefold() == service_code.strip().casefold()
                ]
                if len(matches) != 1:
                    raise ValueError(f"订单中无法唯一匹配委托服务 {service_code}，请传 serviceId")
                service_id = matches[0]["serviceId"]

            service = services_by_id.get(str(service_id))
            if service is None:
                raise ValueError(f"订单未委托该服务（{service_id}）")
            if service_code and (service.get("serviceCode") or "").casefold() != service_code.strip().casefold():
                raise ValueError(f"服务 ID {service_id} 与服务编码 {service_code} 不一致")
            supplier_id = dispatch_item.get("supplierId")
            if not str(supplier_id).isascii() or not str(supplier_id).isdigit() or int(supplier_id) == 0:
                raise ValueError(f"服务 {service_id} 缺少有效供应商 ID")
            service_id = service["serviceId"]
            if service_id in assigned_ids:
                raise ValueError(f"服务 {service_id} 在本批次重复出现")
            assigned_ids.add(service_id)
            has_clearance = has_clearance or (service.get("serviceCode") or "").casefold() == "ic"
            dispatch_item.update(serviceId=service_id, supplierId=int(supplier_id))
            dispatch_assignments.append(dispatch_item)

        dispatch_payload = {"assignments": dispatch_assignments}
        if has_clearance:
            try:
                bond = order_result.get("bond") or {}
                confirmed_bond_id = bond.get("bondId")
                if bond.get("borrowBond") and not confirmed_bond_id:
                    if not str(bondId).isascii() or not str(bondId).isdigit() or int(bondId) == 0:
                        raise OrderDispatchError("订单需借用 Bond，请传入平台选定的 bondId")
                    bond_resp = Order_Api.assign_order_bond(headers, orderId, int(bondId))
                    confirmed_bond_id = read_order_result(bond_resp, "确认订单借用 Bond").get("bondId")
                    if confirmed_bond_id != int(bondId):
                        raise OrderDispatchError("平台未返回已确认的 Bond 档案")
                    clearanceDraftToken = None
                elif bondId is not None and str(confirmed_bond_id) != str(bondId):
                    raise OrderDispatchError("选定的 Bond 与订单当前借用方式或已确认档案不一致")

                if clearanceDraftToken is None:
                    test_reference = order_result.get("orderCode") if prepareTestClearance else None
                    clearanceDraftToken = self.get_clearance_draft_token(
                        headers, orderId, test_reference=test_reference, bondId=confirmed_bond_id,
                    )
            except requests.RequestException as exc:
                raise OrderDispatchError(f"准备清关派单资料失败（{type(exc).__name__}）") from None
        if clearanceDraftToken is not None:
            dispatch_payload["clearanceDraftToken"] = clearanceDraftToken
        try:
            dispatch_resp = Order_Api.dispatch_order(headers, orderId, dispatch_payload)
        except requests.RequestException as exc:
            raise OrderDispatchError(f"派单结果未知（{type(exc).__name__}），请查询订单 {orderId} 的服务单") from None
        return read_order_result(dispatch_resp, f"提交订单 {order_result.get('orderCode') or orderId} 的派单")

    def accept_service_orders_link(self, headers, serviceOrderIds, *, remark=None):
        """用供应商会话按服务单 ID 逐项接单，并回查处理后的状态。"""
        service_order_ids = []
        for service_order_id in serviceOrderIds:
            if not str(service_order_id).isascii() or not str(service_order_id).isdigit() or int(service_order_id) == 0:
                raise ValueError("服务单 ID 必须为正整数")
            service_order_ids.append(int(service_order_id))
        if not service_order_ids or len(set(service_order_ids)) != len(service_order_ids):
            raise ValueError("请传入一项或多项不重复的服务单 ID")

        for service_order_id in service_order_ids:
            try:
                detail_resp = ServiceOrder_Api.get_supplier_service_order(headers, service_order_id)
                detail = read_order_result(detail_resp, f"查询供应商服务单 {service_order_id}")
            except requests.RequestException as exc:
                raise OrderDispatchError(f"无法确认服务单 {service_order_id} 是否可接单（{type(exc).__name__}）") from None
            service_order = detail.get("serviceOrder") or {}
            if str(service_order.get("id")) != str(service_order_id) or service_order.get("status") != 1:
                raise OrderDispatchError(f"服务单 {service_order_id} 未处于待接单状态")

        accepted_ids = []
        accepted_orders = []
        for service_order_id in service_order_ids:
            accept_payload = {"remark": random_test_remark("供应商接单") if remark is None else remark}
            try:
                accept_resp = ServiceOrder_Api.accept_service_order(headers, service_order_id, accept_payload)
                read_order_result(accept_resp, f"接收服务单 {service_order_id}", expect_result=False)
                accepted_ids.append(service_order_id)
                detail_resp = ServiceOrder_Api.get_supplier_service_order(headers, service_order_id)
                detail = read_order_result(detail_resp, f"回查服务单 {service_order_id}")
                service_order = detail.get("serviceOrder") or {}
                if str(service_order.get("id")) != str(service_order_id) or service_order.get("status") != 2:
                    raise OrderDispatchError(f"服务单 {service_order_id} 接单后未查到待订舱或待申报状态")
                accepted_orders.append(service_order)
            except (requests.RequestException, OrderDispatchError) as exc:
                reason = str(exc) if isinstance(exc, OrderDispatchError) else type(exc).__name__
                raise OrderDispatchError(
                    f"服务单 {service_order_id} 的接单流程中断，已确认接单的 ID {accepted_ids}：{reason}"
                ) from None
        return accepted_orders

    def create_dispatch_accept_link(self, customer_headers, platform_headers, supplier_headers, assignments, *, bondId=None):
        """用三端会话创建订单、派单并接收本次新生成的服务单。"""
        service_ids = [item["serviceId"] for item in assignments]
        if bondId is None and 4 in service_ids:
            bondId = self.get_bond_id(platform_headers, TEST_BOND_NAME)
        create_result = Order().create_customer_order_link(
            customer_headers, serviceIds=service_ids,
        )
        print("已创建订单，单号", create_result["orderCode"])
        dispatch_result = self.dispatch_order_link(
            platform_headers, assignments, orderCode=create_result["orderCode"],
            prepareTestClearance=True, bondId=bondId,
        )
        print("已派单", dispatch_result["orderCode"], "订单状态", dispatch_result.get("statusName"))

        expected = {(item["serviceId"], item["supplierId"]) for item in assignments}
        assigned = [
            item for item in dispatch_result.get("serviceOrders") or []
            if (item.get("serviceId"), item.get("supplierId")) in expected and item.get("status") == 1
        ]
        if len(assigned) != len(expected) or {(item["serviceId"], item["supplierId"]) for item in assigned} != expected:
            raise OrderDispatchError("派单结果中的待接服务单与本次指派不一致")
        accepted_orders = self.accept_service_orders_link(supplier_headers, [item["id"] for item in assigned])
        for item in accepted_orders:
            status_name = "待订舱" if (item.get("serviceCode") or "").upper() == "FF" else "待申报"
            print("已接单", item["serviceOrderCode"], "状态", status_name)
        return {"orderId": create_result["id"], "orderCode": create_result["orderCode"], "serviceOrders": accepted_orders}


if __name__ == '__main__':
    assignments = [
        {"serviceId": 1, "supplierId": 19, "capacitySource": "external", "isTempExternal": True},
        {"serviceId": 3, "supplierId": 19},
        {"serviceId": 4, "supplierId": 19},
    ]
    customer_headers = Login.login("customer", customer_profile=1)
    platform_headers = Login.login("platform", tenant_name="HIGO")
    supplier_headers = Login.login("supplier", tenant_name="HIGO")
    OrderDispatch().create_dispatch_accept_link(
        customer_headers, platform_headers, supplier_headers, assignments,
    )
