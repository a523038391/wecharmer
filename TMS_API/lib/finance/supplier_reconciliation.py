from datetime import date, datetime, timedelta
from time import monotonic, sleep

import requests

from TMS_API.conf.order_data import random_test_remark
from TMS_API.interface.finance.supplier_reconciliation_api import SupplierReconciliation_Api
from TMS_API.lib.account.login import Login
from TMS_API.lib.order.dispatch_order import OrderDispatch, read_order_result
from TMS_API.lib.order.order_fulfillment import BEIJING_TIME, OrderFulfillment


CYCLE_NAMES = {"cash": "票结", "weekly": "周结", "monthly": "月结"}
DATE_FIELDS = {
    "actualSailingDate": "实际开船",
    "actualDischargeDate": "实际到港（卸货港）",
    "actualArrivalDate": "实际交货（交货地）",
}
READY_REASONS = {"ready", "expense_missing", ""}


def target_business_date(source, today):
    """取当前已可归集的最近归属期对应的上海业务日。"""
    cycle = source.get("cycle")
    if cycle == "cash":
        return today
    if cycle not in ("weekly", "monthly"):
        raise ValueError(f"未知供应商结算方式 {cycle!r}")
    offset_field = "weekOffset" if cycle == "weekly" else "monthOffset"
    offset = source.get(offset_field)
    if type(offset) is not int or offset not in (0, 1, 2):
        raise ValueError(f"{CYCLE_NAMES[cycle]}缺少有效的归属期偏移 {offset_field}")
    if cycle == "weekly":
        return today - timedelta(days=today.weekday(), weeks=offset + 1)

    month = today.year * 12 + today.month - 1 - (offset + 1)
    year, month_index = divmod(month, 12)
    return date(year, month_index + 1, 1)


def same_service(row, service):
    return (
        str(row.get("serviceOrderId")) == str(service["id"])
        and row.get("serviceOrderCode") == service["serviceOrderCode"]
    )


