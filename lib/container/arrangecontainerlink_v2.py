# !/usr/bin/env python3
# -*- coding: utf-8 -*-
# @File : arrangecontainerlink_v2.py
# @Project : wecharmer

from urllib.parse import urlencode

from conf.baseconfig import waveecharmer_Host
from interface.firstleg.arrangecontainerbill_v2_api import ArrangeContainerBillv2_Api
from lib.container.arrangecontainerbill_v2 import ArrangeContainerBillv2
from lib.container.waitcontainerbill_v2 import WaitContainerBillv2
from lib.firstleg.containerbill import ContainerBill
from lib.firstleg.loadingadvice import LoadingAdvice
from lib.login import Login


class ArrangeContainerLinkv2:
    def arrangecontainer_inspection_supplier_v2_link(self, cookies, shopId, shopAccount, warehouseId, warehouseName,
                                                    operateDivisionId, operaterId, operaterName, purchaserId,
                                                    product_code, salesPlanDate, expectedShelfDate, supplierId, companyId,
                                                    targetWarehouseId=None, targetWarehouseName="",
                                                    customsDeclarationSubId=2):
        """复用供应商仓已排柜 v2 链路，继续装柜发货和创建货柜资料。"""
        # 采购、验货、待排柜、已排柜及后续任务沿用现有 v2 链路
        arrangecontainer_data = ArrangeContainerBillv2().create_arrangecontainer_supplier_v2_link(
            cookies, shopId, shopAccount, warehouseId, operateDivisionId, operaterId, operaterName,
            purchaserId, product_code, salesPlanDate, expectedShelfDate, supplierId, companyId,
            targetWarehouseId=targetWarehouseId, targetWarehouseName=targetWarehouseName)

        return self.arrangecontainer_by_bill_v2_link(
            cookies, arrangecontainer_data["id"], arrangecontainer_data["arrangecontainercode"],
            warehouseId, warehouseName, operaterId, operaterName, customsDeclarationSubId)

    def arrangecontainer_by_bill_v2_link(self, cookies, alreadyContainerBillId, alreadyContainerBillCode,
                                         warehouseId, warehouseName, vouchingClerkId, vouchingClerkName,
                                         customsDeclarationSubId=2):
        """
        从已完成补充货件、验货及订舱步骤的已排柜继续装柜发货。
        :param alreadyContainerBillId:已有已排柜单 ID
        :param alreadyContainerBillCode:与 ID 对应的已排柜单号
        :param warehouseId:发货仓库 ID
        :param warehouseName:发货仓库名称
        :param vouchingClerkId:单证员 ID
        :param vouchingClerkName:单证员名称
        :param customsDeclarationSubId:报关主体 ID
        :return:沿用货柜链路返回的货柜 ID 和单号
        """
        # 装柜通知已自动生成，按已排柜单号查询，不再重复创建
        loadingadvice_ids = []
        loadingadvice_codes = []
        pageIndex = 1
        while True:
            query = urlencode({
                "loadingAdviceBillStatuses": "1,2",
                "sourceBillCode": alreadyContainerBillCode,
                "pageIndex": pageIndex,
                "pageSize": 100
            })
            url = f"{waveecharmer_Host}/api/loadingadvice/page?{query}"
            loadingadvice_resp = LoadingAdvice().query_loadingadvice(url, cookies)
            loadingadvice_result = WaitContainerBillv2._get_result(loadingadvice_resp, "查询自动生成的装柜通知")
            page_items = loadingadvice_result["items"]
            loadingadvice_ids.extend(item["id"] for item in page_items)
            loadingadvice_codes.extend(item["loadingAdviceBillCode"] for item in page_items)
            if not loadingadvice_result.get("hasNextPages", len(page_items) == 100):
                break
            pageIndex += 1
        if not loadingadvice_ids:
            raise ValueError(f"已排柜 {alreadyContainerBillId}（{alreadyContainerBillCode}）未查询到装柜通知，停止确认发货")

        # 每张自动生成的装柜通知只调用一次确认发货
        for loadingadviceid in dict.fromkeys(loadingadvice_ids):
            shipment_resp = ArrangeContainerBillv2_Api().confirmshipment_alreadycontainer(cookies, loadingadviceid)
            WaitContainerBillv2._get_result(shipment_resp, f"装柜通知 {loadingadviceid} 确认发货")

        # 直接按装柜通知查询已生成的出货单，不再先查询备货单
        deliveryBillIds = []
        for loadingadvice_code in dict.fromkeys(loadingadvice_codes):
            pageIndex = 1
            while True:
                delivery_payload = {
                    "loadingAdviceBillCode": loadingadvice_code,
                    "pageIndex": pageIndex,
                    "pageSize": 100
                }
                delivery_resp = ArrangeContainerBillv2_Api().page_deliverybill(cookies, delivery_payload)
                delivery_result = WaitContainerBillv2._get_result(delivery_resp, "查询已排柜出货单")
                page_items = delivery_result["items"]
                deliveryBillIds.extend(item["id"] for item in page_items)
                if not delivery_result.get("hasNextPages", len(page_items) == 100):
                    break
                pageIndex += 1

        if not deliveryBillIds:
            raise ValueError(f"已排柜 {alreadyContainerBillId}（{alreadyContainerBillCode}）未查询到出货单，"
                             f"关联装柜通知={loadingadvice_codes}，停止创建货柜")

        # 货柜、报关合同及后续资料直接复用已有链路，来源类型沿用供应商仓的 502
        containerBill_data = ContainerBill().create_containerbill_link(
            cookies, [], 502, vouchingClerkId, vouchingClerkName, customsDeclarationSubId,
            deliveryBillIds=list(dict.fromkeys(deliveryBillIds)))
        return {**containerBill_data, "alreadyContainerBillId": alreadyContainerBillId,
                "alreadyContainerBillCode": alreadyContainerBillCode}


if __name__ == '__main__':
    cookies = Login.loginWecharmer()
    containerBill_data = ArrangeContainerLinkv2().arrangecontainer_inspection_supplier_v2_link(
        cookies, shopId=161, shopAccount="LIPENG", warehouseId=129, warehouseName="工厂虚拟仓",
        operateDivisionId=5, operaterId=303, operaterName="李朋", purchaserId=303,
        product_code="B101-003", salesPlanDate="2026-08", expectedShelfDate="2027-03-20",
        supplierId=920, companyId=29,
        targetWarehouseId=189, targetWarehouseName="美西LA01仓", customsDeclarationSubId=2)
    print(containerBill_data)
