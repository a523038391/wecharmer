# !/usr/bin/env python3
# -*- coding: utf-8 -*-
# @File : inquiry_v2.py
# @Project : wecharmer

from datetime import datetime, timedelta

from lib.container.arrangecontainerlink_v2 import ArrangeContainerLinkv2
from lib.container.waitcontainerbill_v2 import WaitContainerBillv2
from interface.firstleg.inquiry_v2_api import Inquiryv2_Api
from lib.login import Login


class Inquiryv2:
    def create_inquiry_supplier_v2_link(self, cookies, shopId, shopAccount, warehouseId, warehouseName,
                                        operateDivisionId, operaterId, operaterName, purchaserId,
                                        product_code, salesPlanDate, expectedShelfDate, supplierId, companyId,
                                        targetWarehouseId=None, targetWarehouseName="", customsDeclarationSubId=2):
        """采购排柜、装柜报关完成后，继续创建海运订舱询价单并送审。"""
        containerBill_data = ArrangeContainerLinkv2().arrangecontainer_inspection_supplier_v2_link(
            cookies, shopId, shopAccount, warehouseId, warehouseName, operateDivisionId, operaterId, operaterName,
            purchaserId, product_code, salesPlanDate, expectedShelfDate, supplierId, companyId,
            targetWarehouseId=targetWarehouseId, targetWarehouseName=targetWarehouseName,
            customsDeclarationSubId=customsDeclarationSubId)
        inquiry_data = self.create_inquiry_by_arrangecontainer_v2_link(
            cookies, containerBill_data["alreadyContainerBillId"], containerBill_data["alreadyContainerBillCode"])
        return {**containerBill_data, **inquiry_data}

    def create_inquiry_by_arrangecontainer_v2_link(self, cookies, alreadyContainerBillId, alreadyContainerBillCode):
        """
        从已完成装柜报关的单据继续询价，不重复创建采购、排柜和报关数据。
        :param alreadyContainerBillId:已排柜单 ID
        :param alreadyContainerBillCode:与 ID 对应的已排柜单号
        :return:已排柜信息及询价单 ID、单号、关联订柜单信息
        """
        # 查询排柜链路已触发生成的订柜单，不再调用旧的创建订柜全链路
        booking_items = []
        pageIndex = 1
        while True:
            booking_payload = {
                "sourceBillCodes": [alreadyContainerBillCode],
                "isFuzzyQuery": False,
                "pageIndex": pageIndex,
                "pageSize": 100
            }
            booking_resp = Inquiryv2_Api().page_bookingcontainer(cookies, booking_payload)
            booking_result = WaitContainerBillv2._get_result(booking_resp, "查询已排柜关联订柜单")
            page_items = booking_result["items"]
            booking_items.extend(page_items)
            if not booking_result.get("hasNextPages", len(page_items) == 100):
                break
            pageIndex += 1
        if not booking_items:
            raise ValueError(f"已排柜 {alreadyContainerBillId}（{alreadyContainerBillCode}）未查询到订柜单，停止创建询价单")

        inquiries = []
        for booking_item in booking_items:
            # 报价固定值沿用原海运询价示例，关联 ID 和单号使用本次查询结果
            sailing_date = booking_item.get("sailingDate") or (datetime.now() + timedelta(days=3)).isoformat()
            inquiry_payload = {
                "bookingServiceChannel": 0,
                "remark": "",
                "quoteAttachmentName": None,
                "quoteAttachmentUrl": None,
                "bookingContainerBillId": booking_item["id"],
                "bookingContainerBillCode": booking_item["bookingContainerCode"],
                "vouchingClerkId": booking_item.get("vouchingClerkId"),
                "vouchingClerkName": booking_item.get("vouchingClerkName"),
                "bookingDate": datetime.now().isoformat(),
                "bookingSailingDate": sailing_date,
                "cutoffOrdersTime": booking_item.get("cutoffOrdersTime"),
                "ladingNo": booking_item.get("ladingNo"),
                "departurePortId": booking_item.get("departurePortId"),
                "destinationAreaName": booking_item.get("destinationAreaName"),
                "destinationWarehouseId": booking_item.get("locationWarehouseId"),
                "shippingCompanyId": 14,
                "shippingCompanyName": "长荣",
                "quoteInfoList": [{
                    "freightForwardingName": "环美",
                    "freightForwardingId": 3,
                    "isFullyInclusive": 1,
                    "shippingCompanyName": "长荣",
                    "shippingCompanyId": 14,
                    "effectiveDay": 99,
                    "shipName": "COSCO ITALY 069E",
                    "etd": sailing_date,
                    "remark": "",
                    "feesList": [{
                        "quoteInfoFeesType": fee_type,
                        "currencyCode": "USD",
                        "amount": 99,
                        "exchangeRate": 7.1027
                    } for fee_type in range(1, 6)],
                    "isDefault": True,
                    "quoteAttachmentUrl": None,
                    "quoteAttachmentName": None
                }],
                "inquiryAttachmentList": [],
                "isSaveAndAudit": False,
                "isSaveAndNotice": False
            }
            inquiry_resp = Inquiryv2_Api().create_inquiry(cookies, inquiry_payload)
            WaitContainerBillv2._get_result(inquiry_resp, "创建海运订舱询价单")

            # 创建接口无单据返回值，按关联订柜单查询新建询价单
            inquiry_item = None
            pageIndex = 1
            while True:
                page_payload = {
                    "bookingContainerBillCode": booking_item["bookingContainerCode"],
                    "isFuzzyQuery": False,
                    "sorts": [{"field": "id", "order": "desc"}],
                    "pageIndex": pageIndex,
                    "pageSize": 100
                }
                page_resp = Inquiryv2_Api().page_inquiry(cookies, page_payload)
                page_result = WaitContainerBillv2._get_result(page_resp, "查询海运订舱询价单")
                for item in page_result["items"]:
                    if str(item["bookingContainerBillId"]) == str(booking_item["id"]):
                        inquiry_item = item
                        break
                if inquiry_item is not None or not page_result.get("hasNextPages", len(page_result["items"]) == 100):
                    break
                pageIndex += 1
            if inquiry_item is None:
                raise ValueError(f"订柜单 {booking_item['bookingContainerCode']} 创建询价后未查询到结果，停止送审")

            # 复用原询价送审接口，失败不继续后续订柜单
            review_resp = Inquiryv2_Api().inquiry_review(inquiry_item["id"], cookies)
            WaitContainerBillv2._get_result(review_resp, f"询价单 {inquiry_item['id']} 送审")
            inquiries.append({
                "id": inquiry_item["id"],
                "inquiryBillCode": inquiry_item["inquiryBillCode"],
                "bookingContainerBillId": booking_item["id"],
                "bookingContainerBillCode": booking_item["bookingContainerCode"]
            })
        return {"alreadyContainerBillId": alreadyContainerBillId,
                "alreadyContainerBillCode": alreadyContainerBillCode, "inquiries": inquiries}


if __name__ == '__main__':
    cookies = Login.loginWecharmer()
    inquiry_data = Inquiryv2().create_inquiry_supplier_v2_link(
        cookies, shopId=161, shopAccount="LIPENG", warehouseId=129, warehouseName="工厂虚拟仓",
        operateDivisionId=5, operaterId=303, operaterName="李朋", purchaserId=303,
        product_code="B101-003", salesPlanDate="2026-08", expectedShelfDate="2027-01-14",
        supplierId=920, companyId=29, targetWarehouseId=189, targetWarehouseName="美西LA01仓",
        customsDeclarationSubId=2)
    print(inquiry_data)

    # 已有已排柜时，直接调用此入口，避免重建采购数据：
    # inquiry_data = Inquiryv2().create_inquiry_by_arrangecontainer_v2_link(
    #     cookies, alreadyContainerBillId=已排柜ID, alreadyContainerBillCode="已排柜单号")
