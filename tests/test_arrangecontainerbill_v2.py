"""已排柜 v2 离线测试，不登录或创建真实业务单据。"""
import json
import unittest
from datetime import datetime
from unittest.mock import patch

import requests

from lib.container.arrangecontainerbill_v2 import ArrangeContainerBillv2


def response(result=None, status=200):
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps({"status": status, "result": result}).encode()
    return resp


def wait_item(id=101, **changes):
    item = {
        "id": id, "waitContainerBillId": 10, "waitContainerBillCode": "WAIT-10",
        "skuId": 1, "purchaseOrderId": 30, "purchaseOrderCode": "PO-30",
        "purchaseOrderDetailId": id + 1000, "supplierInventoryWarehouse": 3,
        "remainCanContainerQuantity": 80, "waitContainerQuantity": 100,
        "remainBoxQuantity": 8, "remainTotalVolumeWithBox": 1.6, "remainTotalGrossWithBox": 160,
        "warehouseId": 129, "warehouseName": "工厂虚拟仓", "isNeedFnSku": False,
        "expectedWarehouseDate": "2027-02-20T00:00:00", "targetWarehouseType": 2,
        "targetWarehouseId": 189, "targetWarehouseName": "目的仓",
        "transportationTypeId": 18, "transportationTypeName": "第三方普船整柜",
        "portId": 1, "portName": "宁波港", "packageSticker": "SKU-1", "sellerSku": ""
    }
    item.update(changes)
    return item