class SupplierReconciliation:
    @staticmethod
    def _pages(fetch, headers, number, action):
        page_index = 1
        count = 0
        while True:
            page = read_order_result(fetch(headers, number, page_index), action)
            rows = page.get("items") or []
            yield from rows
            count += len(rows)
            if not rows or count >= page.get("totalCount", count):
                return
            page_index += 1

    def find_first_settlement(self, headers, service):
        """精确匹配本次的服务单，优先使用待入账来源。"""
        number = service["serviceOrderCode"]
        supplier_id = service.get("supplierId")
        if not supplier_id:
            raise RuntimeError(f"{number} 未确认接单供应商，无法核对首次结算来源")
        rows = self._pages(SupplierReconciliation_Api.get_first_sources, headers, number, f"查询 {number} 待入账")
        matches = [row for row in rows if same_service(row, service) and row.get("sourceType") == "first"]
        if len(matches) > 1:
            raise RuntimeError(f"{number} 有多条首次结算来源，无法唯一定位")
        if matches:
            source = matches[0]
            if str(source.get("supplierId")) != str(supplier_id):
                raise RuntimeError(f"{number} 的结算来源与接单供应商不一致")
            return source, None

        bills = self._pages(SupplierReconciliation_Api.get_first_reconciliations, headers, number, f"查询 {number} 对账单")
        for bill in bills:
            lines = (bill.get("items") or []) + (bill.get("pendingServices") or [])
            if str(bill.get("supplierId")) == str(supplier_id) and any(same_service(row, service) for row in lines):
                return None, bill
        return None, None

    def wait_for_first_settlement(self, headers, service, *, business_date=None):
        deadline = monotonic() + 20
        while True:
            source, bill = self.find_first_settlement(headers, service)
            if bill is not None or source is not None and (
                business_date is None or source.get("businessDate") == business_date
            ):
                return source, bill
            if monotonic() >= deadline:
                if source is not None:
                    return source, None
                raise RuntimeError(f"未查到 {service['serviceOrderCode']} 的首次结算来源或对应对账单")
            sleep(1)

    @staticmethod
    def save_entry_date(headers, service, node, day):
        number = service["serviceOrderCode"]
        service_order_id = service["id"]
        current = read_order_result(SupplierReconciliation_Api.get_business_dates(headers, service_order_id), f"读取 {number} 业务日期")
        if str(current.get("serviceOrderId")) != str(service_order_id) or current.get("version") is None:
            raise RuntimeError(f"{number} 的业务日期响应缺少正确的服务单 ID 或版本")

        existing = {item["node"]: item.get("date") for item in current.get("items") or []}
        if existing.get(node) == day:
            return
        items = [
            {"node": key, "date": existing[key]} for key in DATE_FIELDS if key != node and existing.get(key)
        ]
        items.append({"node": node, "date": day})
        payload = {
            "serviceOrderId": service_order_id,
            "version": current["version"],
            "items": items,
            "reason": random_test_remark(f"{number} 修正{DATE_FIELDS[node]}"),
        }
        saved = read_order_result(SupplierReconciliation_Api.save_business_dates(headers, payload), f"保存 {number} 业务日期")
        saved_dates = {item["node"]: item.get("date") for item in saved.get("items") or []}
        if str(saved.get("serviceOrderId")) != str(service_order_id) or any(
            saved_dates.get(item["node"]) != item["date"] for item in items
        ):
            raise RuntimeError(f"{number} 保存回执与本次日期不符，请回查后再继续")

    def prepare_business_dates_link(self, platform_headers, fulfillment_result):
        """按本次完服服务单的冻结结算规则维护日期并核对可归集状态。"""
        order = fulfillment_result["order"]
        services = fulfillment_result["serviceOrders"]
        if order.get("status") != 3 or not services or any(item.get("status") != 5 for item in services):
            raise ValueError("请先完成本次订单的所有服务，再维护待归集日期")

        platform_services = {str(item["id"]): item for item in order.get("serviceOrders") or []}
        settlement_services = []
        for service in services:
            number = service["serviceOrderCode"]
            platform_service = platform_services.get(str(service["id"]))
            if platform_services and (not platform_service or platform_service.get("serviceOrderCode") != number):
                raise RuntimeError(f"{number} 与平台订单详情中的服务单不一致")
            supplier_id = platform_service.get("supplierId") if platform_service else service.get("supplierId")
            if not supplier_id:
                raise RuntimeError(f"平台订单详情未返回 {number} 的接单供应商")
            if service.get("supplierId") and str(service["supplierId"]) != str(supplier_id):
                raise RuntimeError(f"{number} 的履约结果与平台订单的接单供应商不一致")
            settlement_services.append({**service, "supplierId": supplier_id})

        today = datetime.now(BEIJING_TIME).date()
        plan = []
        results = []
        for service in settlement_services:
            number = service["serviceOrderCode"]
            source, bill = self.wait_for_first_settlement(platform_headers, service)
            if bill is not None:
                print(number, "已归集", bill["code"])
                results.append({"serviceOrderCode": number, "reconcileCode": bill["code"]})
                continue
            entry_node = source.get("entryNode")
            node = "actualArrivalDate" if entry_node == "actualDeliveryDate" else entry_node
            if node not in DATE_FIELDS and node != "actualCompletionDate":
                raise RuntimeError(f"{number} 的入账节点 {entry_node!r} 无法维护")
            target = source.get("businessDate") if node == "actualCompletionDate" else target_business_date(source, today).isoformat()
            if not target:
                raise RuntimeError(f"{number} 缺少系统实际完服日")
            plan.append((service, node, target, source["cycle"]))

        for service, node, target, cycle in plan:
            number = service["serviceOrderCode"]
            if node in DATE_FIELDS:
                self.save_entry_date(platform_headers, service, node, target)
            source, bill = self.wait_for_first_settlement(platform_headers, service, business_date=target)
            if bill is not None:
                print(number, CYCLE_NAMES[cycle], "已归集", bill["code"])
                results.append({"serviceOrderCode": number, "reconcileCode": bill["code"], "businessDate": target})
                continue

            collection_date = source.get("collectionStartDate")
            reason = source.get("reason") or ""
            if source.get("businessDate") != target or not collection_date or date.fromisoformat(collection_date) > today:
                raise RuntimeError(f"{number} 当前未达到归集日期，业务日期 {source.get('businessDate') or '空'}，"
                                   f"最早归集日 {collection_date or '未确定'}，原因 {reason or '待查'}")
            if reason not in READY_REASONS:
                raise RuntimeError(f"{number} 的日期已达到归集条件，系统仍返回 {reason}")

            label = DATE_FIELDS.get(node, "实际完服日")
            print(number, CYCLE_NAMES[cycle], label, target, "最早可归集日", collection_date)
            results.append({"serviceOrderCode": number, "cycle": cycle, "businessDate": target,
                            "collectionStartDate": collection_date, "reason": reason})
        return results

    def create_reconciliation_link(self, customer_headers, platform_headers, supplier_headers, assignments=None, *,
                                    serviceNames=None, bondId=None, carrierId=None, bondName=None, carrierName=None):
        """复用订单履约后，准备本次服务单供应商首次对账所需日期。"""
        if (assignments is None) == (serviceNames is None):
            raise ValueError("请在派单明细和服务名称中选填一项")
        if serviceNames is not None:
            assignments = OrderDispatch.assignments_for_supplier(platform_headers, supplier_headers, serviceNames)
        fulfilled = OrderFulfillment().create_fulfillment_link(
            customer_headers, platform_headers, supplier_headers, assignments,
            bondId=bondId, carrierId=carrierId, bondName=bondName, carrierName=carrierName,
        )
        order_code = fulfilled["order"]["orderCode"]
        try:
            services = self.prepare_business_dates_link(platform_headers, fulfilled)
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            detail = type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)
            raise RuntimeError(f"订单 {order_code} 的供应商对账日期维护未完成：{detail}") from None
        return {"orderCode": order_code, "serviceOrders": services}


if __name__ == '__main__':
    customer_headers = Login.login("customer", customer_profile=1)
    platform_headers = Login.login("platform", tenant_name="HIGO")
    # 1 浙江酷普家居有限公司，2 浙江梦晨家纺有限公司，3 浙江小家电有限公司。
    supplier_headers = Login.login("supplier", tenant_name="HIGO", supplier_profile=2)
    result = SupplierReconciliation().create_reconciliation_link(
        customer_headers, platform_headers, supplier_headers,
        serviceNames=["订舱/海运", "报关", "清关"], carrierName="马士基",
    )
    print("供应商对账日期已核对", result["orderCode"])
