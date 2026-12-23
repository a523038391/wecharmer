from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import requests

from TMS_API.conf.order_data import random_test_remark
from TMS_API.interface.order.order_api import Order_Api
from TMS_API.interface.order.service_order_api import ServiceOrder_Api
from TMS_API.lib.account.login import Login
from TMS_API.lib.order.dispatch_order import OrderDispatch, find_named_id, read_order_result
from TMS_API.lib.order.order_attachment import upload_test_pdf


BEIJING_TIME = timezone(timedelta(hours=8))


class OrderFulfillment:
    @staticmethod
    def require_service_status(headers, service_order_id, expected, step, *, release_file_name=None):
        detail = read_order_result(
            ServiceOrder_Api.get_supplier_service_order(headers, service_order_id), step,
        )
        service_order = detail.get("serviceOrder") or {}
        if str(service_order.get("id")) != str(service_order_id) or service_order.get("status") != expected:
            raise RuntimeError(f"{step}，服务单 {service_order_id} 当前状态 {service_order.get('status')}，预期 {expected}")
        if release_file_name is not None:
            release_info = detail.get("releaseInfo") or service_order.get("releaseInfo") or {}
            release_files = release_info.get("releaseAttachments") or []
            if not any(item.get("fileName") == release_file_name for item in release_files):
                raise RuntimeError(f"{step}，服务单 {service_order_id} 未查到本次上传的放舱附件")
        return service_order

    def fulfill_ocean_link(self, supplier_headers, customer_headers, order, service_order_id, *, carrierId,
                           containerNo=None, consigneeInfo=None):
        """测试海运服务依次放舱、补料、保存单据并确认出提单。"""
        ff = order["ffInfo"]
        reference = order["referenceNo"]
        cutoff = datetime.now(BEIJING_TIME).replace(microsecond=0)
        if ff.get("containerQty") != 1:
            raise ValueError("当前测试履约入口使用单柜数据，请按实际箱量准备多柜资料")
        container_no = containerNo or (order.get("clearanceEntrust") or {}).get("containerNo")
        consignee = consigneeInfo or (order.get("bond") or {}).get("consignee") or {}
        consignee_fields = ("name", "address", "ein", "contactName", "phone", "email")
        if not container_no or not all(consignee.get(key) for key in consignee_fields):
            raise ValueError("海运履约需要箱号和完整的收货人资料，可传 containerNo 和 consigneeInfo")
        if not carrierId:
            raise ValueError("海运履约需要已启用的船公司 carrierId")

        self.require_service_status(supplier_headers, service_order_id, 2, "核对海运待订舱")
        bill_no = f"TMSQ{uuid4().int % 10**10:010d}"
        sailing_date = date.fromisoformat(ff["expectedSailingDate"])
        release_remark = random_test_remark("确认放舱")
        release_attachment = upload_test_pdf(supplier_headers, reference, "space-release")
        release_info = {
            "businessNo": f"QA-{reference}", "carrierId": carrierId, "polId": ff["polId"], "podId": ff["podId"],
            "placeOfDeliveryType": ff["placeOfDeliveryType"], "placeOfDeliveryId": ff["placeOfDeliveryId"],
            "containerTypeId": ff["containerTypeId"], "portSettlementCode": f"QA-{reference[-12:]}",
            "siCutoff": cutoff.isoformat(), "portCutoff": cutoff.isoformat(), "customsCutoff": cutoff.isoformat(),
            "transitPortCode": "CNSHA", "terminal": "QA TEST TERMINAL",
            "eta": (sailing_date + timedelta(days=1)).isoformat(),
            "containerReleaseUrl": f"https://example.com/tms-test/{reference}", "noContainerReleaseUrl": False,
            "remark": release_remark,
            "soReleaseAttachment": upload_test_pdf(supplier_headers, reference, "so-release"),
            "releaseAttachments": [release_attachment],
        }
        for name in ("polFreeDemurrage", "polFreeDetention", "podFreeDemurrage", "podFreeDetention",
                     "deliveryFreeStorage", "deliveryFreeDetention"):
            release_info[f"{name}Days" if name.startswith("delivery") else name] = 7
            release_info[f"{name}DayType"] = 1
        release_payload = {
            "billNos": [bill_no], "soNo": f"QA-SO-{reference[-12:]}",
            "vesselName": ff["vesselName"], "voyageNo": ff["voyageNo"],
            "etd": sailing_date.isoformat(), "remark": release_remark, "releaseInfo": release_info,
        }
        read_order_result(
            ServiceOrder_Api.confirm_space(supplier_headers, service_order_id, release_payload),
            "确认放舱", expect_result=False,
        )
        released = self.require_service_status(
            supplier_headers, service_order_id, 3, "回查放舱结果",
            release_file_name=release_attachment["fileName"],
        )
        if released.get("billNos") != [bill_no] and released.get("billNo") != bill_no:
            raise RuntimeError(f"海运服务单 {service_order_id} 的实际放舱提单号与提交值不符")

        options = read_order_result(
            ServiceOrder_Api.get_bill_type_options(customer_headers, service_order_id), "查询可用提单类型",
        )
        allowed = options.get("allowedTypes") or []
        bill_type = options.get("defaultType")
        if bill_type not in allowed:
            bill_type = next(iter(allowed), None)
        if not bill_type:
            raise RuntimeError(f"海运服务单 {service_order_id} 当前客户未配置可用提单类型")

        supplement_fields = ("vesselName", "voyageNo", "polId", "podId", "placeOfDeliveryType",
                             "placeOfDeliveryId", "containerTypeId", "cargoItems", "shippingMarks")
        supplement_info = {key: ff[key] for key in supplement_fields if key in ff}
        supplement_info.update(
            transportClause="CY/CY",
            containers=[{
                "containerNo": container_no, "sealNo": f"QA-{reference[-12:]}",
                "packageCount": ff["packageCount"], "grossWeight": str(ff["grossWeight"]),
                "volume": str(ff["volume"]),
            }],
            manifestAttachments=[upload_test_pdf(customer_headers, reference, "manifest")],
            otherAttachments=[upload_test_pdf(customer_headers, reference, "supplement")],
        )
        consignee_info = {key: consignee[key] for key in consignee_fields}
        hide_on_bill = consignee.get("hideOnBill") or {}
        consignee_info["hideOnBill"] = {
            key: hide_on_bill.get(key, False) for key in ("ein", "contactName", "phone", "email")
        }
        supplement_payload = {
            "billNos": [bill_no], "billType": bill_type, "shipper": ff["shipper"],
            "consignee": consignee["name"], "consigneeInfo": consignee_info,
            "notifyParty": ff["notifyParty"], "anEmail": "tms-an@example.invalid", "supplementInfo": supplement_info,
            "remark": random_test_remark("提交截单资料"),
        }
        read_order_result(
            ServiceOrder_Api.submit_customer_supplement(customer_headers, service_order_id, supplement_payload),
            "客户提交截单资料", expect_result=False,
        )
        self.require_service_status(supplier_headers, service_order_id, 4, "回查截单结果")

        for save_document, label, action in (
            (ServiceOrder_Api.save_bill_draft, "bill-draft", "提单草稿"),
            (ServiceOrder_Api.save_declaration_form, "declaration-form", "海运申报单"),
            (ServiceOrder_Api.save_isf_information, "isf", "ISF资料"),
        ):
            document_payload = {
                "attachments": [upload_test_pdf(supplier_headers, reference, label)],
                "remark": random_test_remark(action),
            }
            read_order_result(save_document(supplier_headers, service_order_id, document_payload), f"保存{action}",
                              expect_result=False)
        bill_payload = {
            "billType": bill_type, "remark": random_test_remark("确认出提单"),
            "attachments": [upload_test_pdf(supplier_headers, reference, "bill-of-lading")],
        }
        read_order_result(ServiceOrder_Api.confirm_bill(supplier_headers, service_order_id, bill_payload),
                          "确认出提单", expect_result=False)
        return self.require_service_status(supplier_headers, service_order_id, 5, "回查海运服务完成")

    def fulfill_customs_link(self, supplier_headers, service_order, reference):
        """供应商确认报关或清关申报、放行，并回查完服。"""
        service_order_id = service_order["id"]
        code = service_order["serviceCode"].upper()
        if code not in ("EC", "IC"):
            raise ValueError(f"服务 {code} 不支持报关清关履约")
        self.require_service_status(supplier_headers, service_order_id, 2, f"核对 {code} 待申报")
        declare_payload = {
            "action": "declare", "customsNumber": f"{code}-{reference}", "requestKey": f"{code}-{reference}-declare",
            "remark": random_test_remark(f"{code}确认申报"),
            "files": [upload_test_pdf(supplier_headers, reference, f"{code}-declaration")],
        }
        if code == "IC":
            declare_payload["declaredAt"] = datetime.now(BEIJING_TIME).isoformat(timespec="seconds")
        read_order_result(ServiceOrder_Api.update_customs_progress(supplier_headers, service_order_id, declare_payload),
                          f"{code} 确认申报", expect_result=False)
        self.require_service_status(supplier_headers, service_order_id, 3, f"回查 {code} 申报结果")
        release_payload = {
            "action": "release", "requestKey": f"{code}-{reference}-release",
            "remark": random_test_remark(f"{code}确认放行"),
            "files": [upload_test_pdf(supplier_headers, reference, f"{code}-release")],
        }
        read_order_result(ServiceOrder_Api.update_customs_progress(supplier_headers, service_order_id, release_payload),
                          f"{code} 确认放行", expect_result=False)
        return self.require_service_status(supplier_headers, service_order_id, 5, f"回查 {code} 服务完成")

    def create_fulfillment_link(self, customer_headers, platform_headers, supplier_headers, assignments, *, bondId=None,
                                carrierId=None, bondName=None, carrierName=None, containerNo=None, consigneeInfo=None):
        """建立、派出和接收新订单，随后完成本次订单的委托服务。"""
        if bondName is not None:
            bond_name = bondName.strip()
            if not bond_name or bondId is not None:
                raise ValueError("Bond 档案名称不能为空，请在 bondName 和 bondId 中选填一项")
            bondId = OrderDispatch.get_bond_id(platform_headers, bond_name)
        if carrierName is not None:
            carrier_name = carrierName.strip()
            if not carrier_name or carrierId is not None:
                raise ValueError("船公司名称不能为空，请在 carrierName 和 carrierId 中选填一项")
            carriers = read_order_result(Order_Api.get_shipping_companies(platform_headers, carrier_name),
                                         "查询船公司", expect_result=False)
            if not isinstance(carriers, list):
                raise RuntimeError("船公司查询未返回档案列表")
            carrierId = find_named_id(carriers, "shippingCompanyName", carrier_name, "船公司")
        start = OrderDispatch().create_dispatch_accept_link(
            customer_headers, platform_headers, supplier_headers, assignments, bondId=bondId,
        )
        order_id = start["orderId"]
        try:
            order = read_order_result(Order_Api.get_order(platform_headers, order_id), "读取履约订单详情")
            service_orders = sorted(start["serviceOrders"], key=lambda item: (item["serviceCode"].upper() != "FF"))
            completed = []
            for service in service_orders:
                code = service["serviceCode"].upper()
                if code == "FF":
                    result = self.fulfill_ocean_link(
                        supplier_headers, customer_headers, order, service["id"], carrierId=carrierId,
                        containerNo=containerNo, consigneeInfo=consigneeInfo,
                    )
                else:
                    result = self.fulfill_customs_link(supplier_headers, service, order["referenceNo"])
                completed.append(result)
                print("服务已完成", result["serviceOrderCode"])

            finished = read_order_result(Order_Api.get_order(platform_headers, order_id), "回查主订单完服")
            if finished.get("status") != 3:
                raise RuntimeError(f"订单 {start['orderCode']} 当前状态 {finished.get('statusName') or finished.get('status')}")
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            reason = type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)
            raise RuntimeError(f"订单 {start['orderCode']}（ID {order_id}）履约中断：{reason}") from None
        return {"order": finished, "serviceOrders": completed}


if __name__ == '__main__':
    assignments = [
        {"serviceId": 1, "supplierId": 19, "capacitySource": "external", "isTempExternal": True},
        {"serviceId": 3, "supplierId": 19},
        {"serviceId": 4, "supplierId": 19},
    ]
    customer_headers = Login.login("customer", customer_profile=1)
    platform_headers = Login.login("platform", tenant_name="HIGO")
    supplier_headers = Login.login("supplier", tenant_name="HIGO")
    result = OrderFulfillment().create_fulfillment_link(
        customer_headers, platform_headers, supplier_headers, assignments,
        carrierName="马士基",
    )
    print("主订单已完成", result["order"]["orderCode"])