class ArrangeContainerBillv2Tests(unittest.TestCase):
    def setUp(self):
        module = "lib.container.arrangecontainerbill_v2."
        self.sleep = self.enterContext(patch(module + "time.sleep"))
        self.api = self.enterContext(patch(module + "ArrangeContainerBillv2_Api")).return_value
        self.wait = self.enterContext(patch(module + "WaitContainerBillv2.create_waitContainer_supplier_batch_v2_link"))
        self.api.page_waitcontainerbill.return_value = response({"items": [wait_item()], "hasNextPages": False})
        self.api.create_arrangecontainerbill.return_value = response({"id": 20, "alreadyContainerBillCode": "ALREADY-20"})
        self.api.submit_arrangecontainerbill.return_value = response()
        self.api.createproduct_arrangecontainerbill.return_value = response()
        self.api.confirmallocate_arrangecontainerbill.return_value = response()
        self.api.page_arrangecontainerbill.return_value = response({
            "items": [{"id": 20, "alreadyContainerBillStatus": 4}]})
        self.api.get_pushthirdwarehouse.return_value = response([
            {"alreadyContainerBillId": 20, "isPushed": True}])
        self.api.markattachmentcomplete_arrangecontainerbill.return_value = response()
        self.api.auto_generate_inspection.return_value = response({"result": "任务已触发"})
        self.api.auto_generate_inspection_report.return_value = response({"result": "任务已触发"})
        self.api.bookingcontainer_job.return_value = response({"result": "任务已触发"})
        self.api.adjustcontainerloadingsequence.return_value = response()
        self.api.page_towingquoterequest.return_value = response({"items": [
            {"id": 20, "towRoutes": [{"id": 7, "supplierId": 920, "sequence": 1}]}]})

    def test_create_submit_push_sequence_uses_created_bill_id(self):
        ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        calls = [call[0] for call in self.api.method_calls]
        self.assertEqual(calls[-10:], ["create_arrangecontainerbill", "submit_arrangecontainerbill",
                                     "confirmallocate_arrangecontainerbill", "page_arrangecontainerbill",
                                     "markattachmentcomplete_arrangecontainerbill",
                                     "auto_generate_inspection", "auto_generate_inspection_report",
                                     "bookingcontainer_job", "page_towingquoterequest", "adjustcontainerloadingsequence"])
        self.api.auto_generate_inspection.assert_called_once_with({})
        self.api.auto_generate_inspection_report.assert_called_once_with({})
        self.api.bookingcontainer_job.assert_called_once_with({})
        loading_payload = self.api.adjustcontainerloadingsequence.call_args.args[1]
        self.assertEqual(loading_payload["id"], 20)
        self.assertRegex(loading_payload["billOfLadingCode"], r"^lipeng\d{10}$")
        self.assertEqual(loading_payload["towRoutes"], [{"id": 7, "supplierId": 920, "sequence": 1}])
        self.api.supplierloadingvolumecheck.assert_not_called()
        self.assertEqual(datetime.fromisoformat(loading_payload["expectLoadingTime"]).date(), datetime.now().date())
        self.api.get_pushthirdwarehouse.assert_not_called()
        self.api.createproduct_arrangecontainerbill.assert_not_called()
        self.sleep.assert_called_once_with(5)
        self.api.submit_arrangecontainerbill.assert_called_once_with({}, {"id": 20, "status": 2})
        confirm_payload = self.api.confirmallocate_arrangecontainerbill.call_args.args[1]
        self.assertEqual(confirm_payload["id"], 20)
        self.assertRegex(confirm_payload["stockInBillCode"], r"^lipeng\d{10}$")
        self.api.markattachmentcomplete_arrangecontainerbill.assert_called_once_with(
            {}, {"id": 20, "attachmentCompleteStatus": 1})

    def test_header_matches_successful_manual_region_and_departure_port(self):
        self.api.page_waitcontainerbill.return_value = response({
            "items": [wait_item(portId=11, portName="杭州港")], "hasNextPages": False})
        ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link(
            {}, 10, ["PO-30"], targetWarehouseId=189, targetWarehouseName="美西LA01仓")
        payload = self.api.create_arrangecontainerbill.call_args.args[1]
        self.assertEqual(payload["destinationAreaId"], 1)
        self.assertEqual(payload["destinationAreaName"], "美东")
        self.assertEqual(payload["departurePortId"], 1)
        self.assertEqual(payload["departurePortCode"], "CNNGB")
        self.assertEqual(payload["departurePortName"], "宁波港")
        self.assertFalse(payload["isTransfer"])
        self.assertIsNone(payload["transferWarehouseId"])

    def test_confirmallocate_connection_closed_checks_status_without_resubmitting(self):
        self.api.confirmallocate_arrangecontainerbill.side_effect = requests.exceptions.ConnectionError(
            "Connection aborted: Remote end closed connection without response")
        ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.confirmallocate_arrangecontainerbill.assert_called_once()
        self.api.page_arrangecontainerbill.assert_called_once()
        self.api.markattachmentcomplete_arrangecontainerbill.assert_called_once()

    def test_confirmallocate_connection_closed_without_completion_stops_followup(self):
        self.api.confirmallocate_arrangecontainerbill.side_effect = requests.exceptions.ConnectionError(
            "Connection aborted: Remote end closed connection without response")
        self.api.page_arrangecontainerbill.return_value = response({
            "items": [{"id": 20, "alreadyContainerBillStatus": 2}]})
        now = [0]
        self.sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
        with patch("lib.container.arrangecontainerbill_v2.time.monotonic", side_effect=lambda: now[0]):
            with self.assertRaisesRegex(TimeoutError, "已排柜 20.*60 秒.*状态=2"):
                ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.confirmallocate_arrangecontainerbill.assert_called_once()
        self.api.markattachmentcomplete_arrangecontainerbill.assert_not_called()
        self.api.auto_generate_inspection.assert_not_called()
        self.api.auto_generate_inspection_report.assert_not_called()
        self.api.bookingcontainer_job.assert_not_called()

    def test_confirmallocate_read_timeout_checks_status_without_resubmitting(self):
        self.api.confirmallocate_arrangecontainerbill.side_effect = requests.exceptions.ReadTimeout("read timeout=30")
        ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.confirmallocate_arrangecontainerbill.assert_called_once()
        self.api.page_arrangecontainerbill.assert_called_once()
        self.api.markattachmentcomplete_arrangecontainerbill.assert_called_once()

    def test_confirmallocate_read_timeout_without_completion_stops_followup(self):
        self.api.confirmallocate_arrangecontainerbill.side_effect = requests.exceptions.ReadTimeout("read timeout=30")
        self.api.page_arrangecontainerbill.return_value = response({
            "items": [{"id": 20, "alreadyContainerBillStatus": 2}]})
        now = [0]
        self.sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
        with patch("lib.container.arrangecontainerbill_v2.time.monotonic", side_effect=lambda: now[0]):
            with self.assertRaisesRegex(TimeoutError, "已排柜 20.*60 秒.*状态=2"):
                ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.confirmallocate_arrangecontainerbill.assert_called_once()
        self.assertEqual(now[0], 60)
        self.api.markattachmentcomplete_arrangecontainerbill.assert_not_called()
        self.api.auto_generate_inspection.assert_not_called()
        self.api.auto_generate_inspection_report.assert_not_called()

    def test_confirmallocate_polls_every_five_seconds_until_complete(self):
        self.api.page_arrangecontainerbill.side_effect = [
            response({"items": [{"id": 20, "alreadyContainerBillStatus": status}]})
            for status in (2, 3, 4)]
        ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.assertEqual(self.api.page_arrangecontainerbill.call_count, 3)
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(5,), (5,), (5,)])
        self.api.markattachmentcomplete_arrangecontainerbill.assert_called_once()
        calls = [call[0] for call in self.api.method_calls]
        self.assertLess(max(i for i, name in enumerate(calls) if name == "page_arrangecontainerbill"),
                        calls.index("markattachmentcomplete_arrangecontainerbill"))

    def test_confirmallocate_times_out_after_sixty_seconds_without_followup(self):
        self.api.page_arrangecontainerbill.return_value = response({
            "items": [{"id": 20, "alreadyContainerBillStatus": 2}]})
        now = [0]
        self.sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
        with patch("lib.container.arrangecontainerbill_v2.time.monotonic", side_effect=lambda: now[0]):
            with self.assertRaisesRegex(TimeoutError, "已排柜 20.*60 秒.*状态=2"):
                ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.assertEqual(now[0], 60)
        self.assertEqual(self.api.confirmallocate_arrangecontainerbill.call_count, 1)
        self.api.markattachmentcomplete_arrangecontainerbill.assert_not_called()
        self.api.auto_generate_inspection.assert_not_called()
        self.api.auto_generate_inspection_report.assert_not_called()

    def test_creation_failure_stops_submit_and_push(self):
        self.api.create_arrangecontainerbill.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "创建已排柜v2失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.submit_arrangecontainerbill.assert_not_called()
        self.api.createproduct_arrangecontainerbill.assert_not_called()

    def test_submission_failure_stops_push(self):
        self.api.submit_arrangecontainerbill.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "已排柜 20 提交失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.createproduct_arrangecontainerbill.assert_not_called()

    def test_push_failure_reports_created_bill_id(self):
        self.api.confirmallocate_arrangecontainerbill.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "已排柜 20 创建货件失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.markattachmentcomplete_arrangecontainerbill.assert_not_called()
        self.sleep.assert_not_called()

    def test_attachment_failure_is_reported(self):
        self.api.markattachmentcomplete_arrangecontainerbill.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "已排柜 20 标记附件完成失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.auto_generate_inspection.assert_not_called()

    def test_accepted_request_with_failed_push_stops_all_following_steps(self):
        self.api.page_waitcontainerbill.return_value = response({
            "items": [wait_item(targetWarehouseType=3)], "hasNextPages": False})
        self.api.get_pushthirdwarehouse.return_value = response([
            {"alreadyContainerBillId": 20, "isPushed": False, "warehouseName": "三方仓",
             "unPushReson": "货件创建失败"}])
        with self.assertRaisesRegex(ValueError, "货件创建失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.markattachmentcomplete_arrangecontainerbill.assert_not_called()
        self.api.auto_generate_inspection.assert_not_called()
        self.api.auto_generate_inspection_report.assert_not_called()

    def test_no_current_bill_result_does_not_mark_attachment_complete(self):
        self.api.page_waitcontainerbill.return_value = response({
            "items": [wait_item(targetWarehouseType=3)], "hasNextPages": False})
        self.api.get_pushthirdwarehouse.return_value = response([
            {"alreadyContainerBillId": 999, "isPushed": True}])
        with self.assertRaisesRegex(ValueError, "尚无货件成功记录"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.markattachmentcomplete_arrangecontainerbill.assert_not_called()
        self.api.auto_generate_inspection.assert_not_called()

    def test_auto_inspection_task_failure_is_reported(self):
        self.api.auto_generate_inspection.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "触发自动生成验货申请失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.auto_generate_inspection_report.assert_not_called()

    def test_auto_report_task_failure_is_reported(self):
        self.api.auto_generate_inspection_report.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "触发自动生成验货报告失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.bookingcontainer_job.assert_not_called()

    def test_bookingcontainer_task_failure_is_reported(self):
        self.api.bookingcontainer_job.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "触发已排柜订舱任务失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.adjustcontainerloadingsequence.assert_not_called()

    def test_loading_volume_check_failure_is_reported(self):
        self.api.adjustcontainerloadingsequence.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "调整装柜顺序失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])

    def test_missing_routes_stops_loading_sequence_update(self):
        self.api.page_towingquoterequest.return_value = response({"items": []})
        with self.assertRaisesRegex(ValueError, "已排柜 20.*未查询到拖车路线"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.adjustcontainerloadingsequence.assert_not_called()

    def test_existing_waitbill_maps_ids_and_remaining_quantities(self):
        result = ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        payload = self.api.create_arrangecontainerbill.call_args.args[1]
        item = payload["alreadyContainerBillItems"][0]
        self.assertEqual(item["waitContainerBillId"], 10)
        self.assertEqual(item["waitContainerBillItemId"], 101)
        self.assertEqual(item["quantity"], 80)
        self.assertEqual(item["boxQuantity"], 8)
        self.assertEqual(item["totalVolumeWithBox"], 1.6)
        self.assertEqual(item["supplierInventoryWarehouse"], 3)
        self.assertEqual(item["deliveryWarehouseId"], 129)
        self.assertIsNone(payload["targetWarehouseId"])
        self.assertEqual(payload["targetWarehouseName"], "")
        self.assertEqual(item["targetWarehouseId"], payload["targetWarehouseId"])
        self.assertEqual(item["targetWarehouseName"], payload["targetWarehouseName"])
        self.assertFalse(payload["submit"])
        self.assertEqual(result["id"], 20)
        self.wait.assert_not_called()

    def test_pagination_keeps_same_sku_details_and_excludes_other_waitbills(self):
        self.api.page_waitcontainerbill.side_effect = [
            response({"items": [wait_item(), wait_item(999, waitContainerBillId=99)], "hasNextPages": True}),
            response({"items": [wait_item(102)], "hasNextPages": False})]
        ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        items = self.api.create_arrangecontainerbill.call_args.args[1]["alreadyContainerBillItems"]
        self.assertEqual([item["waitContainerBillItemId"] for item in items], [101, 102])
        self.assertEqual(self.api.page_waitcontainerbill.call_args.args[1]["pageIndex"], 2)

    def test_string_bill_id_matches_numeric_response_id(self):
        ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, "10", ["PO-30"])
        self.api.create_arrangecontainerbill.assert_called_once()

    def test_destination_parameters_override_header_and_every_detail(self):
        self.api.page_waitcontainerbill.return_value = response({
            "items": [wait_item(), wait_item(102)], "hasNextPages": False})
        ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link(
            {}, 10, ["PO-30"], targetWarehouseId=229, targetWarehouseName="指定目的仓")
        payload = self.api.create_arrangecontainerbill.call_args.args[1]
        self.assertEqual(payload["targetWarehouseId"], 229)
        self.assertEqual(payload["targetWarehouseName"], "指定目的仓")
        for item in payload["alreadyContainerBillItems"]:
            self.assertEqual(item["targetWarehouseId"], 229)
            self.assertEqual(item["targetWarehouseName"], "指定目的仓")

    def test_destination_is_forwarded_by_batch_entry(self):
        self.wait.return_value = {"waitContainerBillId": 10, "purchaseOrders": [{"purchaseOrderCode": "PO-30"}]}
        ArrangeContainerBillv2().create_arrangecontainer_supplier_batch_v2_link(
            {}, [], targetWarehouseId=229, targetWarehouseName="指定目的仓")
        payload = self.api.create_arrangecontainerbill.call_args.args[1]
        self.assertEqual(payload["targetWarehouseId"], 229)
        self.assertEqual(payload["targetWarehouseName"], "指定目的仓")

    def test_new_chain_uses_actual_bill_ids_from_purchase_order_query(self):
        self.wait.return_value = {"waitContainerBillId": 99999,
                                  "purchaseOrders": [{"purchaseOrderCode": "PO-30"}]}
        self.api.page_waitcontainerbill.return_value = response({
            "items": [wait_item(13360, waitContainerBillId=3576), wait_item(13361, waitContainerBillId=3576)],
            "hasNextPages": False})
        result = ArrangeContainerBillv2().create_arrangecontainer_supplier_batch_v2_link({}, [])
        items = self.api.create_arrangecontainerbill.call_args.args[1]["alreadyContainerBillItems"]
        self.assertEqual([item["waitContainerBillItemId"] for item in items], [13360, 13361])
        self.assertEqual([item["waitContainerBillId"] for item in items], [3576, 3576])
        self.assertEqual(result["waitContainerBillId"], 3576)

    def test_empty_response_reports_query_context_without_creation(self):
        self.api.page_waitcontainerbill.return_value = response({"items": [], "hasNextPages": False})
        with self.assertRaisesRegex(ValueError, "待排柜 10.*PO-30.*返回 0 条"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.create_arrangecontainerbill.assert_not_called()

    def test_unmatched_bill_id_reports_actual_returned_ids(self):
        with self.assertRaisesRegex(ValueError, "待排柜 99.*返回 1 条.*10"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 99, ["PO-30"])
        self.api.create_arrangecontainerbill.assert_not_called()

    def test_batch_reuses_waitcontainer_chain(self):
        self.wait.return_value = {"waitContainerBillId": 10,
                                  "purchaseOrders": [{"purchaseOrderCode": "PO-30"}, {"purchaseOrderCode": "PO-31"}]}
        params_list = [{"supplierId": 920}, {"supplierId": 6}]
        ArrangeContainerBillv2().create_arrangecontainer_supplier_batch_v2_link({}, params_list)
        self.wait.assert_called_once_with({}, params_list)
        query = self.api.page_waitcontainerbill.call_args.args[1]
        self.assertEqual(query["purchaseOrderCodes"], ["PO-30", "PO-31"])
        self.api.create_arrangecontainerbill.assert_called_once()

    def test_single_entry_reuses_matching_waitcontainer_entry(self):
        cases = [
            ("create_arrangecontainer_supplier_v2_link", "create_waitContainer_supplier_v2_link", 161, "LIPENG"),
            ("create_arrangecontainer_supplier_fba_v2_link", "create_waitContainer_supplier_fba_v2_link", 162, "LIPENG_US")
        ]
        for entry, wait_entry, shopId, shopAccount in cases:
            with self.subTest(entry=entry):
                args = ({}, shopId, shopAccount, 129, 5, 303, "李朋", 303,
                        "B101-003", "2026-08", "2027-03-20", 920, 29)
                with patch("lib.container.arrangecontainerbill_v2.WaitContainerBillv2." + wait_entry) as wait:
                    wait.return_value = {"waitContainerBillId": 10, "purchaseOrderCode": "PO-30"}
                    result = getattr(ArrangeContainerBillv2(), entry)(*args)
                    wait.assert_called_once_with(*args)
                self.assertEqual(result["id"], 20)
        self.wait.assert_not_called()

    def test_fba_uses_fba_waitcontainer_chain(self):
        self.wait.return_value = {"waitContainerBillId": 10, "purchaseOrders": [{"purchaseOrderCode": "PO-30"}]}
        self.api.page_waitcontainerbill.return_value = response({"items": [wait_item(
            targetWarehouseType=3, isNeedFnSku=True, packageSticker=None, sellerSku="SELLER-1")], "hasNextPages": False})
        ArrangeContainerBillv2().create_arrangecontainer_supplier_fba_batch_v2_link({}, [])
        self.wait.assert_called_once_with({}, [], targetWarehouseType=3)
        payload = self.api.create_arrangecontainerbill.call_args.args[1]
        self.assertEqual(payload["targetWarehouseType"], 3)
        self.assertTrue(payload["alreadyContainerBillItems"][0]["isFnSku"])
        self.assertIsNone(payload["alreadyContainerBillItems"][0]["packageSticker"])

    def test_query_failure_stops_before_creation(self):
        self.api.page_waitcontainerbill.return_value = response(None, status=1002)
        with self.assertRaisesRegex(ValueError, "查询待排柜明细失败"):
            ArrangeContainerBillv2().create_arrangecontainer_by_waitbill_v2_link({}, 10, ["PO-30"])
        self.api.create_arrangecontainerbill.assert_not_called()


if __name__ == '__main__':
    unittest.main()
