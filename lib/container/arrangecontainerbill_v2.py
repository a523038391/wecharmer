# !/usr/bin/env python3
# -*- coding: utf-8 -*-
# @File : arrangecontainerbill_v2.py
# @Project : wecharmer
import random
import time
from datetime import datetime, timedelta

from requests.exceptions import ConnectionError, ReadTimeout

from interface.firstleg.arrangecontainerbill_v2_api import ArrangeContainerBillv2_Api
from lib.container.waitcontainerbill_v2 import WaitContainerBillv2
from lib.login import Login


class ArrangeContainerBillv2:
    def _wait_confirmallocate(self, cookies, alreadyContainerBillId):
        """每 5 秒查询补充货件状态，最多等待 60 秒。"""
        deadline = time.monotonic() + 60
        last_status = "未查到当前单据"
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"已排柜 {alreadyContainerBillId} 补充货件超过 60 秒仍未成功，最后状态={last_status}")
            time.sleep(min(5, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"已排柜 {alreadyContainerBillId} 补充货件超过 60 秒仍未成功，最后状态={last_status}")
            page_payload = {"ids": [alreadyContainerBillId], "pageIndex": 1, "pageSize": 10}
            page_resp = ArrangeContainerBillv2_Api().page_arrangecontainerbill(
                cookies, page_payload, timeout=min(30, remaining))
            page_result = WaitContainerBillv2._get_result(page_resp, "查询补充货件状态")
            for item in page_result["items"]:
                if str(item["id"]) == str(alreadyContainerBillId):
                    last_status = item["alreadyContainerBillStatus"]
                    if last_status in (4, 5):
                        print(f"已排柜 {alreadyContainerBillId} 补充货件成功")
                        return
                    if last_status == 6:
                        raise ValueError(f"已排柜 {alreadyContainerBillId} 已作废，停止后续步骤")
            print(f"已排柜 {alreadyContainerBillId} 货件尚未补充完成，状态={last_status}，5 秒后重查")

    def create_arrangecontainer_supplier_v2_link(self, cookies, shopId, shopAccount, warehouseId,
                                                operateDivisionId, operaterId, operaterName, purchaserId,
                                                product_code, salesPlanDate, expectedShelfDate, supplierId, companyId,
                                                targetWarehouseId=None, targetWarehouseName=""):
        """沿用待排柜 v2 的单组入参，创建海外仓已排柜。"""
        waitcontainer_data = WaitContainerBillv2().create_waitContainer_supplier_v2_link(
            cookies, shopId, shopAccount, warehouseId, operateDivisionId, operaterId, operaterName,
            purchaserId, product_code, salesPlanDate, expectedShelfDate, supplierId, companyId)
        return self.create_arrangecontainer_by_waitbill_v2_link(
            cookies, None, [waitcontainer_data["purchaseOrderCode"]],
            targetWarehouseId=targetWarehouseId, targetWarehouseName=targetWarehouseName)

    def create_arrangecontainer_supplier_fba_v2_link(self, cookies, shopId, shopAccount, warehouseId,
                                                    operateDivisionId, operaterId, operaterName, purchaserId,
                                                    product_code, salesPlanDate, expectedShelfDate, supplierId, companyId,
                                                targetWarehouseId=None, targetWarehouseName=""):
        """沿用待排柜 v2 的单组入参，创建 FBA 平台仓已排柜。"""
        waitcontainer_data = WaitContainerBillv2().create_waitContainer_supplier_fba_v2_link(
            cookies, shopId, shopAccount, warehouseId, operateDivisionId, operaterId, operaterName,
            purchaserId, product_code, salesPlanDate, expectedShelfDate, supplierId, companyId)
        return self.create_arrangecontainer_by_waitbill_v2_link(
            cookies, None, [waitcontainer_data["purchaseOrderCode"]],
            targetWarehouseId=targetWarehouseId, targetWarehouseName=targetWarehouseName)

    def create_arrangecontainer_supplier_batch_v2_link(self, cookies, params_list,
                                                       targetWarehouseId=None, targetWarehouseName=""):
        """复用多组采购/验货/待排柜链路，合并创建海外仓已排柜。"""
        waitcontainer_data = WaitContainerBillv2().create_waitContainer_supplier_batch_v2_link(cookies, params_list)
        return self.create_arrangecontainer_by_waitbill_v2_link(
            cookies, None,
            [item["purchaseOrderCode"] for item in waitcontainer_data["purchaseOrders"]],
            targetWarehouseId=targetWarehouseId, targetWarehouseName=targetWarehouseName)

    def create_arrangecontainer_supplier_fba_batch_v2_link(self, cookies, params_list,
                                                           targetWarehouseId=None, targetWarehouseName=""):
        """复用多组采购/验货/待排柜链路，合并创建 FBA 平台仓已排柜。"""
        waitcontainer_data = WaitContainerBillv2().create_waitContainer_supplier_batch_v2_link(
            cookies, params_list, targetWarehouseType=3)
        return self.create_arrangecontainer_by_waitbill_v2_link(
            cookies, None,
            [item["purchaseOrderCode"] for item in waitcontainer_data["purchaseOrders"]],
            targetWarehouseId=targetWarehouseId, targetWarehouseName=targetWarehouseName)

    def create_arrangecontainer_by_waitbill_v2_link(self, cookies, waitContainerBillId, purchaseOrderCodes,
                                                   targetWarehouseId=None, targetWarehouseName=""):
        """
        根据已有待排柜创建已排柜，不重复创建采购和验货数据。
        :param waitContainerBillId:已有待排柜单 ID；None 表示使用本次采购单查询到的明细
        :param purchaseOrderCodes:这张待排柜对应的采购单号列表
        :param targetWarehouseId:调用时填写目的仓库 ID
        :param targetWarehouseName:调用时填写与 ID 对应的目的仓库名称
        :return:已排柜 ID、单号及来源待排柜 ID
        """
        # 分页读取当前待排柜的明细，不额外等待重查或校验业务状态
        items = []
        returned_bill_ids = set()
        returned_count = 0
        pageIndex = 1
        while True:
            waitcontainer_payload = {
                "purchaseOrderCodes": purchaseOrderCodes,
                "isShowSelf": False,
                "pageIndex": pageIndex,
                "pageSize": 100,
                "sorts": [{"field": "id", "order": "asc"}]
            }
            waitcontainer_resp = ArrangeContainerBillv2_Api().page_waitcontainerbill(cookies, waitcontainer_payload)
            waitcontainer_result = WaitContainerBillv2._get_result(waitcontainer_resp, "查询待排柜明细")
            page_items = waitcontainer_result["items"]
            returned_count += len(page_items)
            returned_bill_ids.update(str(item["waitContainerBillId"]) for item in page_items)
            items.extend(item for item in page_items
                         if waitContainerBillId is None or str(item["waitContainerBillId"]) == str(waitContainerBillId))
            if not waitcontainer_result.get("hasNextPages", len(page_items) == 100):
                break
            pageIndex += 1

        if not items:
            raise ValueError(
                f"未查到待排柜 {waitContainerBillId} 的明细；采购单号={purchaseOrderCodes}，"
                f"接口共返回 {returned_count} 条，返回的待排柜ID={sorted(returned_bill_ids)}。"
                "请核对上面的查询待排柜明细响应；可使用已有待排柜入口继续，无需重建采购。")

        # 两个明细 ID 分别对应待排柜单和待排柜明细，保留同 SKU 的不同采购明细
        alreadyContainerBillItems = []
        for item in items:
            items_dict = {
                key: item[key] for key in (
                    "skuId", "categoryTopId", "categoryTopName", "goodsTypeId", "goodsTypeName",
                    "oneBoxLoadQuantity", "boxLength", "boxWidth", "boxHeight",
                    "ctnVolume", "ctnNetWeight", "ctnGrossWeight",
                    "operaterId", "operaterName", "operateDivisionId", "operateDivisionName",
                    "shopId", "shopAccount", "platformId", "platformName",
                    "productSticker", "packageSticker", "boxStickerNo", "sellerSku",
                    "expectedDeliveryDate", "targetWarehouseId", "targetWarehouseName",
                    "overseasWarehouseListingMethod", "inStorageType", "inStorageTypeName",
                    "warehouseServiceProviderName", "purchaseOrderId", "purchaseOrderCode",
                    "purchaserId", "purchaserName", "supplierId", "supplierName", "address",
                    "purchaseOrderDetailId", "attributeTag", "waitContainerBillId", "waitContainerBillCode",
                    "targetWarehouseSettingId", "targetWarehouseSettingName", "deadlineWaitContainerDate",
                    "supplierInventoryWarehouse", "remark", "isIrregularBox"
                ) if key in item
            }
            items_dict.update({
                "waitContainerBillItemId": item["id"],
                "quantity": item["remainCanContainerQuantity"],
                "boxQuantity": item["remainBoxQuantity"],
                "totalVolumeWithBox": item["remainTotalVolumeWithBox"],
                "totalGrossWithBox": item["remainTotalGrossWithBox"],
                "deliveryWarehouseId": item["warehouseId"],
                "deliveryWarehouseName": item["warehouseName"],
                "isFnSku": item["isNeedFnSku"],
                "expectedArrivalDate": item["expectedWarehouseDate"]
            })
            alreadyContainerBillItems.append(items_dict)

        # 货柜沿用旧脚本的 40H 配置；目的仓库使用调用时传入的值
        first_item = items[0]
        arrangecontainer_payload = {
            "containerId": 4,
            "containerName": "40H货柜",
            "volume": 76.047645,
            "loadWeight": 19000,
            "expectedGoodsReadyDate": (datetime.now() + timedelta(days=3)).isoformat(),
            "targetWarehouseType": first_item["targetWarehouseType"],
            "targetWarehouseId": targetWarehouseId,
            "targetWarehouseName": targetWarehouseName,
            "destinationAreaId": 1,
            "destinationAreaName": "美东",
            "transportationTypeId": first_item["transportationTypeId"],
            "transportationTypeName": first_item["transportationTypeName"],
            # 主单起运港使用页面选中的值，不取库存起运港
            "departurePortId": 1,
            "departurePortCode": "CNNGB",
            "departurePortName": "宁波港",
            "isTransfer": False,
            "transferWarehouseId": None,
            "remark": None,
            "submit": False,
            "alreadyContainerBillItems": alreadyContainerBillItems
        }
        # 明细使用同一目的仓，避免带入待排柜响应中的空值或旧值
        for item in alreadyContainerBillItems:
            item["targetWarehouseId"] = arrangecontainer_payload["targetWarehouseId"]
            item["targetWarehouseName"] = arrangecontainer_payload["targetWarehouseName"]
        arrangecontainer_resp = ArrangeContainerBillv2_Api().create_arrangecontainerbill(cookies, arrangecontainer_payload)
        arrangecontainer_result = WaitContainerBillv2._get_result(arrangecontainer_resp, "创建已排柜v2")
        alreadyContainerBillId = arrangecontainer_result["id"]

        # 提交已排柜
        submit_payload = {"id": alreadyContainerBillId, "status": 2}
        submit_resp = ArrangeContainerBillv2_Api().submit_arrangecontainerbill(cookies, submit_payload)
        WaitContainerBillv2._get_result(submit_resp, f"已排柜 {alreadyContainerBillId} 提交")

        if first_item["targetWarehouseType"] == 2:
            # 海外仓直接确认货件，只有货件号随机，单据 ID 使用创建返回值
            confirmallocate_payload = {
                "id": alreadyContainerBillId,
                "stockInBillCode": "lipeng" + ''.join(random.choices("0123456789", k=10))
            }
            try:
                confirmallocate_resp = ArrangeContainerBillv2_Api().confirmallocate_arrangecontainerbill(
                    cookies, confirmallocate_payload)
            except (ReadTimeout, ConnectionError):
                # 超时或连接中断无法确定服务端是否已完成，通过状态查询确认，不重复提交
                print(f"已排柜 {alreadyContainerBillId} 补充货件响应超时或连接中断，开始查询实际状态，不重复提交")
            else:
                WaitContainerBillv2._get_result(confirmallocate_resp, f"已排柜 {alreadyContainerBillId} 创建货件")
            self._wait_confirmallocate(cookies, alreadyContainerBillId)
        else:
            # 页面“创建货件”使用用户指定的 createproduct 接口（推送 SKU 映射）
            push_payload = {"id": alreadyContainerBillId, "shipCompanyCode": "", "appointmentNo": ""}
            push_resp = ArrangeContainerBillv2_Api().createproduct_arrangecontainerbill(cookies, push_payload)
            WaitContainerBillv2._get_result(push_resp, f"已排柜 {alreadyContainerBillId} 创建货件")


            # 接口接收成功不等于货件创建成功，核对三方仓实际推送结果
            push_result_resp = ArrangeContainerBillv2_Api().get_pushthirdwarehouse(cookies, alreadyContainerBillId)
            push_result = WaitContainerBillv2._get_result(push_result_resp, "查询货件创建结果")
            push_items = [item for item in (push_result or [])
                          if str(item["alreadyContainerBillId"]) == str(alreadyContainerBillId)]
            if not push_items:
                raise ValueError(f"已排柜 {alreadyContainerBillId} 尚无货件成功记录，停止后续步骤")
            failed_items = [item for item in push_items if item.get("isPushed") is not True]
            if failed_items:
                reasons = [f"{item.get('warehouseName')}：{item.get('unPushReson') or '尚未推送成功'}"
                           for item in failed_items]
                raise ValueError(f"已排柜 {alreadyContainerBillId} 货件未创建成功：{'；'.join(reasons)}")

        # 创建货件成功后标记附件已完成
        attachment_payload = {"id": alreadyContainerBillId, "attachmentCompleteStatus": 1}
        attachment_resp = ArrangeContainerBillv2_Api().markattachmentcomplete_arrangecontainerbill(
            cookies, attachment_payload)
        WaitContainerBillv2._get_result(attachment_resp, f"已排柜 {alreadyContainerBillId} 标记附件完成")

        # 附件标记完成后，触发自动生成验货申请任务
        inspection_resp = ArrangeContainerBillv2_Api().auto_generate_inspection(cookies)
        WaitContainerBillv2._get_result(inspection_resp, "触发自动生成验货申请")

        # 触发自动生成验货报告任务
        report_resp = ArrangeContainerBillv2_Api().auto_generate_inspection_report(cookies)
        WaitContainerBillv2._get_result(report_resp, "触发自动生成验货报告")

        # 验货报告任务触发成功后，再触发已排柜订舱任务
        booking_resp = ArrangeContainerBillv2_Api().bookingcontainer_job(cookies)
        WaitContainerBillv2._get_result(booking_resp, "触发已排柜订舱任务")

        # 订舱任务触发成功后，取当前单据的拖车路线调整装柜顺序
        tow_routes = None
        pageIndex = 1
        while True:
            towing_resp = ArrangeContainerBillv2_Api().page_towingquoterequest(
                cookies, {"alreadyContainerBillIds": [alreadyContainerBillId], "pageIndex": pageIndex, "pageSize": 100})
            towing_result = WaitContainerBillv2._get_result(towing_resp, "查询拖车路线")
            for item in towing_result["items"]:
                if str(item["id"]) == str(alreadyContainerBillId):
                    tow_routes = item["towRoutes"]
                    break
            if tow_routes is not None or not towing_result.get("hasNextPages", len(towing_result["items"]) == 100):
                break
            pageIndex += 1
        if not tow_routes:
            raise ValueError(f"已排柜 {alreadyContainerBillId} 未查询到拖车路线，停止调整装柜顺序")
        loading_payload = {
            "id": alreadyContainerBillId,
            "billOfLadingCode": "lipeng" + ''.join(random.choices("0123456789", k=10)),
            "expectLoadingTime": datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
            "towRoutes": tow_routes
        }
        loading_resp = ArrangeContainerBillv2_Api().adjustcontainerloadingsequence(cookies, loading_payload)
        WaitContainerBillv2._get_result(loading_resp, "调整装柜顺序")
        return {"id": arrangecontainer_result["id"],
                "arrangecontainercode": arrangecontainer_result["alreadyContainerBillCode"],
                "waitContainerBillId": first_item["waitContainerBillId"],
                "waitContainerBillIds": list(dict.fromkeys(item["waitContainerBillId"] for item in items))}


if __name__ == '__main__':
    cookies = Login.loginWecharmer()

    # 沿用待排柜 v2 当前单组调用的入参
    arrangecontainer_data = ArrangeContainerBillv2().create_arrangecontainer_supplier_v2_link(
        cookies, shopId=161, shopAccount="LIPENG", warehouseId=129,
        operateDivisionId=5, operaterId=303, operaterName="李朋", purchaserId=303,
        product_code="B101-003", salesPlanDate="2026-08", expectedShelfDate="2027-03-20",
        supplierId=920, companyId=29,
        targetWarehouseId=189, targetWarehouseName="美西LA01仓")  # 把 None 改为实际目的仓 ID
    print(arrangecontainer_data)

    # FBA 平台仓需要时改用 create_arrangecontainer_supplier_fba_v2_link，店铺为 162 / LIPENG_US。

    # result = ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link(
    #     cookies,
    #     waitContainerBillId=3576,
    #     purchaseOrderCodes=["PO26122100002"],
    #     targetWarehouseId=189,
    #     targetWarehouseName="美西LA01仓"
    # )
    # print(result)
