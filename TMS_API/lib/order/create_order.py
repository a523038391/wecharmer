from copy import deepcopy
from uuid import uuid4

import requests

from TMS_API.conf.order_data import create_order_example
from TMS_API.interface.order.order_api import Order_Api
from TMS_API.lib.account.login import Login
from TMS_API.lib.order.order_attachment import upload_order_attachments


class OrderCreateError(RuntimeError):
    """创建主订单失败，或未能确认创建结果。"""


class Order:
    def create_customer_order_link(
        self,
        headers,
        serviceIds,
        contactName=None,
        contactPhone=None,
        contactEmail=None,
        *,
        referenceNo=None,
        polId=None,
        podId=None,
        placeOfDeliveryId=None,
        containerTypeId=None,
        containerQty=None,
        cargoReadyDate=None,
        expectedSailingDate=None,
        expectedDeliveryDate=None,
        shipper=None,
        consignee=None,
        notifyParty=None,
        cargoItems=None,
        packageCount=None,
        grossWeight=None,
        volume=None,
        originPort=None,
        customsPort=None,
        billNo=None,
        borrowBond=None,
        clearancePortId=None,
        destinationCountryId=None,
        destinationRegionId=None,
        containerNo=None,
        serviceOption=None,
        clearanceItems=None,
        files=None,
        customsFiles=None,
        clearanceFiles=None,
        upload_test_attachments=True,
    ):
        """用调用方指定的业务参数组装 HIGO 客户端订单。"""
        order_payload = create_order_example()
        service_refs = {1: "FF", 3: "EC", 4: "IC"}
        service_ids = list(serviceIds)
        if not service_ids or not set(service_ids) <= service_refs.keys():
            raise ValueError("此建单入口支持订舱海运（1）、出口报关（3）和进口清关（4）")

        reference_no = order_payload["referenceNo"] if referenceNo is None else referenceNo
        order_payload.update(
            referenceNo=reference_no,
            contactName=order_payload["contactName"] if contactName is None else contactName,
            contactPhone=order_payload["contactPhone"] if contactPhone is None else contactPhone,
            contactEmail=order_payload["contactEmail"] if contactEmail is None else contactEmail,
            services=[
                {"serviceId": service_id, "referenceNo": f"{reference_no}-{service_refs[service_id]}"}
                for service_id in service_ids
            ],
        )
        if files is not None:
            order_payload["files"] = files
        bill_no = billNo
        if 1 not in service_ids and bill_no is None:
            bill_no = f"TMSA{uuid4().int % 10**10:010d}"
        if bill_no is not None:
            order_payload["billNo"] = bill_no

        ff_info = order_payload.pop("ffInfo")
        if 1 in service_ids:
            ff_values = {
                "polId": polId,
                "podId": podId,
                "placeOfDeliveryId": placeOfDeliveryId,
                "containerTypeId": containerTypeId,
                "containerQty": containerQty,
                "cargoReadyDate": cargoReadyDate,
                "expectedSailingDate": expectedSailingDate,
                "expectedDeliveryDate": expectedDeliveryDate,
                "shipper": shipper,
                "consignee": consignee,
                "notifyParty": notifyParty,
                "cargoItems": cargoItems,
                "packageCount": packageCount,
                "grossWeight": grossWeight,
                "volume": volume,
            }
            ff_info.update({key: value for key, value in ff_values.items() if value is not None})
            order_payload["ffInfo"] = ff_info

        customs_entrust = order_payload.pop("customsEntrust")
        if 3 in service_ids:
            customs_entrust.update(businessOrderNo=f"EC-{reference_no}", businessOrderNos=[f"EC-{reference_no}"])
            if customsPort is not None:
                customs_entrust["customsPort"] = customsPort
            if originPort is not None:
                customs_entrust["originPort"] = originPort
            if customsFiles is not None:
                customs_entrust["files"] = customsFiles
            if 1 not in service_ids:
                customs_entrust["billNo"] = bill_no
            order_payload["customsEntrust"] = customs_entrust

        clearance_entrust = order_payload.pop("clearanceEntrust")
        clearance_items = order_payload.pop("clearanceItems")
        borrow_bond = order_payload.pop("borrowBond")
        if 4 in service_ids:
            clearance_values = {
                "clearancePortId": clearancePortId,
                "destinationCountryId": destinationCountryId,
                "destinationRegionId": destinationRegionId,
                "containerNo": containerNo,
                "serviceOption": serviceOption,
                "files": clearanceFiles,
            }
            clearance_entrust.update({key: value for key, value in clearance_values.items() if value is not None})
            if 1 not in service_ids:
                clearance_entrust["billNo"] = bill_no
            order_payload.update(
                clearanceEntrust=clearance_entrust,
                clearanceItems=clearance_items if clearanceItems is None else clearanceItems,
                borrowBond=borrow_bond if borrowBond is None else borrowBond,
            )

        return self.create_order_link(headers, order_payload, upload_test_attachments=upload_test_attachments)

    @staticmethod
    def create_order_link(
        headers,
        order_payload=None,
        *,
        services=None,
        clientId=None,
        referenceNo=None,
        contactName=None,
        contactPhone=None,
        contactEmail=None,
        matchedCombinationId=None,
        remark=None,
        ffInfo=None,
        files=None,
        customsEntrust=None,
        billNo=None,
        clearanceEntrust=None,
        borrowBond=None,
        clearanceItems=None,
        upload_test_attachments=False,
    ):
        """按调用方给出的字段创建订单，也支持直接传入完整请求体。"""
        fields = {
            "services": services,
            "clientId": clientId,
            "referenceNo": referenceNo,
            "contactName": contactName,
            "contactPhone": contactPhone,
            "contactEmail": contactEmail,
            "matchedCombinationId": matchedCombinationId,
            "remark": remark,
            "ffInfo": ffInfo,
            "files": files,
            "customsEntrust": customsEntrust,
            "billNo": billNo,
            "clearanceEntrust": clearanceEntrust,
            "borrowBond": borrowBond,
            "clearanceItems": clearanceItems,
        }
        supplied_fields = {key: value for key, value in fields.items() if value is not None}
        if order_payload is None:
            order_payload = supplied_fields
        elif supplied_fields:
            raise ValueError("创建 TMS 订单时请选择传完整请求体或按字段传参")
        if not order_payload.get("services"):
            raise ValueError("创建 TMS 订单至少需要一项委托服务")
        if upload_test_attachments:
            if not order_payload.get("referenceNo"):
                raise ValueError("生成测试订单附件时需要订单参考号")
            order_payload = deepcopy(order_payload)
            upload_order_attachments(headers, order_payload)

        try:
            order_resp = Order_Api.create_order(headers, order_payload)
        except requests.RequestException as exc:
            raise OrderCreateError(f"创建 TMS 订单的结果未知（{type(exc).__name__}）") from None

        if order_resp.status_code != 200:
            raise OrderCreateError(f"创建 TMS 订单返回 HTTP {order_resp.status_code}")
        try:
            order_body = order_resp.json()
        except ValueError:
            raise OrderCreateError("创建 TMS 订单后未收到有效 JSON，请按参考号核对结果") from None

        if not isinstance(order_body, dict):
            raise OrderCreateError("创建 TMS 订单后未收到 JSON 对象，请按参考号核对结果")
        if order_body.get("code") != "Success":
            detail = order_body.get("errorMessage") or order_body.get("validErrors") or "请核对订单参数"
            raise OrderCreateError(f"创建 TMS 订单失败（{order_body.get('code')}）：{detail}")

        order_result = order_body.get("result")
        if not isinstance(order_result, dict) or not all(
            order_result.get(field) for field in ("id", "orderCode")
        ):
            raise OrderCreateError("创建 TMS 订单的响应缺少订单 ID 或订单号，请按参考号核对结果")
        return order_result


if __name__ == '__main__':
    headers = Login.login("customer", customer_profile=1)
    # 1 订舱海运，3 出口报关，4 进口清关。
    order_result = Order().create_customer_order_link(headers, serviceIds=[1, 3, 4])
    print("订单ID", order_result["id"], "订单号", order_result["orderCode"])
